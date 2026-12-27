"""Общие правила календаря и структуры дневника."""
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.db.session import after_commit
from app.models.intake import Intake
from app.models.journal import JournalProgram, JournalSection
from app.models.room import Room
from app.schemas.journal import (
    JournalProgramIn,
    JournalProgramOut,
    JournalProgramUpdate,
    JournalSectionOut,
    JournalStructureOut,
)
from app.ws.pubsub import publish_journal_structure_changed
from app.ws.schemas import journal_structure_changed_event

# Невидимый маркер категории в начале сообщения-записи: <!--journal:focus-->.
_JOURNAL_MARKER = re.compile(r"^<!--journal:([a-z0-9_]+)-->")


@dataclass
class ProgramVersion:
    """Одна версия структуры дневника («задание»), действующая с `starts_on`."""

    starts_on: date
    keys: frozenset[str]
    order: dict[str, int] = field(default_factory=dict)  # key -> position
    # NULL — отписки идут в личный дневник (как раньше); иначе — id группы,
    # куда на время действия этого задания переезжают отписки (см. JournalProgram).
    chat_room_id: int | None = None


Timeline = list[ProgramVersion]


async def load_timeline(session: AsyncSession) -> Timeline:
    """Шкала заданий по возрастанию `starts_on`: ключи разделов + их порядок.

    Задание без разделов в шкалу не попадает (inner join) — оно не может гейтить
    день. Активное задание дня D — с максимальным `starts_on <= D`.
    """
    rows = await session.execute(
        select(
            JournalProgram.starts_on,
            JournalProgram.chat_room_id,
            JournalSection.key,
            JournalSection.position,
        )
        .join(JournalSection, JournalSection.program_id == JournalProgram.id)
        .order_by(JournalProgram.starts_on, JournalSection.position)
    )
    by_start: dict[date, dict[str, int]] = {}
    chat_room_by_start: dict[date, int | None] = {}
    for starts_on, chat_room_id, key, position in rows.all():
        by_start.setdefault(starts_on, {})[key] = position
        chat_room_by_start[starts_on] = chat_room_id
    return [
        ProgramVersion(
            starts_on=d, keys=frozenset(order), order=order,
            chat_room_id=chat_room_by_start.get(d),
        )
        for d, order in sorted(by_start.items())
    ]


def active_version_for(day: date, timeline: Timeline) -> ProgramVersion | None:
    """Задание, активное в день D — с максимальным `starts_on <= D`."""
    active: ProgramVersion | None = None
    for version in timeline:
        if version.starts_on <= day:
            active = version
        else:
            break
    return active


def required_keys_for(day: date, timeline: Timeline) -> frozenset[str]:
    """Набор ключей задания, активного в этот день (пусто до первого задания)."""
    version = active_version_for(day, timeline)
    return version.keys if version else frozenset()


# Журнальный день считается по московскому времени, но с дедлайном в 03:00 МСК:
# запись, сделанная в 00:00–02:59 МСК, засчитывается за ПРЕДЫДУЩИЙ день, и до 03:00
# журнал показывает вчерашнюю дату как «сегодня». Технически это эквивалентно
# суткам, начинающимся в 03:00 МСК = 00:00 UTC, поэтому «журнальный день» момента
# времени — это его дата в UTC. Считаем явно, не полагаясь на TZ Postgres.
MSK = timezone(timedelta(hours=3))


def journal_category(content: str | None) -> str | None:
    """Ключ раздела из маркера в начале записи, любой (не по фиксированному списку)."""
    if not content:
        return None
    m = _JOURNAL_MARKER.match(content)
    return m.group(1) if m else None


