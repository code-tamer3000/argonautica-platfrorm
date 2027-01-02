"""Операции записи сообщений и правила допуска к отправке."""
from collections.abc import Iterable
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.db.session import after_commit
from app.models.intake import Intake
from app.models.media import MediaAsset
from app.models.message import Message, MessageAttachment, MessageRef, PinnedMessage
from app.models.room import Room
from app.models.sticker import Sticker
from app.models.user import User
from app.schemas.message import EditMessageRequest, MessageOut, SendMessageRequest
from app.services.chat_access import chat_access, room_admin
from app.services.journal import (
    intake_window_closed,
    journal_category,
    platform_today,
    section_requires_media,
)
from app.services.media import load_attachable_playlist
from app.services.message_output import (
    build_broadcast_message,
    build_viewer_messages,
    load_message_output,
    redacted_content_variant,
)
from app.services.message_quotes import assert_quote_target
from app.services.message_refs import assert_ref_visible
from app.services.notifications import on_new_message
from app.services.ratelimit import enforce_rate_limit
from app.services.rooms import (
    assert_can_write,
    assert_room_access,
    ensure_news_channel,
    load_room,
    unlock_dm_by_admin_message,
)
from app.ws import schemas as ws_schemas
from app.ws.pubsub import publish_room_event


async def load_live_message(
    session: AsyncSession, room_id: int, message_id: int, *, detail: str = "Message not found"
) -> Message:
    """Загрузить неудалённое сообщение из уже проверенной комнаты."""
    message = await session.get(Message, message_id)
    if message is None or message.room_id != room_id or message.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail)
    return message


async def _owned_attachment_kinds(
    session: AsyncSession, attachment_ids: set[int], user_id: int
) -> set[str]:
    """Проверить владение добавляемыми ассетами и вернуть их типы."""
    if not attachment_ids:
        return set()
    rows = await session.execute(
        select(MediaAsset.id, MediaAsset.kind).where(
            MediaAsset.id.in_(attachment_ids),
            MediaAsset.created_by == user_id,
        )
    )
    assets = rows.all()
    if {asset.id for asset in assets} != attachment_ids:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Attachment not found")
    return {asset.kind for asset in assets}


def _add_refs(
    session: AsyncSession, message_id: int, refs: Iterable[tuple[str, int]]
) -> None:
    for position, (kind, ref_id) in enumerate(refs):
        session.add(MessageRef(message_id=message_id, kind=kind, ref_id=ref_id, position=position))


async def assert_can_post(
    session: AsyncSession, room: Room, user: User, *, is_reply: bool
) -> None:
    """Общие правила «можно ли постить верхнеуровневое сообщение/тред-ответ в эту
    комнату» — используется и обычной отправкой (send_message), и пересылкой
    (forward_message проверяет ЦЕЛЕВУЮ комнату теми же правилами, что получатель
    обычного сообщения)."""
    await assert_room_access(session, room, user)
    await assert_can_write(session, room, user)
    # Не-навигатор-админ, пишущий первым, снимает одностороннее dm-ограничение
    # собеседнику навсегда (см. unlock_dm_by_admin_message).
    await unlock_dm_by_admin_message(session, room, user)

    # Личный канал: верхнеуровневые сообщения только от владельца.
    # Thread-ответы (is_reply) разрешены всем — это «комментарии».
    if room.is_personal and room.created_by != user.id:
        if not is_reply:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Only the channel owner can post here; use threads to comment",
            )

    # Окно набора владельца дневника закрыто (ARG-96): архив только на чтение,
    # новых записей (в т.ч. тредом) быть не может.
    if room.is_personal:
        owner = await session.get(User, room.created_by)
        owner_intake_id = owner.intake_id if owner is not None else None
        if await intake_window_closed(session, owner_intake_id) is not None:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "Окно набора закрыто — архив только для чтения"
            )

    # Новостной канал: верхнеуровневые посты — только admin. Комментарии (треды) — все.
    if room.is_news and not await room_admin(session, room, user):
        if not is_reply:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                "Only admins can post to the news channel; use threads to comment",
            )

    # Группа в режиме "только чтение" (ARG-142): композер закрыт всем, кроме
    # admin — и для верхнеуровневых сообщений, и для тред-ответов.
    if room.is_readonly and not await room_admin(session, room, user):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "This chat is read-only"
        )


