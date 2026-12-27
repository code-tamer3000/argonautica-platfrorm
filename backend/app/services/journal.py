"""Общие правила календаря и структуры дневника."""
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.intake import Intake
from app.models.journal import JournalProgram, JournalSection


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