async def section_requires_media(session: AsyncSession, key: str, day: date) -> bool:
    """Требует ли раздел `key` фото/видео к отписке в задании, активном в день `day`
    (ARG-140). Не завязано на полный `Timeline`/`ProgramVersion` — только для гейта
    отправки в `send_message`, вызывается лишь когда сообщение несёт журнальный маркер."""
    program_id = await session.scalar(
        select(JournalProgram.id)
        .where(JournalProgram.starts_on <= day)
        .order_by(JournalProgram.starts_on.desc())
        .limit(1)
    )
    if program_id is None:
        return False
    return bool(
        await session.scalar(
            select(JournalSection.requires_media).where(
                JournalSection.program_id == program_id,
                JournalSection.key == key,
            )
        )
    )


def platform_day(dt: datetime) -> date:
    """Журнальный день произвольного момента: (МСК-время − 3ч).date().

    Naive-значения трактуем как UTC (так их отдаёт Postgres при TZ=UTC). Сдвиг на
    −3ч от МСК = граница суток в 03:00 МСК: запись до 3 ночи относится к прошлому дню.
    """
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return (dt.astimezone(MSK) - timedelta(hours=3)).date()


def platform_today() -> date:
    """Текущий платформенный день. День завершается в 03:00 Москвы."""
    return platform_day(datetime.now(UTC))


async def intake_window_closed(session: AsyncSession, intake_id: int | None) -> date | None:
    """Дата закрытия окна набора, если она уже прошла (ARG-96), иначе None.

    Без набора (intake_id is None) окно не закрывается — некуда: как и в
    program_start_for, «бесхозный» пользователь просто не гейтится этим правилом.
    """
    if intake_id is None:
        return None
    ends_on = await session.scalar(select(Intake.ends_on).where(Intake.id == intake_id))
    if ends_on is not None and platform_today() > ends_on:
        return ends_on
    return None


async def load_programs(session: AsyncSession) -> list[JournalProgram]:
    """Все задания с разделами, по возрастанию `starts_on`."""
    result = await session.execute(
        select(JournalProgram)
        .options(selectinload(JournalProgram.sections))
        .order_by(JournalProgram.starts_on)
    )
    return list(result.scalars().all())


def _active_program(programs: list[JournalProgram], day: date) -> JournalProgram | None:
    active: JournalProgram | None = None
    for p in programs:
        if p.starts_on <= day:
            active = p
        else:
            break
    return active


def _section_out(s: JournalSection) -> JournalSectionOut:
    return JournalSectionOut(
        key=s.key,
        emoji=s.emoji,
        label=s.label,
        heading=s.heading,
        placeholder=s.placeholder,
        input_type="title" if s.input_type == "title" else "text",
        position=s.position,
        requires_media=s.requires_media,
    )


def _program_out(p: JournalProgram) -> JournalProgramOut:
    return JournalProgramOut(
        id=p.id,
        starts_on=p.starts_on,
        title=p.title,
        description=p.description,
        created_by=p.created_by,
        chat_room_id=p.chat_room_id,
        sections=[_section_out(s) for s in p.sections],
    )


async def get_active_structure(session: AsyncSession) -> JournalStructureOut:
    """Активное на сегодня задание — разделы для виджета/композера участника."""
    programs = await load_programs(session)
    active = _active_program(programs, platform_today())
    if active is None:
        return JournalStructureOut(
            program_id=None, starts_on=None, title=None, description=None, sections=[]
        )
    return JournalStructureOut(
        program_id=active.id,
        starts_on=active.starts_on,
        title=active.title,
        description=active.description,
        chat_room_id=active.chat_room_id,
        sections=[_section_out(s) for s in active.sections],
    )


async def list_programs(session: AsyncSession) -> list[JournalProgramOut]:
    return [_program_out(p) for p in await load_programs(session)]


async def _validate_chat_room(session: AsyncSession, room_id: int | None) -> None:
    """Целевая комната задания — только существующая группа (не личный дневник,
    не канал, не dm): в неё пишут все её участники, а не только владелец."""
    if room_id is None:
        return
    room_type = await session.scalar(select(Room.type).where(Room.id == room_id))
    if room_type is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Комната не найдена")
    if room_type != "group":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Целевой комнатой задания может быть только группа"
        )


