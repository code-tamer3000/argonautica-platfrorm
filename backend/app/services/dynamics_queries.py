"""Границы программы и выборки записей дневника."""
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.intake import Intake
from app.models.journal import JournalCredit, JournalPardon
from app.models.message import Message
from app.models.room import Room
from app.models.user import User
from app.services.dynamics_stats import DEFAULT_PROGRAM_DAYS
from app.services.expedition import get_stage_spans
from app.services.journal import (
    ProgramVersion,
    Timeline,
    active_version_for,
    platform_day,
    platform_today,
)


@dataclass(frozen=True)
class ProgramWindow:
    start: date
    days: int

    @property
    def end(self) -> date:
        return self.start + timedelta(days=self.days - 1)


def frozen_today(current_user: User, window_closed_on: date | None) -> date:
    """День выпуска, закрытия окна набора или текущий платформенный день."""
    graduated_on = platform_day(current_user.graduated_at) if current_user.graduated_at else None
    return graduated_on or window_closed_on or platform_today()


def _timeline_start(timeline: Timeline) -> date:
    """Без расписания берём старт первого задания, а при пустой шкале — сегодня."""
    return timeline[0].starts_on if timeline else platform_today()


async def load_intake_starts(session: AsyncSession) -> dict[int, date]:
    """Карта {id набора: дата старта} — точка отсчёта окна Динамики для его участников."""
    rows = await session.execute(select(Intake.id, Intake.starts_on))
    return {intake_id: starts_on for intake_id, starts_on in rows.all()}


async def load_intake_ends(session: AsyncSession) -> dict[int, date]:
    """Карта {id набора: дата закрытия} — для заморозки статистики (ARG-96)."""
    rows = await session.execute(select(Intake.id, Intake.ends_on))
    return {intake_id: ends_on for intake_id, ends_on in rows.all()}


def program_start_for(
    user: User, intake_starts: dict[int, date], timeline: Timeline
) -> date:
    """Начало окна Динамики конкретного пользователя = дата старта его набора."""
    if user.intake_id is not None and user.intake_id in intake_starts:
        return intake_starts[user.intake_id]
    return _timeline_start(timeline)


async def load_program_window(
    session: AsyncSession, user: User, timeline: Timeline
) -> ProgramWindow:
    """Начало и длительность программы совпадают с расписанием круга."""
    spans = await get_stage_spans(session, user.intake_id)
    if spans:
        return ProgramWindow(spans[0].air_date, spans[-1].day_to)
    return ProgramWindow(_timeline_start(timeline), DEFAULT_PROGRAM_DAYS)


async def _personal_room_id(session: AsyncSession, user_id: int) -> int | None:
    row = await session.scalar(
        select(Room.id).where(Room.created_by == user_id, Room.is_personal.is_(True))
    )
    return row


def journal_room_segments(
    timeline: Timeline, since: date, until: date
) -> list[tuple[date, date, ProgramVersion | None]]:
    """Разбивает [since, until] на отрезки по границам заданий: внутри отрезка
    непрерывно действует одна версия (или None — до самого первого задания).

    Нужно, чтобы читать отписки из ПРАВИЛЬНОЙ комнаты за каждый день: у задания
    может быть указана целевая группа (`chat_room_id`), и она может меняться от
    задания к заданию — прошлые дни при этом не пересчитываются задним числом
    (см. docs/DYNAMICS.md «Целевая комната задания»).
    """
    if until < since:
        return []
    boundaries = sorted(v.starts_on for v in timeline if since < v.starts_on <= until)
    starts = [since, *boundaries]
    ends = [b - timedelta(days=1) for b in boundaries] + [until]
    return [
        (seg_start, seg_end, active_version_for(seg_start, timeline))
        for seg_start, seg_end in zip(starts, ends, strict=True)
    ]


async def _load_journal_messages_segment(
    session: AsyncSession,
    room_id: int,
    sender_id: int | None,
    start: date,
    end: date,
) -> list[tuple[date, str | None]]:
    # Запас в сутки на обе стороны: запись в 00:00–02:59 МСК относится к
    # предыдущему журнальному дню, а created_at у неё уже следующей UTC-даты.
    # Отрезаем результат по [start, end] явно (после платформенного сдвига даты),
    # а не только диапазоном created_at — иначе соседние отрезки с запасом могли
    # бы задвоить сообщения на стыке дат.
    since_dt = datetime(start.year, start.month, start.day, tzinfo=UTC) - timedelta(days=1)
    until_dt = datetime(end.year, end.month, end.day, tzinfo=UTC) + timedelta(days=2)
    conditions = [
        Message.room_id == room_id,
        Message.deleted_at.is_(None),
        Message.thread_root_id.is_(None),
        Message.created_at >= since_dt,
        Message.created_at < until_dt,
    ]
    if sender_id is not None:
        conditions.append(Message.sender_id == sender_id)
    rows = await session.execute(select(Message.created_at, Message.content).where(*conditions))
    result = []
    for r in rows.all():
        d = platform_day(r.created_at)
        if start <= d <= end:
            result.append((d, r.content))
    return result


