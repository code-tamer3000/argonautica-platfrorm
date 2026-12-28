"""Лента уведомлений и отметка прочитанными (колокольчик в шапке).

Уведомления всегда принадлежат текущему юзеру (`user_id`) — читаем/меняем только
свои строки (п.1: не доверяем id от клиента).
"""
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user, require_participant
from app.db.session import get_session
from app.models.notification import Notification
from app.models.user import User
from app.schemas.notification import MarkReadRequest, NotificationListOut
from app.services.notifications import (
    count_unread_notifications,
    get_notification_feed,
    notification_visibility,
)
from app.services.visibility import is_torch_hidden

# Наблюдателю уведомления не адресуются (нет чата/задач/ответов) — весь роутер закрыт.
router = APIRouter(
    prefix="/api/notifications",
    tags=["notifications"],
    dependencies=[Depends(require_participant)],
)

@router.get("", response_model=NotificationListOut)
async def list_notifications(
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    before: Annotated[int | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 30,
    intake_id: Annotated[int | None, Query(ge=1)] = None,
) -> NotificationListOut:
    """Непрочитанные + прочитанные не старше READ_FEED_RETENTION (курсор по id)
    + счётчик непрочитанных. Старое прочитанное не удаляется — просто не попадает
    в эту выдачу (см. docs/NOTIFICATIONS.md)."""
    return await get_notification_feed(
        session, current_user, before=before, limit=limit, intake_id=intake_id
    )


@router.post("/read", response_model=NotificationListOut)
async def mark_read(
    body: MarkReadRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    intake_id: Annotated[int | None, Query(ge=1)] = None,
) -> NotificationListOut:
    """Отметить одну строку, диапазон по курсору или всю видимую ленту."""
    torch_hidden = await is_torch_hidden(session, current_user)
    stmt = (
        update(Notification)
        .where(
            notification_visibility(current_user, torch_hidden, intake_id),
            Notification.read_at.is_(None),
        )
        .values(read_at=datetime.now(UTC))
    )
    if body.notification_id is not None:
        stmt = stmt.where(Notification.id == body.notification_id)
        if body.message_id is not None:
            # В сгруппированное уведомление могло прийти более свежее сообщение.
            stmt = stmt.where(Notification.message_id == body.message_id)
    elif body.up_to_id is not None and not body.all_visible:
        stmt = stmt.where(Notification.id <= body.up_to_id)
    await session.execute(stmt)
    await session.flush()
    return NotificationListOut(
        items=[],
        unread_count=await count_unread_notifications(
            session, current_user, torch_hidden, intake_id
        ),
    )
