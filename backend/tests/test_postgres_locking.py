"""Locking behaviour that only PostgreSQL implements.

SQLite ignores `select_for_update()` entirely, so the queries the notification
queue and the recurrence job depend on are never really executed on the test
database: `FOR UPDATE` on the nullable side of an outer join and `SKIP LOCKED`
between two workers both look fine there and both broke in production.

These tests skip unless the suite runs against PostgreSQL — the CI job
`backend-postgres` provides it (`DJANGO_TEST_USE_ENV_DB=1`).
"""

from __future__ import annotations

import os
import threading
import uuid
from datetime import timedelta

import pytest
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import connection, transaction
from django.utils import timezone

from kanban import dispatcher
from kanban.models import (
    Attachment,
    Card,
    CardDeadlineReminder,
    CardDeadlineReminderDelivery,
    FamilyTelegramChat,
    NotificationDelivery,
    NotificationEvent,
    NotificationEventType,
    NotificationProfile,
    PersonalDeliveryChannel,
    PushDevice,
    RecurrenceFrequency,
    RecurrenceRule,
    TelegramAccount,
    TelegramDeliveryTarget,
    TelegramLink,
    UserSession,
)
from kanban.notifications import create_notification_event
from kanban.push_delivery import deliverable_devices, send_push_to_user
from kanban.reminders import skip_reminders_for_completed_card
from kanban.tasks import generate_recurring_cards
from kanban.telegram import (
    TelegramChatLostError,
    TelegramLinkError,
    confirm_family_link,
    confirm_link,
    unlink_family_chat,
    unlink_personal_chat,
)
from tests.auth_helpers import client_for, make_push_device, make_session

User = get_user_model()

requires_postgres = pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="проверяет семантику блокировок, которой нет в SQLite",
)


# ---------------------------------------------------------------------------
# The engine under test
# ---------------------------------------------------------------------------


@pytest.mark.django_db()
def test_the_suite_really_runs_on_postgresql_when_required() -> None:
    """Keep the `backend-postgres` job from degenerating into a second SQLite run.

    Everything below skips on SQLite, so losing `DJANGO_TEST_USE_ENV_DB` or the
    `postgres` service would leave the job green while testing nothing. The job
    sets `DJANGO_TEST_REQUIRE_POSTGRES=1`, and then this must hold.
    """

    if os.getenv("DJANGO_TEST_REQUIRE_POSTGRES", "").lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        pytest.skip("прогон без требования PostgreSQL")

    assert connection.vendor == "postgresql", (
        "ожидался PostgreSQL, а тесты идут на "
        f"{connection.vendor}: проверьте DJANGO_TEST_USE_ENV_DB и DATABASE_URL"
    )


# ---------------------------------------------------------------------------
# FOR UPDATE and outer joins
# ---------------------------------------------------------------------------


@requires_postgres
@pytest.mark.django_db()
def test_recurrence_generation_locks_a_rule_whose_card_has_no_assignee(
    card,
) -> None:
    """`card__assignee` is nullable, so `select_related` gives a LEFT JOIN."""

    now = timezone.now()
    card.deadline = now - timedelta(minutes=1)
    card.completed_at = now
    card.save(update_fields=["deadline", "completed_at"])
    assert card.assignee_id is None
    rule = RecurrenceRule.objects.create(
        card=card,
        freq=RecurrenceFrequency.DAILY,
        interval=1,
        next_due=now - timedelta(minutes=1),
    )

    generate_recurring_cards()

    assert Card.objects.filter(parent_recurrence=rule).count() == 1


@requires_postgres
@pytest.mark.django_db()
def test_event_dispatch_locks_an_event_without_actor_card_or_column(
    board,
) -> None:
    """`actor`, `column` and `card` are SET_NULL FKs — all outer joins."""

    event = create_notification_event(
        event_type=NotificationEventType.CARD_CREATED,
        actor=None,
        board=board,
        summary="Создана задача",
    )

    processed = dispatcher.process_outbox_events()

    assert processed == 1
    event.refresh_from_db()
    assert event.dispatch_status == NotificationEvent.Dispatch.DONE


