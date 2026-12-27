"""Пакетная загрузка данных и сборка представлений сообщений."""
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.message import Message, MessageReaction, MessageRef
from app.models.room import Room
from app.models.user import User
from app.schemas.media import AttachmentOut, PlaylistOut
from app.schemas.message import MessageOut, MessageRefOut, QuotedMessageOut
from app.services.media import resolve_attachments, resolve_playlists
from app.services.message_quotes import resolve_message_quotes
from app.services.message_refs import resolve_message_refs, resolve_ref_for_broadcast
from app.services.redaction import redact_zoom_links


@dataclass
class MessageOutputData:
    attachments: dict[int, list[AttachmentOut]]
    playlists: dict[int, PlaylistOut]
    quotes: dict[int, QuotedMessageOut]
    refs: dict[int, list[MessageRefOut]]
    ref_keys: dict[int, list[tuple[str, int]]]
    reactions: dict[int, tuple[int, bool]]


async def _reactions_map(
    session: AsyncSession, message_ids: list[int], viewer_id: int
) -> dict[int, tuple[int, bool]]:
    """message_id -> (count, reacted_by_viewer), одним запросом (без N+1)."""
    if not message_ids:
        return {}
    rows = await session.execute(
        select(
            MessageReaction.message_id,
            func.count(),
            func.bool_or(MessageReaction.user_id == viewer_id),
        )
        .where(MessageReaction.message_id.in_(message_ids))
        .group_by(MessageReaction.message_id)
    )
    return {
        message_id: (count, reacted)
        for message_id, count, reacted in rows.tuples().all()
    }


async def _load_ref_keys(
    session: AsyncSession, message_ids: list[int]
) -> dict[int, list[tuple[str, int]]]:
    if not message_ids:
        return {}
    rows = await session.execute(
        select(MessageRef.message_id, MessageRef.kind, MessageRef.ref_id)
        .where(MessageRef.message_id.in_(message_ids))
        .order_by(MessageRef.position)
    )
    by_message: dict[int, list[tuple[str, int]]] = {}
    for message_id, kind, ref_id in rows.all():
        by_message.setdefault(message_id, []).append((kind, ref_id))
    return by_message


async def load_message_output(
    session: AsyncSession,
    messages: list[Message],
    room: Room,
    viewer: User,
    *,
    include_reactions: bool = True,
) -> MessageOutputData:
    message_ids = [message.id for message in messages]
    playlist_ids = [message.playlist_id for message in messages if message.playlist_id is not None]
    quote_ids = [
        message.quoted_message_id for message in messages if message.quoted_message_id is not None
    ]

    attachments = await resolve_attachments(session, message_ids)
    playlists = await resolve_playlists(session, playlist_ids)
    ref_keys = await _load_ref_keys(session, message_ids)
    resolved_refs = await resolve_message_refs(
        session, [key for keys in ref_keys.values() for key in keys], viewer
    )
    refs = {
        message_id: [resolved_refs[key] for key in keys]
        for message_id, keys in ref_keys.items()
    }
    quotes = await resolve_message_quotes(session, quote_ids, room.id)
    reactions = await _reactions_map(session, message_ids, viewer.id) if include_reactions else {}
    return MessageOutputData(
        attachments=attachments,
        playlists=playlists,
        quotes=quotes,
        refs=refs,
        ref_keys=ref_keys,
        reactions=reactions,
    )


def _build_message(
    message: Message, data: MessageOutputData, refs: list[MessageRefOut]
) -> MessageOut:
    out = MessageOut.model_validate(message)
    out.attachments = data.attachments.get(message.id, [])
    # Поля attachment_ids и ref сохраняют совместимость со старыми клиентами.
    out.attachment_ids = [attachment.asset_id for attachment in out.attachments]
    out.refs = refs
    out.ref = refs[0] if refs else None
    if message.playlist_id is not None:
        out.playlist = data.playlists.get(message.playlist_id)
    if message.quoted_message_id is not None:
        quote = data.quotes.get(message.quoted_message_id)
        if quote is not None:
            # Маскирование превью в одном ответе не должно менять другие.
            out.quote = quote.model_copy()
    return out


def build_viewer_messages(
    messages: list[Message], data: MessageOutputData
) -> list[MessageOut]:
    result = []
    for message in messages:
        out = _build_message(message, data, list(data.refs.get(message.id, [])))
        out.reaction_count, out.reacted_by_me = data.reactions.get(message.id, (0, False))
        result.append(out)
    return result


async def build_broadcast_message(
    session: AsyncSession, message: Message, room: Room, data: MessageOutputData
) -> MessageOut:
    # Общий payload раскрывает заголовки только универсально видимых целей.
    refs = [
        await resolve_ref_for_broadcast(session, kind, ref_id)
        for kind, ref_id in data.ref_keys.get(message.id, [])
    ]
    out = _build_message(message, data, refs)
    out.reaction_count = data.reactions.get(message.id, (0, False))[0]
    # Для цитаты в новостях превью общее для всех тарифов.
    if room.is_news and out.quote is not None and out.quote.preview is not None:
        out.quote.preview = redact_zoom_links(out.quote.preview)
    return out


def redacted_content_variant(room: Room, content: str | None) -> str | None:
    """ARG-115: вариант текста с Zoom-ссылками, скрытыми для дешёвого тарифа —
    только для новостного канала и только если есть что скрывать (иначе None, чтобы
    не тащить лишнее поле в WS-payload на каждое сообщение любой другой комнаты)."""
    if not room.is_news or not content:
        return None
    redacted = redact_zoom_links(content)
    return redacted if redacted != content else None
