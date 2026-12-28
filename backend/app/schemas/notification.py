"""Pydantic-схемы уведомлений (колокольчик + всплывающие тосты)."""
from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel

NotificationKind = Literal[
    "dm", "reply", "news", "mention", "journal_missed", "cabin_granted", "admin",
    "task_comment", "task_returned", "survey_submitted", "torch_granted",
]


class NotificationOut(BaseModel):
    """Одно уведомление. actor_name/preview кладём сразу — тост рисуется без догрузки.

    Аватар автора фронт берёт из своего users-map по actor_id (там он уже с
    presigned-URL), поэтому здесь его не дублируем. У системных уведомлений
    (cabin_granted, task_comment, task_returned) actor/message пусты.
    Для админ-рассылки (admin) задан title (+ preview из тела). task_id — цель
    навигации для task_comment/task_returned. `journal_missed`/`ref_date` — легаси,
    больше не создаются.
    """

    id: int
    kind: NotificationKind
    room_id: int | None
    message_id: int | None
    actor_id: int | None
    actor_name: str | None
    preview: str | None
    ref_date: date | None
    title: str | None = None
    task_id: int | None = None
    # Сколько подряд сообщений от того же собеседника схлопнуто в эту строку
    # (kind='dm' burst). У остальных видов всегда 1.
    group_count: int = 1
    created_at: datetime
    read_at: datetime | None


class NotificationListOut(BaseModel):
    items: list[NotificationOut]
    unread_count: int


class MarkReadRequest(BaseModel):
    """Отметить одну строку по notification_id, диапазон по up_to_id или всё."""

    up_to_id: int | None = None
    notification_id: int | None = None
    message_id: int | None = None
    all_visible: bool = False