# ---------------------------------------------------------------------------
# SKIP LOCKED between two workers
# ---------------------------------------------------------------------------


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_event_locked_by_another_worker_is_skipped_and_stays_pending(board, regular_user) -> None:
    """Two dispatchers must not deliver the same event twice."""

    event = create_notification_event(
        event_type=NotificationEventType.CARD_CREATED,
        actor=regular_user,
        board=board,
        summary="Создана задача",
    )

    locked = threading.Event()
    release = threading.Event()

    def hold_the_row() -> None:
        try:
            with transaction.atomic():
                NotificationEvent.objects.select_for_update(of=("self",)).get(id=event.id)
                locked.set()
                release.wait(timeout=10)
        finally:
            # A thread gets its own connection; the test database cannot be
            # torn down while it is open.
            connection.close()

    worker = threading.Thread(target=hold_the_row)
    worker.start()
    try:
        assert locked.wait(timeout=10), "поток не успел взять блокировку"
        processed = dispatcher.process_outbox_events()
    finally:
        release.set()
        worker.join(timeout=10)

    assert processed == 0
    event.refresh_from_db()
    assert event.dispatch_status == NotificationEvent.Dispatch.PENDING


# ---------------------------------------------------------------------------
# Concurrent "complete" taps (AUDIT-026)
# ---------------------------------------------------------------------------


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_complete_taps_only_one_wins(monkeypatch, column, regular_user) -> None:
    """Two simultaneous taps on `complete` must not both count as a transition.

    The first request is paused mid-transaction (row locked, not yet
    committed) via a hook that only fires on the real completion path, so the
    second request's `select_for_update` genuinely blocks on PostgreSQL and
    then observes the already-completed row instead of racing it.
    """

    first_actor = regular_user
    second_actor = User.objects.create_user(username="second-tapper", password="pass")
    card = Card.objects.create(column=column, title="Купить хлеб")

    locked = threading.Event()
    release = threading.Event()
    calls = 0

    def paused_skip(*, card_id: int) -> None:
        nonlocal calls
        calls += 1
        locked.set()
        release.wait(timeout=10)
        skip_reminders_for_completed_card(card_id=card_id)

    monkeypatch.setattr("kanban.views.cards.skip_reminders_for_completed_card", paused_skip)

    results: dict[str, object] = {}

    def call_first() -> None:
        try:
            client = client_for(first_actor)
            results["first"] = client.post(f"/api/v1/cards/{card.id}/complete/")
        finally:
            connection.close()

    worker = threading.Thread(target=call_first)
    worker.start()
    try:
        assert locked.wait(timeout=10), "поток не успел взять блокировку"
        client = client_for(second_actor)
        second_resp = client.post(f"/api/v1/cards/{card.id}/complete/")
    finally:
        release.set()
        worker.join(timeout=10)

    assert results["first"].status_code == 200
    assert second_resp.status_code == 200
    assert calls == 1, "второй запрос не должен доходить до реального перехода"
    card.refresh_from_db()
    assert card.completed_by_id == first_actor.id
    assert (
        NotificationEvent.objects.filter(event_type="card.completed", card_id=card.id).count() == 1
    )


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_attachment_deleted_during_generation_keeps_the_file_of_the_copy(
    monkeypatch, tmp_path, settings, column, regular_user
) -> None:
    """The copy's row and the reference check must not interleave.

    The generator is paused after copying the attachment rows. Deleting the
    source attachment has to wait for it; otherwise the reference check runs
    before the copy commits and removes the file the copy points to.
    """

    settings.MEDIA_ROOT = str(tmp_path)
    now = timezone.now()
    card = Card.objects.create(
        column=column, title="Оплатить интернет", deadline=now, completed_at=now
    )
    path = default_storage.save(f"cards/{card.id}/договор.pdf", ContentFile(b"%PDF"))
    attachment = Attachment.objects.create(card=card, name="договор.pdf", path=path)
    RecurrenceRule.objects.create(
        card=card,
        freq=RecurrenceFrequency.WEEKLY,
        interval=1,
        next_due=now - timedelta(minutes=1),
    )

    copied = threading.Event()
    release = threading.Event()
    bulk_create = Attachment.objects.bulk_create

    def paused_bulk_create(*args, **kwargs):
        created = bulk_create(*args, **kwargs)
        copied.set()
        release.wait(timeout=10)
        return created

    monkeypatch.setattr(Attachment.objects, "bulk_create", paused_bulk_create)

    def generate() -> None:
        try:
            generate_recurring_cards()
        finally:
            connection.close()

    worker = threading.Thread(target=generate)
    worker.start()
    timer = threading.Timer(0.5, release.set)
    try:
        assert copied.wait(timeout=10), "генератор не дошёл до копирования вложений"
        timer.start()
        resp = client_for(regular_user).delete(
            f"/api/v1/cards/{card.id}/attachments/{attachment.id}/"
        )
    finally:
        release.set()
        timer.cancel()
        worker.join(timeout=10)

    assert resp.status_code == 200
    copy = Card.objects.get(parent_recurrence__card=card)
    assert copy.attachments.get().path == path
    assert default_storage.exists(path)