async def _lock_news_publication(session: AsyncSession, room: Room) -> None:
    if room.is_news:
        # Serialize publications before assigning message IDs so the unread group
        # always points to the newest post, even when several admins publish at once.
        await session.execute(
            select(Room.id).where(Room.id == room.id).with_for_update(key_share=True)
        )


async def send_message(
    room_id: int,
    body: SendMessageRequest,
    current_user: User,
    session: AsyncSession,
) -> tuple[MessageOut, bool]:
    """Отправить сообщение и вернуть признак повторной отправки."""
    await enforce_rate_limit(
        f"rl:send:{current_user.id}", settings.rate_limit_send_per_minute
    )
    room = await load_room(session, room_id)
    await assert_can_post(
        session, room, current_user, is_reply=body.reply_to_message_id is not None
    )

    if body.sticker_id is not None and await session.get(Sticker, body.sticker_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Sticker not found")

    attachment_kinds = await _owned_attachment_kinds(
        session, set(body.attachment_ids), current_user.id
    )

    # Обязательное фото/видео к разделу Динамики (ARG-140): раздел определяется
    # маркером `<!--journal:{key}-->` в начале текста, требование — по заданию,
    # активному сегодня (день отправки, не день, за который пишут задним числом).
    cat = journal_category(body.content)
    if cat is not None and await section_requires_media(session, cat, platform_today()):
        if not attachment_kinds & {"image", "video"}:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY,
                "Этот раздел требует прикреплённое фото или видео",
            )

    if body.playlist_id is not None:
        # Прикрепить можно свой плейлист ИЛИ уже доступный отправителю (пикер
        # «выбрать существующий»). Недоступный чужой — 404, иначе подстановкой
        # playlist_id открывался бы доступ к его трекам через carrier-цепочку в
        # assert_media_access (анти-IDOR). См. services/media.py.
        await load_attachable_playlist(session, body.playlist_id, current_user)

    # Ссылка на материал/задачу: цель должна существовать и быть видимой отправителю
    # (анти-IDOR — нельзя сослаться на черновик КБ / чужую задачу).
    for ref in body.refs:
        await assert_ref_visible(session, ref.kind, ref.id, current_user)

    # Плоскость тредов (п.2): привязка всегда к КОРНЮ. Отвечают на ответ —
    # берём его thread_root_id, не его id.
    thread_root_id: int | None = None
    if body.reply_to_message_id is not None:
        target = await load_live_message(
            session, room_id, body.reply_to_message_id, detail="Reply target not found"
        )
        thread_root_id = target.thread_root_id or target.id

    # Цитата (Telegram-style «ответить») — ОРТОГОНАЛЬНА треду: не участвует в
    # плоскости thread_root_id и денормализации reply_count ниже. Разрешена вместе
    # с reply_to_message_id (цитата внутри треда) и на цель из любого треда той же
    # комнаты — это чистая презентация, не структура (см. docs/DECISIONS.md).
    if body.quoted_message_id is not None:
        await assert_quote_target(session, room_id, body.quoted_message_id)

    if thread_root_id is None:
        await _lock_news_publication(session, room)

    message = Message(
        room_id=room_id,
        sender_id=current_user.id,
        content=body.content,
        sticker_id=body.sticker_id,
        playlist_id=body.playlist_id,
        thread_root_id=thread_root_id,
        quoted_message_id=body.quoted_message_id,
        client_id=body.client_id,
    )
    try:
        # SAVEPOINT: откат только вставки, не всей транзакции — иначе полный
        # rollback() протухает current_user/room, и обращение к их атрибутам
        # ниже падает MissingGreenlet (async-сессия не умеет lazy-load).
        async with session.begin_nested():
            session.add(message)
            await session.flush()
    except IntegrityError:
        # Гонка/повтор outbox с потерянным ответом (uq_messages_sender_room_client):
        # это уже отправленное сообщение, а не новое — вернуть существующую строку,
        # не вставлять вторую и не слать второй message.new (docs/MESSAGES.md «Send»).
        existing = (
            await session.execute(
                select(Message).where(
                    Message.sender_id == current_user.id,
                    Message.room_id == room_id,
                    Message.client_id == body.client_id,
                )
            )
        ).scalar_one()
        data = await load_message_output(
            session, [existing], room, current_user, include_reactions=False
        )
        [out] = build_viewer_messages([existing], data)
        return out, True

    for media_asset_id in body.attachment_ids:
        session.add(
            MessageAttachment(message_id=message.id, media_asset_id=media_asset_id)
        )
    _add_refs(session, message.id, ((ref.kind, ref.id) for ref in body.refs))

    # Денормализация на корне — «N ответов» без пересчёта.
    if thread_root_id is not None:
        await session.execute(
            update(Message)
            .where(Message.id == thread_root_id)
            .values(reply_count=Message.reply_count + 1, last_reply_at=func.now())
        )

    await session.flush()
    await session.refresh(message)
    data = await load_message_output(
        session, [message], room, current_user, include_reactions=False
    )
    [out] = build_viewer_messages([message], data)
    ws_out = await build_broadcast_message(session, message, room, data)
    # Сайд-эффекты — только после успешного commit (иначе «отправлено, но
    # потерялось»: событие ушло в WS, а транзакция откатилась). См. after_commit.
    event = ws_schemas.message_new_event(
        ws_out, redacted_content_variant(room, ws_out.content)
    )
    after_commit(session, lambda: publish_room_event(room_id, event))
    # Уведомления получателям (личка / ответ на сообщение / пост в новостях).
    await on_new_message(session, message, room, current_user)
    return out, False


