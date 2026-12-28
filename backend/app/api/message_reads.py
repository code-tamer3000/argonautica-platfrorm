"""Курсор прочтения сообщений и уведомление подписчиков."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.db.session import after_commit, get_session
from app.models.message import Message
from app.models.user import User
from app.schemas.message import ReadRequest, ReadStateOut
from app.services.notifications import mark_message_notifications_read
from app.services.rooms import assert_room_access, get_or_create_channel_membership, load_room
from app.ws import schemas as ws_schemas
from app.ws.pubsub import publish_room_event

router = APIRouter(prefix="/api/rooms")


async def _unread_count(
    session: AsyncSession, room_id: int, user: User, last_read: int | None
) -> int:
    """Непрочитанные: живые чужие сообщения с id > last_read_message_id (п.4)."""
    result = await session.execute(
        select(func.count())
        .select_from(Message)
        .where(
            Message.room_id == room_id,
            Message.deleted_at.is_(None),
            Message.sender_id != user.id,
            Message.id > (last_read or 0),
        )
    )
    return result.scalar_one()


@router.post("/{room_id}/read", response_model=ReadStateOut)
async def mark_read(
    room_id: int,
    body: ReadRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> ReadStateOut:
    """Двигать прочтение ВПЕРЁД. Для канала строку членства создаём лениво (п.3)."""
    room = await load_room(session, room_id)
    membership = await assert_room_access(session, room, current_user)

    target = await session.get(Message, body.last_read_message_id)
    if target is None or target.room_id != room_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Message not found in this room")

    # Курсор комнаты включает и ленту, и треды. Колокольчик гасим только
    # в области, которую открыл пользователь, до запрошенного сообщения.
    await mark_message_notifications_read(session, current_user.id, target)

    if membership is None:
        if room.type != "channel":
            # Админ-оверсайт в комнате подгруппы потока: членства нет и не заводим
            # (комната не должна всплывать в его списке чатов). Прочтение ему не
            # трекаем — просто отдаём непрочитанные относительно запрошенной точки.
            unread = await _unread_count(
                session, room_id, current_user, body.last_read_message_id
            )
            return ReadStateOut(
                room_id=room_id,
                last_read_message_id=body.last_read_message_id,
                unread_count=unread,
            )
        # Канал: ленивое членство только ради last_read_message_id.
        membership = await get_or_create_channel_membership(session, room, current_user)

    # Только вперёд — не откатываем назад.
    if (membership.last_read_message_id or 0) < body.last_read_message_id:
        membership.last_read_message_id = body.last_read_message_id
    await session.flush()

    unread = await _unread_count(
        session, room_id, current_user, membership.last_read_message_id
    )
    # Read-receipt: подписчики комнаты узнают, до какого места дочитал юзер.
    read_event = ws_schemas.read_event(
        room_id, current_user.id, membership.last_read_message_id
    )
    after_commit(session, lambda: publish_room_event(room_id, read_event))
    return ReadStateOut(
        room_id=room_id,
        last_read_message_id=membership.last_read_message_id,
        unread_count=unread,
    )