# ---------------------------------------------------------------------------
# Device delivery selection: join to the session under FOR UPDATE
# ---------------------------------------------------------------------------


@requires_postgres
@pytest.mark.django_db()
def test_delivery_selection_joins_the_session_under_for_update(regular_user) -> None:
    """The session FK is NOT NULL, so the join is inner and FOR UPDATE is allowed.

    An outer join here (the shape a nullable FK would compile to) makes
    PostgreSQL reject the query, which SQLite never shows.
    """

    session = make_session(regular_user)
    device = make_push_device(
        regular_user, session=session, endpoint="https://push.example.com/live"
    )

    with transaction.atomic():
        selected = list(deliverable_devices(user_id=regular_user.pk))

    assert [item.pk for item in selected] == [device.pk]


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_delivery_selection_does_not_lock_the_session_row(regular_user) -> None:
    """`of=("self",)` keeps the daily cleanup's sessions lockable during a send."""

    session = make_session(regular_user)
    make_push_device(regular_user, session=session, endpoint="https://push.example.com/live")

    locked = threading.Event()
    release = threading.Event()
    acquired = False

    def hold_the_device_lock() -> None:
        try:
            with transaction.atomic():
                list(deliverable_devices(user_id=regular_user.pk))
                locked.set()
                release.wait(timeout=10)
        finally:
            connection.close()

    worker = threading.Thread(target=hold_the_device_lock)
    worker.start()
    try:
        assert locked.wait(timeout=10), "поток не успел взять блокировку"
        with transaction.atomic():
            # `nowait` turns "the session row is locked too" into an immediate
            # error instead of a wait that the finally block would release.
            UserSession.objects.select_for_update(nowait=True).get(pk=session.pk)
            acquired = True
    finally:
        release.set()
        worker.join(timeout=10)

    assert acquired, "выборка устройств не должна блокировать строку сессии"


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_delivery_retries_when_a_live_device_is_locked(regular_user) -> None:
    """A device hidden by `SKIP LOCKED` must retry, not silently go missing."""

    session = make_session(regular_user)
    make_push_device(regular_user, session=session, endpoint="https://push.example.com/live")

    locked = threading.Event()
    release = threading.Event()

    def hold_the_device_lock() -> None:
        try:
            with transaction.atomic():
                list(deliverable_devices(user_id=regular_user.pk))
                locked.set()
                release.wait(timeout=10)
        finally:
            connection.close()

    worker = threading.Thread(target=hold_the_device_lock)
    worker.start()
    try:
        assert locked.wait(timeout=10), "поток не успел взять блокировку"
        result = send_push_to_user(user_id=regular_user.pk, title="t", body="b")
    finally:
        release.set()
        worker.join(timeout=10)

    assert result.sent == 0
    assert result.failed == 1
    assert result.no_devices is False


@requires_postgres
@pytest.mark.django_db()
def test_recurrence_generation_skips_a_rearmed_rule_that_has_a_successor(card) -> None:
    """The successor check runs under the rule's `FOR UPDATE` lock."""

    now = timezone.now()
    card.deadline = now - timedelta(minutes=1)
    card.completed_at = now
    card.save(update_fields=["deadline", "completed_at"])
    rule = RecurrenceRule.objects.create(
        card=card,
        freq=RecurrenceFrequency.DAILY,
        interval=1,
        next_due=now - timedelta(minutes=1),
    )
    Card.objects.create(column=card.column, title=card.title, parent_recurrence=rule)

    generate_recurring_cards()

    assert Card.objects.filter(parent_recurrence=rule).count() == 1
    rule.refresh_from_db()
    assert rule.next_due is None


