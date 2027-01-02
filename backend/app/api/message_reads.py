"""Курсор прочтения сообщений и уведомление подписчиков."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import Range, insert
from sqlalchemy.dialects.postgresql.ranges import MultiRange
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.db.session import after_commit, get_session
from app.models.message import Message
from app.models.room import RoomMember, RoomReadRanges
from app.models.user import User
from app.schemas.message import ReadRequest, ReadStateOut, UnreadMessage, VisibleMessages
from app.services.message_reads import unread_messages
from app.services.notifications import (
    mark_message_notifications_read,
    mark_visible_notifications_read,
)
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
            # Админу «Факела» без членства курсор прочтения не сохраняем.
            unread = await _unread_count(
                session, room_id, current_user, body.last_read_message_id
            )
            return ReadStateOut(
                room_id=room_id,
                last_read_message_id=body.last_read_message_id,
                unread_count=unread,
            )
        # Канал: ленивое членство только ради last_read_message_id.
        await get_or_create_channel_membership(session, room, current_user)

    # Только вперёд — не откатываем назад.
    cursor = await session.scalar(
        update(RoomMember)
        .where(RoomMember.room_id == room_id, RoomMember.user_id == current_user.id)
        .values(last_read_message_id=func.greatest(
            RoomMember.last_read_message_id, body.last_read_message_id,
        ))
        .returning(RoomMember.last_read_message_id)
    )
    if cursor is None:
        raise HTTPException(403, "Not a member of this room")

    remaining = unread_messages(current_user.id).where(Message.room_id == room_id).subquery()
    unread = (await session.execute(select(func.count()).select_from(remaining))).scalar_one()
    # Read-receipt: подписчики комнаты узнают, до какого места дочитал юзер.
    read_event = ws_schemas.read_event(
        room_id, current_user.id, cursor
    )
    after_commit(session, lambda: publish_room_event(room_id, read_event))
    return ReadStateOut(
        room_id=room_id,
        last_read_message_id=cursor,
        unread_count=unread,
    )


@router.get("/{room_id}/unread", response_model=list[UnreadMessage])
async def list_unread(
    room_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[UnreadMessage]:
    await assert_room_access(session, await load_room(session, room_id), current_user)
    rows = await session.execute(
        unread_messages(current_user.id).where(Message.room_id == room_id)
        .order_by(func.coalesce(Message.thread_root_id, Message.id), Message.id)
    )
    return [UnreadMessage(id=row.id, thread_root_id=row.thread_root_id) for row in rows]


@router.post("/{room_id}/read-visible", status_code=204)
async def read_visible(
    room_id: int,
    body: VisibleMessages,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    await assert_room_access(session, await load_room(session, room_id), current_user)
    ids = list(await session.scalars(
        select(Message.id).where(Message.room_id == room_id, Message.id.in_(body.ids))
    ))
    if ids:
        # Atomic union keeps gaps and merges concurrent batches from other devices.
        seen = MultiRange([Range(id_, id_ + 1) for id_ in ids])
        stmt = insert(RoomReadRanges).values(user_id=current_user.id, room_id=room_id, seen=seen)
        await session.execute(stmt.on_conflict_do_update(
            index_elements=[RoomReadRanges.user_id, RoomReadRanges.room_id],
            set_={"seen": RoomReadRanges.seen + stmt.excluded.seen},
        ))
        await mark_visible_notifications_read(session, current_user.id, room_id, ids)
        event = ws_schemas.read_event(room_id, current_user.id, None)
        after_commit(session, lambda: publish_room_event(room_id, event))
    return Response(status_code=204)
