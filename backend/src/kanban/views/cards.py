from __future__ import annotations

import re
from typing import Any

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import F, Q
from django.db.models.functions import Lower
from django.utils import timezone
from django.utils.text import get_valid_filename
from rest_framework import permissions, status, viewsets
from rest_framework.decorators import action
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.request import Request
from rest_framework.response import Response

from ..agenda import agenda_queryset, compute_agenda_boundaries
from ..attachments import discard_files_after_commit, is_image
from ..broadcast import broadcast_board_event
from ..models import (
    Attachment,
    AttachmentType,
    Card,
    CardActivity,
    CardComment,
    CardDeadlineReminder,
    ChecklistItem,
    NotificationEventType,
    NotificationProfile,
    RecurrenceRule,
)
from ..notifications import (
    create_notification_event,
    create_or_extend_pending_card_update_event,
    flush_pending_card_update_event,
)
from ..recurrence import find_current_card_id
from ..reminders import (
    reminder_channel_availability,
    reschedule_enabled_reminders,
    skip_reminders_for_completed_card,
    upsert_and_schedule_reminder,
)
from ..serializers import (
    AgendaCardSerializer,
    AttachmentSerializer,
    CardActivitySerializer,
    CardCommentSerializer,
    CardDeadlineReminderSerializer,
    CardSerializer,
    ChecklistItemSerializer,
    RecurrenceRuleSerializer,
)

User = get_user_model()

CARD_PREFETCH_RELATED = (
    "created_by",
    "labels",
    "checklist_items",
    "subtasks__labels",
    "subtasks__checklist_items",
    "attachments",
    "recurrence_rule",
)