# ---------------------------------------------------------------------------
# Telegram linking: one-time code confirmed once under concurrent workers
# ---------------------------------------------------------------------------


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_confirm_link_binds_once(regular_user) -> None:
    """Two confirmations of the same code must produce exactly one binding.

    `select_for_update` serializes the check-then-write: the loser observes
    `used_at` already set and raises instead of writing a second account.
    """

    link = TelegramLink.objects.create(
        code="concurrent-1",
        user=regular_user,
        expires_at=timezone.now() + timedelta(minutes=5),
    )
    results: dict[int, str] = {}
    barrier = threading.Barrier(2)

    def confirm(chat_id: int) -> None:
        try:
            barrier.wait(timeout=10)
            confirm_link(code=link.code, chat_id=chat_id)
            results[chat_id] = "ok"
        except TelegramLinkError as exc:
            results[chat_id] = exc.reason
        finally:
            connection.close()

    worker = threading.Thread(target=confirm, args=(111,))
    worker.start()
    try:
        confirm(222)
    finally:
        worker.join(timeout=10)

    assert sorted(results.values()) == ["already_used", "ok"]
    assert TelegramAccount.objects.filter(user=regular_user).count() == 1


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_unlink_and_confirm_race_never_restores_binding(regular_user) -> None:
    """unlink voids pending codes under the same row lock confirm takes, so a
    racing confirmation cannot recreate the binding after the unlink commits."""

    link = TelegramLink.objects.create(
        code="race-unlink",
        user=regular_user,
        expires_at=timezone.now() + timedelta(minutes=5),
    )
    results: dict[str, str] = {}
    barrier = threading.Barrier(2)

    def do_confirm() -> None:
        try:
            barrier.wait(timeout=10)
            confirm_link(code=link.code, chat_id=111)
            results["confirm"] = "ok"
        except TelegramLinkError as exc:
            results["confirm"] = exc.reason
        finally:
            connection.close()

    def do_unlink() -> None:
        try:
            barrier.wait(timeout=10)
            unlink_personal_chat(regular_user)
            results["unlink"] = "ok"
        finally:
            connection.close()

    confirm_thread = threading.Thread(target=do_confirm)
    unlink_thread = threading.Thread(target=do_unlink)
    confirm_thread.start()
    unlink_thread.start()
    confirm_thread.join(timeout=10)
    unlink_thread.join(timeout=10)

    assert results["unlink"] == "ok"
    assert not TelegramAccount.objects.filter(user=regular_user).exists()