async def forward_message(
    room_id: int,
    message_id: int,
    current_user: User,
    session: AsyncSession,
    *,
    target_room_id: int | None,
    target_intake_id: int | None,
) -> MessageOut:
    room = await load_room(session, room_id)
    await assert_room_access(session, room, current_user)

    source = await load_live_message(session, room_id, message_id)

    if target_room_id is not None:
        await enforce_rate_limit(
            f"rl:send:{current_user.id}", settings.rate_limit_send_per_minute
        )
        target = await load_room(session, target_room_id)
        await assert_can_post(session, target, current_user, is_reply=False)
    else:
        access = await chat_access(session, current_user)
        can_repost = current_user.role == "admin" if access is None else access.can_administer
        if not can_repost:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "Only admins can repost to the news channel"
            )
        if room.intake_id is not None:
            resolved_intake_id = room.intake_id
        elif target_intake_id is not None:
            resolved_intake_id = target_intake_id
        else:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "Source room is cross-intake; target_intake_id is required",
            )
        if await session.get(Intake, resolved_intake_id) is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Intake not found")

        selected = (
            session.info.get("expedition_intake_id") if access is None else access.expedition_id
        )
        if (access is not None or selected is not None) and resolved_intake_id != selected:
            raise HTTPException(status.HTTP_409_CONFLICT, "Выберите экспедицию адресата")
        news = await ensure_news_channel(session, resolved_intake_id)
        if news is None:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "News channel is not ready yet"
            )
        target = news
        if source.room_id == target.id:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "Message is already in the news channel"
            )

    attachment_ids = (
        await session.scalars(
            select(MessageAttachment.media_asset_id)
            .where(MessageAttachment.message_id == source.id)
            .order_by(MessageAttachment.media_asset_id)
        )
    ).all()

    await _lock_news_publication(session, target)
    forwarded = Message(
        room_id=target.id,
        sender_id=current_user.id,
        content=source.content,
        sticker_id=source.sticker_id,
        # Плейлист переносится вместе с пересылкой (как attachment_ids ниже) — тот же
        # плейлист, доступ к нему у новой комнаты проверяется той же carrier-цепочкой.
        playlist_id=source.playlist_id,
        # Цепочка пересылок сохраняет ПЕРВОГО автора, а не промежуточного пересыльщика.
        forwarded_from_sender_id=source.forwarded_from_sender_id or source.sender_id,
        # quoted_message_id НЕ переносим: форвард уходит в другую комнату, а цитата
        # по конструкции указывает внутрь СВОЕЙ (см. message_quotes.py) — перенос
        # сломал бы этот инвариант.
    )
    session.add(forwarded)
    await session.flush()

    source_refs = (
        await session.execute(
            select(MessageRef)
            .where(MessageRef.message_id == source.id)
            .order_by(MessageRef.position)
        )
    ).scalars().all()
    _add_refs(session, forwarded.id, ((ref.kind, ref.ref_id) for ref in source_refs))

    for media_asset_id in attachment_ids:
        session.add(
            MessageAttachment(message_id=forwarded.id, media_asset_id=media_asset_id)
        )

    await session.flush()
    await session.refresh(forwarded)
    data = await load_message_output(
        session, [forwarded], target, current_user, include_reactions=False
    )
    [out] = build_viewer_messages([forwarded], data)
    ws_out = await build_broadcast_message(session, forwarded, target, data)
    target_id = target.id
    event = ws_schemas.message_new_event(
        ws_out, redacted_content_variant(target, ws_out.content)
    )
    after_commit(session, lambda: publish_room_event(target_id, event))
    # Пересылка — новый верхнеуровневый пост в целевой комнате: уведомить получателей.
    await on_new_message(session, forwarded, target, current_user)
    return out


