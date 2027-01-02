"""Закрепления сообщений."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.db.session import after_commit, get_session
from app.models.message import Message, PinnedMessage
from app.models.user import User
from app.schemas.message import MessageOut, PinnedOut
from app.services.message_output import build_viewer_messages, load_message_output
from app.services.messages import load_live_message
from app.services.rooms import (
    assert_can_pin,
    assert_can_write,
    assert_room_access,
    load_room,
)
from app.ws import schemas as ws_schemas
from app.ws.pubsub import publish_room_event

router = APIRouter(prefix="/api/rooms")


def _pinned_out(pin: PinnedMessage, message: MessageOut) -> PinnedOut:
    return PinnedOut(
        room_id=pin.room_id,
        message_id=pin.message_id,
        pinned_by=pin.pinned_by,
        pinned_at=pin.pinned_at,
        message=message,
    )


@router.post(
    "/{room_id}/messages/{message_id}/pin",
    response_model=PinnedOut,
    status_code=201,
)
async def pin_message(
    room_id: int,
    message_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    response: Response,
) -> PinnedOut:
    """Закрепить сообщение. Право — owner/admin (для dm — любой участник). Идемпотентно."""
    room = await load_room(session, room_id)
    membership = await assert_room_access(session, room, current_user)
    await assert_can_write(session, room, current_user)
    await assert_can_pin(session, room, current_user, membership)

    message = await load_live_message(session, room_id, message_id)

    pin = await session.get(PinnedMessage, (room_id, message_id))
    if pin is not None:
        response.status_code = status.HTTP_200_OK  # уже закреплено — не дублим
    else:
        pin = PinnedMessage(
            room_id=room_id, message_id=message_id, pinned_by=current_user.id
        )
        session.add(pin)
        await session.flush()
        await session.refresh(pin)
        response.status_code = status.HTTP_201_CREATED
        pin_event = ws_schemas.pin_added_event(room_id, message_id, current_user.id)
        after_commit(session, lambda: publish_room_event(room_id, pin_event))

    data = await load_message_output(session, [message], room, current_user)
    [out] = build_viewer_messages([message], data)
    return _pinned_out(pin, out)


@router.delete(
    "/{room_id}/messages/{message_id}/pin",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def unpin_message(
    room_id: int,
    message_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Открепить сообщение. Право — то же, что и для закрепления."""
    room = await load_room(session, room_id)
    membership = await assert_room_access(session, room, current_user)
    await assert_can_write(session, room, current_user)
    await assert_can_pin(session, room, current_user, membership)

    pin = await session.get(PinnedMessage, (room_id, message_id))
    if pin is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pin not found")

    await session.delete(pin)
    await session.flush()
    unpin_event = ws_schemas.pin_removed_event(room_id, message_id)
    after_commit(session, lambda: publish_room_event(room_id, unpin_event))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/{room_id}/pins", response_model=list[PinnedOut])
async def list_pins(
    room_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[PinnedOut]:
    """Список закреплённых (любой участник комнаты). Удалённые не показываем."""
    room = await load_room(session, room_id)
    await assert_room_access(session, room, current_user)

    rows = await session.execute(
        select(PinnedMessage, Message)
        .join(Message, Message.id == PinnedMessage.message_id)
        .where(
            PinnedMessage.room_id == room_id,
            Message.deleted_at.is_(None),
        )
        .order_by(PinnedMessage.pinned_at.desc())
    )
    pairs = list(rows.all())
    messages = [message for _, message in pairs]
    data = await load_message_output(session, messages, room, current_user)
    outputs = build_viewer_messages(messages, data)
    return [_pinned_out(pin, out) for (pin, _), out in zip(pairs, outputs, strict=True)]