class CardViewSet(viewsets.ModelViewSet[Card]):
    queryset = (
        Card.objects.active_regardless_of_list()
        .select_related("board")
        .prefetch_related(*CARD_PREFETCH_RELATED)
        .all()
        .order_by("position", "id")
    )
    serializer_class = CardSerializer
    filterset_fields = ["board"]
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        if self.action != "list":
            return super().get_queryset()
        queryset = (
            Card.objects.select_related("board")
            .prefetch_related(*CARD_PREFETCH_RELATED)
            .order_by("position", "id")
        )
        if self.request.query_params.get("board"):
            return queryset.filter(parent__isnull=True)
        return queryset

    @action(detail=False, methods=["get"], url_path="my-today")
    def my_today(self, request: Request) -> Response:
        # Same format as the agenda endpoint, scoped to the current user
        # instead of a list — no board filter, no column fields.
        if request.user and request.user.is_authenticated:
            profile, _ = NotificationProfile.objects.get_or_create(user=request.user)
            tz_name = profile.timezone
            assignee_id = request.user.id
        else:
            tz_name = "UTC"
            assignee_id = None

        boundaries = compute_agenda_boundaries(now=timezone.now(), tz_name=tz_name)
        cards = agenda_queryset(boundaries=boundaries, assignee_id=assignee_id)

        return Response(
            {
                "boundaries": boundaries.as_dict(),
                "cards": AgendaCardSerializer(cards, many=True).data,
            }
        )

    @action(
        detail=True,
        methods=["get", "post"],
        url_path="attachments",
        parser_classes=[MultiPartParser, FormParser, JSONParser],
    )
    def upload_attachments(self, request: Request, pk: str | None = None) -> Response:
        card = self.get_object()

        if request.method == "GET":
            attachments = card.attachments.select_related("uploaded_by").order_by(
                "created_at",
                "id",
            )
            return Response(AttachmentSerializer(attachments, many=True).data)

        actor = request.user if request.user.is_authenticated else None
        files = request.FILES.getlist("files") or request.FILES.getlist("file")
        if files:
            attachment_type = str(request.data.get("type") or AttachmentType.FILE.value)
            rejection = self._upload_rejection(files, attachment_type)
            if rejection is not None:
                return rejection
            with transaction.atomic():
                self._create_file_attachments(card, files, attachment_type, request)
                create_or_extend_pending_card_update_event(card=card, actor=actor)
                card_data = self._serialized_card(card.id)
                transaction.on_commit(
                    lambda: broadcast_board_event(
                        card.board_id, "card.updated", {"card": card_data}
                    )
                )
            return Response(card_data, status=status.HTTP_201_CREATED)

        serializer = AttachmentSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            serializer.save(card=card, uploaded_by=actor)
            create_or_extend_pending_card_update_event(card=card, actor=actor)
            card_data = self._serialized_card(card.id)
            transaction.on_commit(
                lambda: broadcast_board_event(card.board_id, "card.updated", {"card": card_data})
            )
        return Response(card_data, status=status.HTTP_201_CREATED)

    @staticmethod
    def _upload_rejection(files: list[Any], attachment_type: str) -> Response | None:
        if attachment_type not in {AttachmentType.FILE.value, AttachmentType.PHOTO.value}:
            return Response(
                {"detail": "Файл можно загрузить только как «Файл» или «Фото»"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        for file in files:
            if (file.size or 0) > settings.ATTACHMENT_MAX_BYTES:
                return Response(
                    {"detail": f"Файл больше {settings.ATTACHMENT_MAX_MB} МБ"},
                    status=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                )
            if attachment_type == AttachmentType.PHOTO.value and not is_image(file):
                return Response(
                    {"detail": "Это не изображение — загрузите как «Файл»"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        return None

    def _create_file_attachments(
        self, card: Card, files: list[Any], attachment_type: str, request: Request
    ) -> None:
        uploaded_by = request.user if request.user.is_authenticated else None
        for file in files:
            original_name = getattr(file, "name", "file") or "file"
            safe_name = get_valid_filename(original_name) or "file"
            attachment = Attachment.objects.create(
                card=card,
                name=safe_name,
                type=attachment_type,
                mime=getattr(file, "content_type", "") or "",
                size=getattr(file, "size", None),
                uploaded_by=uploaded_by,
            )
            storage_path = f"cards/{card.id}/{attachment.id}-{safe_name}"
            saved_path = default_storage.save(storage_path, file)
            attachment.path = saved_path
            attachment.url = default_storage.url(saved_path)
            attachment.save(update_fields=["path", "url"])

    def _serialized_card(self, card_id: int) -> dict[str, Any]:
        card = self._card_queryset_for_payload().get(pk=card_id)
        return CardSerializer(card, context=self.get_serializer_context()).data

    @action(detail=True, methods=["delete"], url_path=r"attachments/(?P<attachment_id>[^/]+)")
    def delete_attachment(
        self,
        request: Request,
        pk: str | None = None,
        attachment_id: str | None = None,
    ) -> Response:
        card = self.get_object()
        if not attachment_id:
            return Response({"detail": "Card id and attachment id are required"}, status=400)

        actor = request.user if request.user.is_authenticated else None
        with transaction.atomic():
            try:
                attachment = Attachment.objects.select_for_update().get(id=attachment_id, card=card)
            except (Attachment.DoesNotExist, ValueError):
                return Response(
                    {"detail": "Attachment not found"},
                    status=status.HTTP_404_NOT_FOUND,
                )

            discard_files_after_commit(Attachment.objects.filter(id=attachment.id))
            attachment.delete()

            create_or_extend_pending_card_update_event(card=card, actor=actor)
            card_data = self._serialized_card(card.id)
            transaction.on_commit(
                lambda: broadcast_board_event(card.board_id, "card.updated", {"card": card_data})
            )

        return Response(card_data, status=status.HTTP_200_OK)

    @action(detail=True, methods=["get", "post"], url_path="checklist")
    def checklist(self, request: Request, pk: str | None = None) -> Response:
        card = self.get_object()

        if request.method == "GET":
            items = ChecklistItem.objects.filter(card=card).order_by("position", "id")
            return Response(ChecklistItemSerializer(items, many=True).data)

        serializer = ChecklistItemSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        actor = request.user if request.user.is_authenticated else None
        with transaction.atomic():
            last = ChecklistItem.objects.filter(card=card).order_by("-position").first()
            position = (last.position + 1) if last else 0
            item = serializer.save(card=card, position=position)
            create_or_extend_pending_card_update_event(card=card, actor=actor)
            self._broadcast_checklist_update(card)
        return Response(ChecklistItemSerializer(item).data, status=status.HTTP_201_CREATED)

    @action(
        detail=True,
        methods=["patch", "delete"],
        url_path=r"checklist/(?P<item_id>[0-9]+)",
    )
    def checklist_item(
        self,
        request: Request,
        pk: str | None = None,
        item_id: str | None = None,
    ) -> Response:
        card = self.get_object()
        try:
            item = ChecklistItem.objects.get(id=int(item_id or 0), card=card)
        except ChecklistItem.DoesNotExist:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)

        actor = request.user if request.user.is_authenticated else None

        if request.method == "DELETE":
            with transaction.atomic():
                item.delete()
                create_or_extend_pending_card_update_event(card=card, actor=actor)
                self._broadcast_checklist_update(card)
            return Response(status=status.HTTP_204_NO_CONTENT)

        serializer = ChecklistItemSerializer(item, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        with transaction.atomic():
            serializer.save()
            create_or_extend_pending_card_update_event(card=card, actor=actor)
            self._broadcast_checklist_update(card)
        return Response(serializer.data)

    def _broadcast_checklist_update(self, card: Card) -> None:
        def _broadcast() -> None:
            refreshed = (
                Card.objects.active_regardless_of_list()
                .select_related("board")
                .prefetch_related(*CARD_PREFETCH_RELATED)
                .get(pk=card.pk)
            )
            broadcast_board_event(
                refreshed.board_id, "card.updated", {"card": CardSerializer(refreshed).data}
            )

        transaction.on_commit(_broadcast)

    @action(detail=True, methods=["get", "post"], url_path="subtasks")
    def subtasks(self, request: Request, pk: str | None = None) -> Response:
        parent = self.get_object()

        if request.method == "GET":
            cards = (
                self._card_queryset_for_payload().filter(parent=parent).order_by("position", "id")
            )
            return Response(self.get_serializer(cards, many=True).data)

        payload = dict(request.data or {})
        payload["parent"] = parent.id
        payload.setdefault("board", parent.board_id)
        serializer = self.get_serializer(data=payload)
        serializer.is_valid(raise_exception=True)
        actor = request.user if request.user.is_authenticated else None
        with transaction.atomic():
            card = serializer.save()
            create_or_extend_pending_card_update_event(card=parent, actor=actor)
        self._broadcast_card_with_parent(card, "card.created")
        self._broadcast_parent_update(parent.id)
        return Response(self.get_serializer(card).data, status=status.HTTP_201_CREATED)

    def _card_queryset_for_payload(self):
        return (
            Card.objects.active_regardless_of_list()
            .select_related("board")
            .prefetch_related(*CARD_PREFETCH_RELATED)
        )

    def _broadcast_card_with_parent(self, card: Card, event_type: str) -> None:
        card = self._card_queryset_for_payload().get(pk=card.pk)
        broadcast_board_event(card.board_id, event_type, {"card": CardSerializer(card).data})

    def _broadcast_parent_update(self, parent_id: int | None) -> None:
        if parent_id is None:
            return
        try:
            parent = self._card_queryset_for_payload().get(pk=parent_id)
        except Card.DoesNotExist:
            return
        broadcast_board_event(
            parent.board_id,
            "card.updated",
            {"card": CardSerializer(parent).data},
        )

    @action(detail=True, methods=["get", "put", "delete"], url_path="recurrence")
    def recurrence(self, request: Request, pk: str | None = None) -> Response:
        card = self.get_object()

        if request.method == "GET":
            rule = getattr(card, "recurrence_rule", None)
            if rule is None:
                return Response(None)
            current_card_id = find_current_card_id(card.pk)
            return Response(
                {
                    **RecurrenceRuleSerializer(rule).data,
                    "is_current": current_card_id == card.pk,
                    "current_card_id": current_card_id,
                }
            )

        current_card_id = find_current_card_id(card.pk)
        if current_card_id != card.pk:
            return Response(
                {
                    "detail": "Повтор настраивается в актуальной задаче серии.",
                    "current_card_id": current_card_id,
                },
                status=status.HTTP_409_CONFLICT,
            )

        if request.method == "DELETE":
            RecurrenceRule.objects.filter(card=card).delete()
            self._broadcast_card_with_parent(card, "card.updated")
            return Response(status=status.HTTP_204_NO_CONTENT)

        if card.deadline is None:
            return Response(
                {"detail": "Чтобы включить повтор, сначала задайте срок задачи."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        rule = getattr(card, "recurrence_rule", None)
        serializer = RecurrenceRuleSerializer(rule, data=request.data)
        serializer.is_valid(raise_exception=True)
        # Non-null next_due marks the rule as active; generation runs once the
        # card is completed and derives the next deadline from card.deadline.
        saved = serializer.save(card=card, next_due=card.deadline)
        self._broadcast_card_with_parent(card, "card.updated")
        return Response(RecurrenceRuleSerializer(saved).data)

    @action(detail=True, methods=["get", "post"], url_path="comments")
    def comments(self, request: Request, pk: str | None = None) -> Response:
        card = self.get_object()

        if request.method == "GET":
            comments = CardComment.objects.filter(card=card).select_related("author")
            return Response(
                CardCommentSerializer(comments, many=True, context={"request": request}).data
            )

        if not request.user or not request.user.is_authenticated:
            return Response(
                {"detail": "Authentication required"},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        serializer = CardCommentSerializer(data=request.data, context={"request": request})
        serializer.is_valid(raise_exception=True)
        comment = serializer.save(card=card, author=request.user)
        self._broadcast_comment(card, comment, "comment.created", request)
        self._notify_comment(card, comment)
        return Response(
            CardCommentSerializer(comment, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    @action(
        detail=True,
        methods=["patch", "delete"],
        url_path=r"comments/(?P<comment_id>[0-9]+)",
    )
    def comment_item(
        self,
        request: Request,
        pk: str | None = None,
        comment_id: str | None = None,
    ) -> Response:
        card = self.get_object()
        try:
            comment = CardComment.objects.select_related("author").get(
                id=int(comment_id or 0),
                card=card,
            )
        except CardComment.DoesNotExist:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)

        if (
            not request.user
            or not request.user.is_authenticated
            or comment.author_id != request.user.id
        ):
            return Response(
                {"detail": "Only the author can edit this comment"},
                status=status.HTTP_403_FORBIDDEN,
            )

        if request.method == "DELETE":
            comment_id_int = comment.id
            comment.delete()
            broadcast_board_event(
                card.board_id,
                "comment.deleted",
                {"card_id": card.id, "comment_id": comment_id_int},
            )
            return Response(status=status.HTTP_204_NO_CONTENT)

        serializer = CardCommentSerializer(
            comment,
            data=request.data,
            partial=True,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        comment = serializer.save(edited_at=timezone.now())
        self._broadcast_comment(card, comment, "comment.updated", request)
        return Response(CardCommentSerializer(comment, context={"request": request}).data)

    @action(detail=True, methods=["get"], url_path="activity")
    def activity(self, request: Request, pk: str | None = None) -> Response:
        card = self.get_object()
        activities = (
            CardActivity.objects.filter(card=card)
            .select_related("actor")
            .order_by(
                "-created_at",
                "-id",
            )[:30]
        )
        return Response(CardActivitySerializer(activities, many=True).data)

    def _broadcast_comment(
        self,
        card: Card,
        comment: CardComment,
        event_type: str,
        request: Request,
    ) -> None:
        broadcast_board_event(
            card.board_id,
            event_type,
            {
                "card_id": card.id,
                "comment": CardCommentSerializer(comment, context={"request": request}).data,
            },
        )

    def _notify_comment(self, card: Card, comment: CardComment) -> None:
        """Create the notification event for a new comment.

        A mention narrows the recipients to the mentioned users (self-mentions
        excluded below, since mentioning yourself is not a mention). No
        mention still notifies — everyone but the comment's own author, which
        `_event_recipients()` enforces via `EVENT_TYPES_WITHOUT_ACTOR`. Exactly
        one event either way — the two branches are mutually exclusive, not
        additive.
        """

        usernames = {item.lower() for item in re.findall(r"@([\w.@+-]+)", comment.text)}
        mentioned_users = (
            User.objects.annotate(username_lower=Lower("username"))
            .filter(username_lower__in=usernames)
            .exclude(id=comment.author_id)
            if usernames
            else User.objects.none()
        )
        payload: dict[str, object] = {
            "board": card.board.name,
            "card": card.title,
            "comment": comment.text[:500],
        }
        if mentioned_users.exists():
            summary = f"Новый комментарий с упоминанием в задаче «{card.title}»"
            payload["mention_user_ids"] = list(mentioned_users.values_list("id", flat=True))
        else:
            summary = f"Новый комментарий в задаче «{card.title}»"

        create_notification_event(
            event_type=NotificationEventType.COMMENT_CREATED.value,
            actor=comment.author,
            board=card.board,
            card=card,
            summary=summary,
            payload=payload,
        )

    def perform_create(self, serializer: CardSerializer) -> None:
        actor = self.request.user if self.request.user.is_authenticated else None
        with transaction.atomic():
            card = serializer.save(created_by=actor)
            create_notification_event(
                event_type=NotificationEventType.CARD_CREATED.value,
                actor=actor,
                board=card.board,
                card=card,
                summary=f"Создана задача «{card.title}»",
                payload={"board": card.board.name, "card": card.title},
            )
            card = (
                Card.objects.active_regardless_of_list()
                .select_related("board")
                .prefetch_related(*CARD_PREFETCH_RELATED)
                .get(pk=card.pk)
            )
            serializer.instance = card
            card_data = CardSerializer(card).data
            transaction.on_commit(
                lambda: broadcast_board_event(card.board_id, "card.created", {"card": card_data})
            )
        self._broadcast_parent_update(card.parent_id)

    def perform_update(self, serializer: CardSerializer) -> None:
        actor = self.request.user if self.request.user.is_authenticated else None
        serializer.instance._activity_actor = actor
        with transaction.atomic():
            card = serializer.save()
            if card.deadline is None:
                RecurrenceRule.objects.filter(card=card, next_due__isnull=False).delete()
            else:
                RecurrenceRule.objects.filter(
                    card=card,
                    next_due__isnull=False,
                ).exclude(next_due=card.deadline).update(
                    next_due=card.deadline,
                    updated_at=timezone.now(),
                    version=F("version") + 1,
                )
            reschedule_enabled_reminders(card=card)
            create_or_extend_pending_card_update_event(card=card, actor=actor)
            card = (
                Card.objects.active_regardless_of_list()
                .select_related("board")
                .prefetch_related(*CARD_PREFETCH_RELATED)
                .get(pk=card.pk)
            )
            serializer.instance = card
            card_data = CardSerializer(card).data
            transaction.on_commit(
                lambda: broadcast_board_event(card.board_id, "card.updated", {"card": card_data})
            )
        self._broadcast_parent_update(card.parent_id)

    def destroy(self, request: Request, pk: str | None = None) -> Response:
        try:
            card = Card.with_archived.filter(pk=pk).first()
        except (TypeError, ValueError):
            card = None
        if card is None:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        if card.archived_at is None:
            return Response(
                {"detail": "Сначала переместите задачу в архив."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        self.perform_destroy(card)
        return Response(status=status.HTTP_204_NO_CONTENT)

    def perform_destroy(self, instance: Card) -> None:
        board_id = instance.board_id
        card_id = instance.id
        parent_id = instance.parent_id
        title = instance.title
        board = instance.board
        actor = self.request.user if self.request.user.is_authenticated else None
        with transaction.atomic():
            discard_files_after_commit(
                Attachment.objects.filter(Q(card=instance) | Q(card__parent=instance))
            )
            instance.delete()
            create_notification_event(
                event_type=NotificationEventType.CARD_DELETED.value,
                actor=actor,
                board=board,
                card=None,
                summary=f"Удалена задача «{title}»",
                payload={"board": board.name, "card": title},
            )
            transaction.on_commit(
                lambda: broadcast_board_event(board_id, "card.deleted", {"card_id": card_id})
            )
        self._broadcast_parent_update(parent_id)

    @action(detail=True, methods=["post"], url_path="archive")
    def archive(self, request: Request, pk: str | None = None) -> Response:
        try:
            card = (
                Card.with_archived.select_related("board")
                .prefetch_related(*CARD_PREFETCH_RELATED)
                .get(pk=pk)
            )
        except Card.DoesNotExist:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)

        if card.archived_at is not None:
            return Response(
                {"detail": "Card is already archived"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        actor = request.user if request.user.is_authenticated else None
        now = timezone.now()
        card_id = card.id
        board_id = card.board_id
        with transaction.atomic():
            card.archived_at = now
            card.save(update_fields=["archived_at", "updated_at", "version"])
            open_subtask_ids = list(
                Card.with_archived.filter(
                    parent=card,
                    archived_at__isnull=True,
                ).values_list("id", flat=True)
            )
            if open_subtask_ids:
                Card.with_archived.filter(id__in=open_subtask_ids).update(
                    archived_at=now,
                    updated_at=now,
                    version=F("version") + 1,
                )
            create_notification_event(
                event_type=NotificationEventType.CARD_ARCHIVED.value,
                actor=actor,
                board=card.board,
                card=card,
                summary=f"Задача «{card.title}» в архиве",
                payload={"board": card.board.name, "card": card.title},
            )
            transaction.on_commit(
                lambda: broadcast_board_event(board_id, "card.archived", {"card_id": card_id})
            )
        self._broadcast_parent_update(card.parent_id)
        card.refresh_from_db()
        return Response(self.get_serializer(card).data)

    @action(detail=True, methods=["post"], url_path="unarchive")
    def unarchive(self, request: Request, pk: str | None = None) -> Response:
        try:
            card = (
                Card.with_archived.select_related("board")
                .prefetch_related(*CARD_PREFETCH_RELATED)
                .get(pk=pk)
            )
        except Card.DoesNotExist:
            return Response({"detail": "Not found"}, status=status.HTTP_404_NOT_FOUND)

        if card.archived_at is None:
            return Response(
                {"detail": "Card is not archived"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        card.archived_at = None
        card.save(update_fields=["archived_at", "updated_at", "version"])
        card = (
            Card.with_archived.select_related("board")
            .prefetch_related(*CARD_PREFETCH_RELATED)
            .get(pk=card.pk)
        )

        data = self.get_serializer(card).data
        broadcast_board_event(card.board_id, "card.created", {"card": data})
        self._broadcast_parent_update(card.parent_id)
        return Response(data)

    @action(detail=True, methods=["get", "put", "patch", "delete"], url_path="deadline-reminder")
    def deadline_reminder(self, request: Request, pk: str | None = None) -> Response:
        card = self.get_object()
        if not request.user or not request.user.is_authenticated:
            return Response({"detail": "Authentication required"}, status=401)

        if request.method == "GET":
            reminders = list(
                CardDeadlineReminder.objects.filter(
                    card_id=card.id,
                    user_id=request.user.id,
                ).order_by("order", "id")
            )
            availability = reminder_channel_availability(
                user_id=request.user.id,
                board_id=card.board_id,
                event_type="card.deadline_reminder",
            )
            return Response(
                {
                    "reminders": CardDeadlineReminderSerializer(reminders, many=True).data,
                    "channels": {
                        channel: {
                            "available": item.available,
                            "reason": item.reason,
                        }
                        for channel, item in availability.items()
                    },
                    "deadline": card.deadline,
                }
            )

        if request.method == "DELETE":
            CardDeadlineReminder.objects.filter(card_id=card.id, user_id=request.user.id).delete()
            return Response(status=204)

        if request.method == "PATCH":
            return Response({"detail": "PATCH is not supported for multi reminders"}, status=405)

        payload = request.data or {}
        reminders_payload = payload.get("reminders")
        if not isinstance(reminders_payload, list):
            return Response({"detail": "reminders must be a list"}, status=400)

        incoming: list[CardDeadlineReminder] = []
        with transaction.atomic():
            CardDeadlineReminder.objects.filter(card_id=card.id, user_id=request.user.id).delete()
            for idx, item in enumerate(reminders_payload, start=1):
                serializer = CardDeadlineReminderSerializer(data=item)
                serializer.is_valid(raise_exception=True)
                reminder = serializer.save(card=card, user=request.user, order=idx)
                reminder = upsert_and_schedule_reminder(card=card, reminder=reminder)
                incoming.append(reminder)

        return Response(CardDeadlineReminderSerializer(incoming, many=True).data)

    @action(detail=True, methods=["post"], url_path="notify-updated")
    def notify_updated(self, request: Request, pk: str | None = None) -> Response:
        """Flush the caller's open `card.updated` window right now, if any.

        The body carries no data — the server is the source of both the
        event's text and the decision to create it (see
        `create_or_extend_pending_card_update_event`). The frontend calls it
        as a "flush now" signal when the task screen closes; a missing window
        is not an error.
        """

        card = self.get_object()
        actor = request.user if request.user.is_authenticated else None
        flush_pending_card_update_event(card=card, actor=actor)
        return Response(status=status.HTTP_200_OK)

    @action(detail=True, methods=["post"], url_path="complete")
    def complete(self, request: Request, pk: str | None = None) -> Response:
        card = self.get_object()
        actor = request.user if request.user.is_authenticated else None
        now = timezone.now()

        with transaction.atomic():
            card = Card.objects.active_regardless_of_list().select_for_update().get(pk=card.pk)
            already_completed = card.completed_at is not None
            if not already_completed:
                card._activity_actor = actor
                card.completed_at = now
                card.completed_by = actor
                card.save(update_fields=["completed_at", "completed_by", "updated_at", "version"])
                skip_reminders_for_completed_card(card_id=card.id)

                if card.parent_id:
                    parent = (
                        Card.objects.active_regardless_of_list()
                        .select_related("board")
                        .get(pk=card.parent_id)
                    )
                    create_or_extend_pending_card_update_event(card=parent, actor=actor)

                open_subtask_ids = list(
                    Card.objects.active_regardless_of_list()
                    .filter(
                        parent_id=card.pk,
                        completed_at__isnull=True,
                        archived_at__isnull=True,
                    )
                    .values_list("id", flat=True)
                )
                if open_subtask_ids:
                    Card.objects.active_regardless_of_list().filter(id__in=open_subtask_ids).update(
                        completed_at=now,
                        completed_by=actor,
                        updated_at=now,
                        version=F("version") + 1,
                    )
                    CardActivity.objects.bulk_create(
                        CardActivity(
                            card_id=subtask_id,
                            actor=actor,
                            action="card.updated",
                            before={"completed_at": None},
                            after={"completed_at": now.isoformat()},
                        )
                        for subtask_id in open_subtask_ids
                    )
                    for subtask_id in open_subtask_ids:
                        skip_reminders_for_completed_card(card_id=subtask_id)

            card = (
                Card.objects.active_regardless_of_list()
                .select_related("board")
                .prefetch_related(*CARD_PREFETCH_RELATED)
                .get(pk=card.pk)
            )
            serializer = self.get_serializer(card)

            if not already_completed:
                create_notification_event(
                    event_type=NotificationEventType.CARD_COMPLETED.value,
                    actor=actor,
                    board=card.board,
                    card=card,
                    summary=f"Задача «{card.title}» выполнена",
                    payload={"board": card.board.name, "card": card.title},
                )
                card_data = serializer.data
                transaction.on_commit(
                    lambda: broadcast_board_event(
                        card.board_id, "card.completed", {"card": card_data}
                    )
                )

        if not already_completed:
            self._broadcast_parent_update(card.parent_id)
        return Response(serializer.data)

    @action(detail=True, methods=["post"], url_path="uncomplete")
    def uncomplete(self, request: Request, pk: str | None = None) -> Response:
        card = self.get_object()
        actor = request.user if request.user.is_authenticated else None

        with transaction.atomic():
            card = Card.objects.active_regardless_of_list().select_for_update().get(pk=card.pk)
            was_completed = card.completed_at is not None
            if was_completed:
                card._activity_actor = actor
                card.completed_at = None
                card.completed_by = None
                card.save(update_fields=["completed_at", "completed_by", "updated_at", "version"])
                reschedule_enabled_reminders(card=card)

        card = (
            Card.objects.active_regardless_of_list()
            .select_related("board")
            .prefetch_related(*CARD_PREFETCH_RELATED)
            .get(pk=card.pk)
        )
        serializer = self.get_serializer(card)

        if was_completed:
            broadcast_board_event(card.board_id, "card.updated", {"card": serializer.data})
            self._broadcast_parent_update(card.parent_id)
        return Response(serializer.data)
