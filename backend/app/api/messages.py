"""Маршруты сообщений и тредов и регистрация смежных маршрутов."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import message_journal, message_pins, message_reactions, message_reads
from app.api.deps import get_current_active_user
from app.db.session import get_session
from app.models.message import Message
from app.models.user import User
from app.schemas.message import EditMessageRequest, MessageOut, SendMessageRequest, ThreadOut
from app.services import messages as message_service
from app.services.message_output import build_viewer_messages, load_message_output
from app.services.redaction import redact_zoom_links
from app.services.rooms import assert_room_access, load_room
from app.services.visibility import is_cheap_tariff

message_router = APIRouter(prefix="/api/rooms")


async def _unread_replies_map(
    session: AsyncSession, root_ids: list[int], last_read: int
) -> dict[int, int]:
    """root_id -> число непрочитанных ответов (id > last_read), одним запросом.

    Читает только ответы новее курсора: для роста непрочитанных нужен count, для
    уже прочитанных треды в выборку не попадают. Удалённые не считаем. last_read=0
    (канал без строки членства / ни разу не читал) — считаются все ответы.
    """
    if not root_ids:
        return {}
    rows = await session.execute(
        select(Message.thread_root_id, func.count())
        .where(
            Message.thread_root_id.in_(root_ids),
            Message.id > last_read,
            Message.deleted_at.is_(None),
        )
        .group_by(Message.thread_root_id)
    )
    return {
        root_id: count for root_id, count in rows.all() if root_id is not None
    }


@message_router.post("/{room_id}/messages", response_model=MessageOut, status_code=201)
async def send_message(
    room_id: int,
    body: SendMessageRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    response: Response,
) -> MessageOut:
    """Отправить сообщение (текст / стикер / вложения), опционально — ответ в тред."""
    out, duplicate = await message_service.send_message(room_id, body, current_user, session)
    if duplicate:
        response.status_code = status.HTTP_200_OK
    return out


@message_router.post(
    "/{room_id}/messages/{message_id}/repost",
    response_model=MessageOut,
    status_code=201,
)
async def forward_message(
    room_id: int,
    message_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    target_room_id: Annotated[int | None, Query()] = None,
    target_intake_id: Annotated[int | None, Query()] = None,
) -> MessageOut:
    """Переслать сообщение в другую комнату.

    Основной путь — `target_room_id`: доступен ЛЮБОМУ участнику. Целевая комната
    проверяется ровно теми же правилами, что верхнеуровневая отправка обычного
    сообщения (`assert_can_post`) — DM/группа/свой дневник открыты всем, чужой личный
    дневник и новостной канал (верхний уровень) — только владельцу/admin. Копия, а не
    ссылка (ADR-012, docs/DECISIONS.md): текст/стикер/вложения/ref переносятся, атрибуция
    исходного автора — в `forwarded_from_sender_id` (цепочка пересылок хранит ПЕРВОГО
    автора, а не промежуточного пересыльщика). Проверку владения ассетом (в отличие от
    send_message) не делаем — пересылаемые вложения по определению чужие; доступ к
    медиа у зрителей целевой комнаты отработает через assert_media_access.

    Legacy-путь (`target_intake_id`, без `target_room_id`) — старый admin-only репост в
    новостной канал потока; оставлен на один релиз ради закэшированных клиентов
    (blue-green), удаляется в следующей contract-фазе.
    """
    return await message_service.forward_message(
        room_id,
        message_id,
        current_user,
        session,
        target_room_id=target_room_id,
        target_intake_id=target_intake_id,
    )


@message_router.get("/{room_id}/messages", response_model=list[MessageOut])
async def list_messages(
    room_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    before: Annotated[int | None, Query()] = None,
    after: Annotated[int | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
) -> list[MessageOut]:
    """Лента комнаты: верхний уровень, без удалённых. Курсор по id (before/after)."""
    room = await load_room(session, room_id)
    membership = await assert_room_access(session, room, current_user)
    last_read = (membership.last_read_message_id or 0) if membership else 0

    stmt = (
        select(Message)
        .where(
            Message.room_id == room_id,
            Message.thread_root_id.is_(None),
            Message.deleted_at.is_(None),
        )
        .order_by(Message.id.desc())
        .limit(limit)
    )
    if before is not None:
        stmt = stmt.where(Message.id < before)
    if after is not None:
        stmt = stmt.where(Message.id > after)

    messages = list((await session.execute(stmt)).scalars().all())
    data = await load_message_output(session, messages, room, current_user)
    # Непрочитанные ответы в тредах — только для корней с ответами (иначе лишний скан).
    roots_with_replies = [m.id for m in messages if m.reply_count > 0]
    unread = await _unread_replies_map(session, roots_with_replies, last_read)
    # Zoom-ссылки на эфиры (ARG-115): для дешёвого тарифа в новостном канале
    # скрываем текстом-плейсхолдером — только чтение ленты, треды/пины/репост вне
    # границ задачи (см. docs/ROOMS.md). Цитата поста-анонса — тот же обход, если
    # её не маскировать так же, как исходный текст.
    redact = room.is_news and await is_cheap_tariff(session, current_user)
    out = build_viewer_messages(messages, data)
    for item in out:
        item.unread_reply_count = unread.get(item.id, 0)
        if redact:
            if item.content:
                item.content = redact_zoom_links(item.content)
            if item.quote is not None and item.quote.preview:
                item.quote.preview = redact_zoom_links(item.quote.preview)
    return out


@message_router.get("/{room_id}/messages/{root_id}/thread", response_model=ThreadOut)
async def get_thread(
    room_id: int,
    root_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> ThreadOut:
    """Открытый тред: корень + его ответы (удалённые не попадают)."""
    room = await load_room(session, room_id)
    await assert_room_access(session, room, current_user)

    root = await session.get(Message, root_id)
    if (
        root is None
        or root.room_id != room_id
        or root.thread_root_id is not None
        or root.deleted_at is not None
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Thread root not found")

    replies = list(
        (
            await session.execute(
                select(Message)
                .where(
                    Message.thread_root_id == root_id,
                    Message.deleted_at.is_(None),
                )
                .order_by(Message.id.asc())
            )
        )
        .scalars()
        .all()
    )

    messages = [root, *replies]
    data = await load_message_output(session, messages, room, current_user)
    root_out, *replies_out = build_viewer_messages(messages, data)
    return ThreadOut(root=root_out, replies=replies_out)


@message_router.patch("/{room_id}/messages/{message_id}", response_model=MessageOut)
async def edit_message(
    room_id: int,
    message_id: int,
    body: EditMessageRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> MessageOut:
    """Правка текста и/или вложений: ТОЛЬКО автор (admin чужой текст не переписывает —
    в отличие от удаления). Удалённое → 404. Ни одно поле не передано, либо результат
    не несёт ни текста, ни стикера, ни вложений, ни ref → 400."""
    return await message_service.edit_message(room_id, message_id, body, current_user, session)


@message_router.delete("/{room_id}/messages/{message_id}", status_code=204)
async def delete_message(
    room_id: int,
    message_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Мягкое удаление: автор — своё, admin — любое. Удалённое не попадает в ленту."""
    await message_service.delete_message(room_id, message_id, current_user, session)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# Каждый вложенный роутер задаёт полный путь, который читает middleware метрик.
router = APIRouter(tags=["messages"])
router.include_router(message_router)
router.include_router(message_reads.router)
router.include_router(message_pins.router)
router.include_router(message_reactions.router)
router.include_router(message_journal.router)