async def load_journal_messages_for_user(
    session: AsyncSession,
    user_id: int,
    personal_room_id: int | None,
    timeline: Timeline,
    since: date,
    until: date,
) -> list[tuple[date, str | None]]:
    """Отписки одного пользователя за [since, until] из ПРАВИЛЬНОЙ комнаты на
    каждый день: личный дневник, либо (если у активного в тот день задания
    указана `chat_room_id`) — сообщения этого пользователя в целевой группе."""
    messages: list[tuple[date, str | None]] = []
    for seg_start, seg_end, version in journal_room_segments(timeline, since, until):
        chat_room_id = version.chat_room_id if version else None
        room_id = chat_room_id or personal_room_id
        if room_id is None:
            continue
        # В личном дневнике верхнеуровневые сообщения и так только от владельца
        # (см. assert_can_post) — фильтр по автору не нужен. В общей группе он
        # обязателен: прогресс каждого участника считается по ЕГО отпискам.
        sender_id = user_id if chat_room_id else None
        messages.extend(
            await _load_journal_messages_segment(session, room_id, sender_id, seg_start, seg_end)
        )
    return messages


async def load_pardons(session: AsyncSession, user_id: int) -> list[date]:
    rows = await session.execute(
        select(JournalPardon.date).where(JournalPardon.user_id == user_id)
    )
    return [r[0] for r in rows.all()]


async def _load_credits(session: AsyncSession, user_id: int) -> list[date]:
    rows = await session.execute(
        select(JournalCredit.date).where(JournalCredit.user_id == user_id)
    )
    return [r[0] for r in rows.all()]


async def load_journal_messages_by_user(
    session: AsyncSession, user_ids: list[int], timeline: Timeline, since: date, until: date
) -> dict[int, list[tuple[date, str | None]]]:
    """Пакетная выборка для админского обзора по UTC-дням."""
    # Личные каналы.
    room_rows = await session.execute(
        select(Room.created_by, Room.id).where(
            Room.created_by.in_(user_ids), Room.is_personal.is_(True)
        )
    )
    room_by_user: dict[int, int] = {created_by: room_id for created_by, room_id in room_rows.all()}
    personal_room_ids = list(room_by_user.values())

    # Журнальные сообщения с начала самого раннего из наборов, по отрезкам шкалы
    # заданий: пока у активного в отрезок задания нет chat_room_id — как раньше,
    # из личных каналов; если есть — сообщения самих участников из этой группы
    # (см. docs/DYNAMICS.md «Целевая комната задания»).
    msgs_by_user: dict[int, list[tuple[date, str | None]]] = {}
    for seg_start, seg_end, version in journal_room_segments(timeline, since, until):
        seg_since_dt = datetime(seg_start.year, seg_start.month, seg_start.day, tzinfo=UTC)
        seg_until_dt = datetime(seg_end.year, seg_end.month, seg_end.day, tzinfo=UTC) + timedelta(
            days=1
        )
        chat_room_id = version.chat_room_id if version else None
        if chat_room_id:
            seg_rows = await session.execute(
                select(Message.sender_id, Message.created_at, Message.content).where(
                    Message.room_id == chat_room_id,
                    Message.sender_id.in_(user_ids),
                    Message.deleted_at.is_(None),
                    Message.thread_root_id.is_(None),
                    Message.created_at >= seg_since_dt,
                    Message.created_at < seg_until_dt,
                )
            )
        elif personal_room_ids:
            seg_rows = await session.execute(
                select(Room.created_by, Message.created_at, Message.content)
                .join(Room, Room.id == Message.room_id)
                .where(
                    Message.room_id.in_(personal_room_ids),
                    Message.deleted_at.is_(None),
                    Message.thread_root_id.is_(None),
                    Message.created_at >= seg_since_dt,
                    Message.created_at < seg_until_dt,
                )
            )
        else:
            continue
        for uid, created_at, content in seg_rows.all():
            msgs_by_user.setdefault(uid, []).append((created_at.date(), content))
    return msgs_by_user


async def load_user_entries(
    session: AsyncSession, user_id: int, timeline: Timeline, since: date, until: date
) -> tuple[list[tuple[date, str | None]], list[date], list[date]]:
    """Записи, помилования и ручные зачёты одного участника."""
    room_id = await _personal_room_id(session, user_id)
    messages = await load_journal_messages_for_user(
        session, user_id, room_id, timeline, since, until
    )
    pardons = await load_pardons(session, user_id)
    credits = await _load_credits(session, user_id)
    return messages, pardons, credits
