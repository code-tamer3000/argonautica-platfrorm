"""Календарь дневника и переход к записи из календаря."""
from datetime import UTC, date, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import Date as SqlDate
from sqlalchemy import cast, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.db.session import get_session
from app.models.message import Message
from app.models.user import User
from app.schemas.journal import JournalAnchorOut
from app.services.journal import active_version_for, journal_category, load_timeline, platform_day
from app.services.rooms import assert_room_access, load_room

router = APIRouter(prefix="/api/rooms")


@router.get("/{room_id}/journal-days", response_model=dict[str, list[str]])
async def get_journal_days(
    room_id: int,
    year: Annotated[int, Query(ge=2020, le=2100)],
    month: Annotated[int, Query(ge=1, le=12)],
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, list[str]]:
    """Карта {дата YYYY-MM-DD: [ключи разделов]} за месяц — для дневника/календаря.

    День закрыт, когда за сутки опубликованы все разделы задания, активного в этот
    день (набор разделов может меняться между заданиями — см. services.journal.load_timeline).
    """
    room = await load_room(session, room_id)
    await assert_room_access(session, room, current_user)

    start = datetime(year, month, 1, tzinfo=UTC)
    end = (
        datetime(year + 1, 1, 1, tzinfo=UTC)
        if month == 12
        else datetime(year, month + 1, 1, tzinfo=UTC)
    )

    timeline = await load_timeline(session)
    # Фильтр по автору = текущий пользователь: в личном дневнике верхнеуровневые
    # сообщения и так только от владельца (assert_can_post), а в общей группе,
    # куда может вести отписки задание (chat_room_id), без этого фильтра прогресс
    # одного участника подмешивался бы в календарь другого — см. docs/DYNAMICS.md
    # «Целевая комната задания».
    rows = await session.execute(
        select(cast(Message.created_at, SqlDate), Message.content)
        .where(
            Message.room_id == room_id,
            Message.sender_id == current_user.id,
            Message.deleted_at.is_(None),
            Message.thread_root_id.is_(None),
            Message.created_at >= start,
            Message.created_at < end,
        )
    )
    per_day: dict[date, set[str]] = {}
    for day, content in rows.all():
        cat = journal_category(content)
        if cat is None:
            continue
        per_day.setdefault(day, set()).add(cat)

    # Порядок ключей в дне — по позициям разделов задания, активного В ЭТОТ день.
    def _ordered(day: date, cats: set[str]) -> list[str]:
        version = active_version_for(day, timeline)
        order = version.order if version else {}
        return sorted(cats, key=lambda c: (order.get(c, len(order)), c))

    return {str(day): _ordered(day, cats) for day, cats in per_day.items()}


@router.get("/{room_id}/journal-anchor", response_model=JournalAnchorOut)
async def get_journal_anchor(
    room_id: int,
    on_date: Annotated[date, Query(alias="date")],
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> JournalAnchorOut:
    """Ближайшая к дате запись дневника — переход из плитки календаря в профиле
    к сообщению в ленте. Сначала запись в эту дату, иначе ближайшая предыдущая,
    иначе ближайшая следующая (см. app/schemas/journal.py JournalAnchorOut)."""
    room = await load_room(session, room_id)
    await assert_room_access(session, room, current_user)

    rows = await session.execute(
        select(Message.id, Message.created_at, Message.content)
        .where(
            Message.room_id == room_id,
            Message.sender_id == current_user.id,
            Message.deleted_at.is_(None),
            Message.thread_root_id.is_(None),
            Message.content.like("<!--journal:%"),
        )
        .order_by(Message.created_at)
    )
    by_day: dict[date, int] = {}
    for mid, created_at, content in rows.all():
        if journal_category(content) is None:
            continue
        day = platform_day(created_at)
        by_day.setdefault(day, mid)

    if not by_day:
        return JournalAnchorOut(message_id=None, date=None)
    if on_date in by_day:
        return JournalAnchorOut(message_id=by_day[on_date], date=on_date)

    earlier = [d for d in by_day if d < on_date]
    if earlier:
        best = max(earlier)
        return JournalAnchorOut(message_id=by_day[best], date=best)

    best = min(d for d in by_day if d > on_date)
    return JournalAnchorOut(message_id=by_day[best], date=best)