# ---------------------------------------------------------------------------
# Channel switch racing the dispatcher (ticket 01)
# ---------------------------------------------------------------------------


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_channel_switch_after_the_claim_still_cancels_the_send(
    board, regular_user, webpush_settings, monkeypatch
) -> None:
    """The choice must be read at send time, not when the event was claimed."""

    other = User.objects.create_user(username="user2", password="pw")
    make_push_device(
        other,
        kind=PushDevice.Kind.WEBPUSH,
        endpoint="https://push.example.com/2",
        p256dh="p256dh",
        auth="auth",
    )
    send_calls: list[dict] = []
    monkeypatch.setattr("kanban.webpush.send_webpush", lambda **kwargs: send_calls.append(kwargs))
    event = create_notification_event(
        event_type=NotificationEventType.CARD_CREATED,
        actor=regular_user,
        board=board,
        summary="Создана задача",
    )

    # One dispatcher has claimed the row; in parallel the user turns external
    # delivery off. Both writes are their own committed transactions.
    with transaction.atomic():
        claimed = (
            NotificationEvent.objects.select_for_update(skip_locked=True, of=("self",))
            .filter(id=event.id, dispatch_status=NotificationEvent.Dispatch.PENDING)
            .first()
        )
        assert claimed is not None
        claimed.dispatch_status = NotificationEvent.Dispatch.PROCESSING
        claimed.dispatch_started_at = timezone.now()
        claimed.save(update_fields=["dispatch_status", "dispatch_started_at"])
    profile = NotificationProfile.objects.create(user=other)
    profile.delivery_channel = PersonalDeliveryChannel.DISABLED
    profile.delivery_channel_changed_at = timezone.now()
    profile.save(update_fields=["delivery_channel", "delivery_channel_changed_at"])

    # The send step runs only after the switch committed — exactly where the
    # mid-pass dispatcher is at this point.
    dispatcher._deliver_event_to_user(claimed, other.id)

    assert send_calls == []
    assert not NotificationDelivery.objects.filter(event=event, user=other).exists()


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_disabled_channel_reminder_is_not_resumed_by_a_parallel_pass(
    column, webpush_settings, monkeypatch
) -> None:
    """A second dispatcher pass must not revive a cancelled reminder."""

    other = User.objects.create_user(username="user2", password="pw")
    make_push_device(
        other,
        kind=PushDevice.Kind.WEBPUSH,
        endpoint="https://push.example.com/2",
        p256dh="p256dh",
        auth="auth",
    )
    card = Card.objects.create(
        column=column,
        title="Скорое напоминание",
        deadline=timezone.now() + timedelta(hours=2),
    )
    reminder = CardDeadlineReminder.objects.create(
        card=card,
        user=other,
        enabled=True,
        offset_value=180,
        status=CardDeadlineReminder.Status.SCHEDULED,
        scheduled_at=timezone.now() - timedelta(hours=1),
        schedule_token=uuid.uuid4(),
    )
    profile = NotificationProfile.objects.create(user=other)
    profile.delivery_channel = PersonalDeliveryChannel.DISABLED
    profile.delivery_channel_changed_at = timezone.now()
    profile.save(update_fields=["delivery_channel", "delivery_channel_changed_at"])
    send_calls: list[dict] = []
    monkeypatch.setattr("kanban.webpush.send_webpush", lambda **kwargs: send_calls.append(kwargs))

    first_pass = dispatcher.process_due_reminders()
    second_pass = dispatcher.process_due_reminders()

    assert (first_pass, second_pass) == (0, 0)
    assert send_calls == []
    reminder.refresh_from_db()
    assert reminder.status == CardDeadlineReminder.Status.INVALID_CHANNEL
    assert not CardDeadlineReminderDelivery.objects.filter(
        reminder=reminder, status=CardDeadlineReminderDelivery.Status.SENT
    ).exists()


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_concurrent_confirm_family_link_connects_once(admin_user, monkeypatch) -> None:
    """Two concurrent family confirmations must connect exactly one group.

    The loser sees `used_at` already set and never reaches the probe message,
    so the family chat row is written once with the winner's chat_id.
    """

    monkeypatch.setattr(
        "kanban.telegram.send_message",
        lambda **kwargs: {"message_id": 1},
    )
    link = TelegramLink.objects.create(
        code="concurrent-family",
        user=admin_user,
        purpose=TelegramLink.Purpose.FAMILY,
        expires_at=timezone.now() + timedelta(minutes=5),
    )
    results: dict[int, str] = {}
    barrier = threading.Barrier(2)

    def confirm(chat_id: int) -> None:
        try:
            barrier.wait(timeout=10)
            confirm_family_link(
                code=link.code,
                chat_id=chat_id,
                chat_type="group",
                chat_title="Семья",
            )
            results[chat_id] = "ok"
        except TelegramLinkError as exc:
            results[chat_id] = exc.reason
        finally:
            connection.close()

    worker = threading.Thread(target=confirm, args=(-100200,))
    worker.start()
    try:
        confirm(-100300)
    finally:
        worker.join(timeout=10)

    assert sorted(results.values()) == ["already_used", "ok"]
    assert FamilyTelegramChat.objects.count() == 1
    assert FamilyTelegramChat.objects.get(pk=1).chat_id in (-100200, -100300)


# ---------------------------------------------------------------------------
# Telegram channel switch racing the dispatcher (ticket 03)
# ---------------------------------------------------------------------------


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_telegram_switch_after_the_claim_still_cancels_the_send(
    board, regular_user, monkeypatch
) -> None:
    """A Telegram user switching away after the claim must not get the message."""

    other = User.objects.create_user(username="user2", password="pw")
    TelegramAccount.objects.create(user=other, chat_id=777)
    profile = NotificationProfile.objects.create(user=other)
    profile.delivery_channel = PersonalDeliveryChannel.TELEGRAM
    profile.delivery_channel_changed_at = timezone.now() - timedelta(minutes=5)
    profile.save(update_fields=["delivery_channel", "delivery_channel_changed_at"])
    sent: list[int] = []
    monkeypatch.setattr(
        "kanban.dispatcher.send_message",
        lambda *, chat_id, text: sent.append(chat_id) or {"message_id": 1},
    )
    event = create_notification_event(
        event_type=NotificationEventType.CARD_CREATED,
        actor=regular_user,
        board=board,
        summary="Создана задача",
    )

    with transaction.atomic():
        claimed = (
            NotificationEvent.objects.select_for_update(skip_locked=True, of=("self",))
            .filter(id=event.id, dispatch_status=NotificationEvent.Dispatch.PENDING)
            .first()
        )
        assert claimed is not None
        claimed.dispatch_status = NotificationEvent.Dispatch.PROCESSING
        claimed.dispatch_started_at = timezone.now()
        claimed.save(update_fields=["dispatch_status", "dispatch_started_at"])

    profile.delivery_channel = PersonalDeliveryChannel.DISABLED
    profile.delivery_channel_changed_at = timezone.now()
    profile.save(update_fields=["delivery_channel", "delivery_channel_changed_at"])

    dispatcher._deliver_event_to_user(claimed, other.id)

    assert sent == []
    assert not NotificationDelivery.objects.filter(event=event, user=other).exists()


