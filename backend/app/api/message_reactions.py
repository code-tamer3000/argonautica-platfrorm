"""Реакции на сообщения."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.db.session import after_commit, get_session
from app.models.message import MessageReaction
from app.models.user import User
from app.services.messages import load_live_message
from app.services.rooms import assert_can_write, assert_room_access, load_room
from app.ws import schemas as ws_schemas
from app.ws.pubsub import publish_room_event

router = APIRouter(prefix="/api/rooms")


async def _reaction_count(session: AsyncSession, message_id: int) -> int:
    result = await session.execute(
        select(func.count())
        .select_from(MessageReaction)
        .where(MessageReaction.message_id == message_id)
    )
    return result.scalar_one()


@router.post("/{room_id}/messages/{message_id}/reaction", status_code=201)
async def add_reaction(
    room_id: int,
    message_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Поставить реакцию. Право — любой пишущий участник комнаты (без ролевого
    гейта пина — реакция не пост). Идемпотентно: повторный вызов — 200, без дубля."""
    room = await load_room(session, room_id)
    await assert_room_access(session, room, current_user)
    await assert_can_write(session, room, current_user, reaction=True)

    await load_live_message(session, room_id, message_id)

    existing = await session.get(MessageReaction, (message_id, current_user.id))
    if existing is not None:
        return Response(status_code=status.HTTP_200_OK)  # уже поставлена — не дублим

    session.add(MessageReaction(message_id=message_id, user_id=current_user.id))
    await session.flush()
    count = await _reaction_count(session, message_id)
    event = ws_schemas.reaction_added_event(room_id, message_id, current_user.id, count)
    after_commit(session, lambda: publish_room_event(room_id, event))
    return Response(status_code=status.HTTP_201_CREATED)


@router.delete(
    "/{room_id}/messages/{message_id}/reaction",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_reaction(
    room_id: int,
    message_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Снять свою реакцию. Право — то же, что и для постановки."""
    room = await load_room(session, room_id)
    await assert_room_access(session, room, current_user)
    await assert_can_write(session, room, current_user, reaction=True)

    existing = await session.get(MessageReaction, (message_id, current_user.id))
    if existing is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Reaction not found")

    await session.delete(existing)
    await session.flush()
    count = await _reaction_count(session, message_id)
    event = ws_schemas.reaction_removed_event(room_id, message_id, current_user.id, count)
    after_commit(session, lambda: publish_room_event(room_id, event))
    return Response(status_code=status.HTTP_204_NO_CONTENT)