def _notify_journal_structure_changed(session: AsyncSession) -> None:
    """ARG-127: разослать всем уже открытым клиентам, что структура изменилась —
    иначе они продолжат работать по устаревшему кэшу до фокуса/реконнекта."""
    after_commit(
        session, lambda: publish_journal_structure_changed(journal_structure_changed_event())
    )


async def create_program(
    session: AsyncSession, body: JournalProgramIn, created_by: int
) -> JournalProgramOut:
    exists = await session.scalar(
        select(JournalProgram.id).where(JournalProgram.starts_on == body.starts_on)
    )
    if exists is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Задание с такой датой старта уже есть"
        )
    await _validate_chat_room(session, body.chat_room_id)
    program = JournalProgram(
        starts_on=body.starts_on,
        title=body.title,
        description=body.description,
        chat_room_id=body.chat_room_id,
        created_by=created_by,
    )
    program.sections = [
        JournalSection(
            key=s.key,
            position=i,
            emoji=s.emoji,
            label=s.label,
            heading=s.heading,
            placeholder=s.placeholder,
            input_type=s.input_type,
            requires_media=s.requires_media,
        )
        for i, s in enumerate(body.sections)
    ]
    session.add(program)
    await session.flush()
    await session.refresh(program, ["sections"])
    _notify_journal_structure_changed(session)
    return _program_out(program)


async def update_program(
    session: AsyncSession, program_id: int, body: JournalProgramUpdate
) -> JournalProgramOut:
    program = await session.scalar(
        select(JournalProgram)
        .options(selectinload(JournalProgram.sections))
        .where(JournalProgram.id == program_id)
    )
    if program is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Задание не найдено")

    fields = body.model_fields_set
    if "starts_on" in fields and body.starts_on is not None:
        clash = await session.scalar(
            select(JournalProgram.id).where(
                JournalProgram.starts_on == body.starts_on,
                JournalProgram.id != program_id,
            )
        )
        if clash is not None:
            raise HTTPException(
                status.HTTP_409_CONFLICT, "Задание с такой датой старта уже есть"
            )
        program.starts_on = body.starts_on
    if "title" in fields:
        program.title = body.title
    if "description" in fields:
        program.description = body.description
    if "chat_room_id" in fields:
        await _validate_chat_room(session, body.chat_room_id)
        program.chat_room_id = body.chat_room_id
    if body.sections is not None:
        # Полная замена набора разделов (delete-orphan подчистит старые). ВАЖНО:
        # сначала снять старые и ФЛАШНУТЬ отдельно — иначе unit-of-work шлёт INSERT
        # новых строк раньше DELETE старых в одном flush, а ключ раздела при обычном
        # редактировании текста почти всегда не меняется → UniqueViolationError на
        # uq_journal_sections_program_key (regression, см. test_journal_structure.py).
        program.sections = []
        await session.flush()
        program.sections = [
            JournalSection(
                key=s.key,
                position=i,
                emoji=s.emoji,
                label=s.label,
                heading=s.heading,
                placeholder=s.placeholder,
                input_type=s.input_type,
                requires_media=s.requires_media,
            )
            for i, s in enumerate(body.sections)
        ]
    await session.flush()
    await session.refresh(program, ["sections"])
    _notify_journal_structure_changed(session)
    return _program_out(program)


async def delete_program(session: AsyncSession, program_id: int) -> None:
    programs = await load_programs(session)
    if not any(p.id == program_id for p in programs):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Задание не найдено")
    # Нельзя удалить самое раннее задание — оно задаёт начало программы, и без него
    # дни между его стартом и следующим заданием остались бы без структуры.
    earliest = min(programs, key=lambda p: p.starts_on)
    if earliest.id == program_id:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Нельзя удалить самое раннее задание"
        )
    program = await session.get(JournalProgram, program_id)
    if program is not None:
        await session.delete(program)
        await session.flush()
        _notify_journal_structure_changed(session)