async def edit_message(
    room_id: int,
    message_id: int,
    body: EditMessageRequest,
    current_user: User,
    session: AsyncSession,
) -> MessageOut:
    room = await load_room(session, room_id)
    await assert_room_access(session, room, current_user)
    await assert_can_write(session, room, current_user)

    message = await load_live_message(session, room_id, message_id)

    if message.sender_id != current_user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Cannot edit this message")
    if message.sticker_id is not None:
        # Стикер сам не редактируется (отдельная ось, вне этой задачи) — вместе с ним
        # не редактируется и всё сообщение, даже его текст/вложения.
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Sticker messages cannot be edited")

    fields_set = body.model_fields_set
    if not fields_set & {"content", "attachment_ids", "refs"}:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Nothing to edit")

    if "content" in fields_set:
        message.content = body.content.strip() if body.content and body.content.strip() else None

    if "attachment_ids" in fields_set:
        new_ids = set(body.attachment_ids or [])
        existing = await session.execute(
            select(MessageAttachment.media_asset_id).where(
                MessageAttachment.message_id == message.id
            )
        )
        old_ids = {row[0] for row in existing.all()}
        added_ids = new_ids - old_ids
        removed_ids = old_ids - new_ids
        await _owned_attachment_kinds(session, added_ids, current_user.id)
        if removed_ids:
            await session.execute(
                delete(MessageAttachment).where(
                    MessageAttachment.message_id == message.id,
                    MessageAttachment.media_asset_id.in_(removed_ids),
                )
            )
        for media_asset_id in added_ids:
            session.add(
                MessageAttachment(message_id=message.id, media_asset_id=media_asset_id)
            )

    if "refs" in fields_set:
        for ref in body.refs or []:
            await assert_ref_visible(session, ref.kind, ref.id, current_user)
        await session.execute(delete(MessageRef).where(MessageRef.message_id == message.id))
        _add_refs(session, message.id, ((ref.kind, ref.id) for ref in body.refs or []))

    message.edited_at = datetime.now(UTC)
    await session.flush()

    remaining_attachments = await session.scalar(
        select(func.count())
        .select_from(MessageAttachment)
        .where(MessageAttachment.message_id == message.id)
    )
    if not (
        (message.content and message.content.strip())
        or message.sticker_id is not None
        or remaining_attachments
        or message.playlist_id is not None
        or await session.scalar(
            select(func.count())
            .select_from(MessageRef)
            .where(MessageRef.message_id == message.id)
        )
    ):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Message must carry text, a sticker, attachments or refs",
        )

    await session.refresh(message)

    data = await load_message_output(session, [message], room, current_user)
    [out] = build_viewer_messages([message], data)
    ws_out = await build_broadcast_message(session, message, room, data)
    event = ws_schemas.message_edited_event(
        ws_out, redacted_content_variant(room, ws_out.content)
    )
    after_commit(session, lambda: publish_room_event(room_id, event))
    return out


async def delete_message(
    room_id: int,
    message_id: int,
    current_user: User,
    session: AsyncSession,
) -> None:
    room = await load_room(session, room_id)
    await assert_room_access(session, room, current_user)
    await assert_can_write(session, room, current_user)

    message = await load_live_message(session, room_id, message_id)

    if message.sender_id != current_user.id and not await room_admin(session, room, current_user):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Cannot delete this message")

    message.deleted_at = datetime.now(UTC)
    # Симметрично денормализации при ответе — держим «N ответов» правдивым.
    if message.thread_root_id is not None:
        await session.execute(
            update(Message)
            .where(Message.id == message.thread_root_id)
            .values(reply_count=func.greatest(Message.reply_count - 1, 0))
        )
    # Целостность: удалённое сообщение не должно оставаться закреплённым.
    pin = await session.get(PinnedMessage, (room_id, message_id))
    if pin is not None:
        await session.delete(pin)
    await session.flush()
    if pin is not None:
        pin_event = ws_schemas.pin_removed_event(room_id, message_id)
        after_commit(session, lambda: publish_room_event(room_id, pin_event))
    del_event = ws_schemas.message_deleted_event(room_id, message_id)
    after_commit(session, lambda: publish_room_event(room_id, del_event))