# ---------------------------------------------------------------------------
# Family chat access loss racing a reconnection (ticket 05)
# ---------------------------------------------------------------------------


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_chat_lost_error_preserves_reconnected_chat(
    board, regular_user, admin_user, monkeypatch
) -> None:
    """A stale access-loss error must not delete a group reconnected meanwhile.

    The send starts against binding A; while it is in flight the admin connects
    a different group B in the same row. The error handler must observe the
    binding's `confirmed_at` version and leave B and its recipients untouched.
    """

    FamilyTelegramChat.objects.create(pk=1, chat_id=-100200, title="A")
    TelegramAccount.objects.create(user=regular_user, chat_id=777)
    profile = NotificationProfile.objects.create(user=regular_user)
    profile.delivery_channel = PersonalDeliveryChannel.TELEGRAM
    profile.delivery_channel_changed_at = timezone.now() - timedelta(hours=2)
    profile.telegram_target = TelegramDeliveryTarget.FAMILY
    profile.save(
        update_fields=["delivery_channel", "delivery_channel_changed_at", "telegram_target"]
    )
    event = create_notification_event(
        event_type=NotificationEventType.CARD_CREATED,
        actor=regular_user,
        board=board,
        summary="Создана задача",
    )

    barrier = threading.Barrier(2)
    connected = threading.Event()

    def send_blocking(*, chat_id: int, text: str) -> dict:
        barrier.wait(timeout=10)
        connected.wait(timeout=10)
        raise TelegramChatLostError("Telegram: Forbidden: bot was kicked", status=403)

    monkeypatch.setattr("kanban.dispatcher.send_message", send_blocking)

    def connect_b() -> None:
        barrier.wait(timeout=10)
        FamilyTelegramChat.objects.filter(pk=1).update(
            chat_id=-100300, title="B", confirmed_at=timezone.now()
        )
        connection.close()
        connected.set()

    worker = threading.Thread(target=connect_b)
    worker.start()
    try:
        dispatcher._deliver_event_to_family_chat(event, [regular_user.id])
    finally:
        worker.join(timeout=10)

    survived = FamilyTelegramChat.objects.get(pk=1)
    assert survived.chat_id == -100300
    profile.refresh_from_db()
    assert profile.telegram_target == TelegramDeliveryTarget.FAMILY
    assert profile.telegram_target_reason == ""


@requires_postgres
@pytest.mark.django_db(transaction=True)
def test_unlink_family_chat_revokes_and_rehomes_atomically(admin_user, regular_user) -> None:
    """Disconnect must revoke codes, delete the chat and re-home recipients in one
    transaction, so a crash cannot leave a family target with no connected chat."""

    FamilyTelegramChat.objects.create(pk=1, chat_id=-100200, title="")
    link = TelegramLink.objects.create(
        code="fam-revoke",
        user=admin_user,
        purpose=TelegramLink.Purpose.FAMILY,
        expires_at=timezone.now() + timedelta(minutes=5),
    )
    profile = NotificationProfile.objects.create(user=regular_user)
    profile.delivery_channel = PersonalDeliveryChannel.TELEGRAM
    profile.telegram_target = TelegramDeliveryTarget.FAMILY
    profile.save(update_fields=["delivery_channel", "telegram_target"])

    unlink_family_chat(reason="Семейный чат отключён администратором")

    assert not FamilyTelegramChat.objects.exists()
    link.refresh_from_db()
    assert link.used_at is not None
    profile.refresh_from_db()
    assert profile.telegram_target == TelegramDeliveryTarget.PERSONAL
    assert profile.telegram_target_reason == "Семейный чат отключён администратором"
