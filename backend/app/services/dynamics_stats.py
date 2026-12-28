"""Посуточная оценка дневника и статусы календаря."""
from datetime import date, timedelta

from typing_extensions import TypedDict

from app.schemas.journal import DayStatus, RecentDay
from app.services.journal import Timeline, journal_category, required_keys_for

# Наборы без расписания используют 28-дневное окно Динамики.
DEFAULT_PROGRAM_DAYS = 28
# Окно вокруг сегодня: 5 прошлых + сегодня + 3 будущих = 9 ячеек.
WINDOW_PAST = 5
WINDOW_FUTURE = 3


class StatsResult(TypedDict):
    closed_days: set[date]
    overdue_dates: list[date]
    partial_dates: list[date]
    streak: int
    today_cats: list[str]
    pardoned: set[date]


def journal_categories_by_day(messages: list[tuple[date, str | None]]) -> dict[date, set[str]]:
    per_day: dict[date, set[str]] = {}
    for msg_date, content in messages:
        cat = journal_category(content)
        if cat is None:
            continue
        per_day.setdefault(msg_date, set()).add(cat)
    return per_day


def calculate_stats(
    per_day: dict[date, set[str]],
    pardons: list[date],
    program_start: date,
    timeline: Timeline,
    credits: list[date] | None = None,
    *,
    today: date,
    program_days: int = DEFAULT_PROGRAM_DAYS,
) -> StatsResult:
    # После окончания программы новые просрочки не появляются, стрик сохраняется.
    program_end = program_start + timedelta(days=program_days - 1)
    today = min(today, program_end)
    yesterday = today - timedelta(days=1)
    pardoned = set(pardons)

    # Дни, закрытые ВСЕМИ разделами задания, активного В ЭТОТ день, ИЛИ зачтённые
    # админом вручную (credits) — для стрика/просрочек считаются равнозначно.
    # required_keys_for учитывает смену структуры: прошлый день оценивается по
    # заданию, действовавшему тогда, поэтому история не ломается.
    closed_days: set[date] = {
        d
        for d, cats in per_day.items()
        if (req := required_keys_for(d, timeline)) and req <= cats
    }
    if credits:
        closed_days |= set(credits)
    today_cats = list(per_day.get(today, set()))

    # Дни с просрочкой: прошедшие дни >= program_start с непустым заданием,
    # не закрытые и не помилованные. Частичные дни (что-то написано, но не все
    # разделы) — отдельно; правил Динамики они НЕ меняют: как и пустой день, идут
    # в просрочку и рвут стрик (см. docs/DYNAMICS.md), partial_dates — только для
    # отображения/счётчика в интерфейсе.
    overdue_dates: list[date] = []
    partial_dates: list[date] = []
    if yesterday >= program_start:
        check = program_start
        while check <= yesterday:
            required = required_keys_for(check, timeline)
            if required and check not in closed_days and check not in pardoned:
                overdue_dates.append(check)
                if per_day.get(check):
                    partial_dates.append(check)
            check += timedelta(days=1)

    # Стрик: последовательность закрытых/помилованных дней назад от текущего.
    streak = 0
    if today in closed_days:
        streak += 1
    check = yesterday
    while check >= program_start:
        if check in closed_days or check in pardoned:
            streak += 1
            check -= timedelta(days=1)
        else:
            break

    return {
        "closed_days": closed_days,
        "overdue_dates": overdue_dates,
        "partial_dates": partial_dates,
        "streak": streak,
        "today_cats": today_cats,
        "pardoned": pardoned,
    }


def build_day_statuses(
    closed_days: set[date],
    pardoned: set[date],
    program_start: date,
    credited: set[date] | None = None,
    *,
    today: date,
    window_start: date | None = None,
    window_end: date | None = None,
    partial: set[date] | None = None,
    program_days: int = DEFAULT_PROGRAM_DAYS,
) -> list[RecentDay]:
    credited = credited or set()
    partial = partial or set()
    program_end = program_start + timedelta(days=program_days - 1)

    # Окно по умолчанию: WINDOW_PAST дней назад → сегодня → WINDOW_FUTURE дней
    # вперёд. Круг Экспедиции запрашивает статус всего своего периода — передаёт
    # свои границы (см. app/api/dashboard.py).
    # Хронологический порядок: старые слева, новые справа.
    window_start = window_start if window_start is not None else today - timedelta(days=WINDOW_PAST)
    window_end = window_end if window_end is not None else today + timedelta(days=WINDOW_FUTURE)

    result: list[RecentDay] = []
    d = window_start
    while d <= window_end:
        if d < program_start or d > program_end:
            st: DayStatus = "before_start"
        elif d > today:
            st = "upcoming"
        elif d == today:
            st = "today_closed" if d in closed_days else "today_open"
        elif d in credited:
            # Зачтён админом вручную — отличаем от органически закрытого дня.
            st = "credited"
        elif d in closed_days:
            st = "closed"
        elif d in pardoned:
            st = "pardoned"
        elif d in partial:
            st = "partial"
        else:
            st = "missed"
        result.append(RecentDay(date=d, status=st))
        d += timedelta(days=1)
    return result
