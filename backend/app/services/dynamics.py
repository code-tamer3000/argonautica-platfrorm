"""Расчёт динамики дневника, помилования и ручные зачёты."""
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.journal import JournalCredit, JournalPardon
from app.models.message import Message
from app.models.plan import Plan
from app.models.user import User
from app.schemas.journal import (
    AdminDynamicsOut,
    DynamicsSummary,
    MyDynamicsOut,
    OverdueTaskOut,
    PardonRequest,
    RecentDay,
    UserDynamicsOut,
)
from app.services.dynamics_queries import (
    ProgramWindow,
    frozen_today,
    load_intake_ends,
    load_intake_starts,
    load_journal_messages_by_user,
    load_pardons,
    load_program_window,
    load_user_entries,
    program_start_for,
)
from app.services.dynamics_stats import (
    DEFAULT_PROGRAM_DAYS,
    StatsResult,
    build_day_statuses,
    calculate_stats,
    journal_categories_by_day,
)
from app.services.expedition import get_stage_spans
from app.services.journal import intake_window_closed, load_timeline, platform_day, platform_today
from app.services.media import presign_asset_urls
from app.services.tasks import late_submissions_count, overdue_tasks_for
from app.services.users import avatar_url

MAX_PARDONS = 5

# Пороги подсветки кандидата в Междумирье для админа (ARG-132/ARG-128
# «Готово, когда»): ЛЮБОЕ из двух условий (ИЛИ), только на discipline_tracked
# тарифе. Тот же порог задач синхронен с LATE_SUBMISSIONS_LIMIT на фронте
# (TaskComposer.tsx) — это разные метрики (просрочка vs поздняя сдача), но оба
# отсчитывают «до Междумирья», держим числа согласованными намеренно.
LIMBO_ELIGIBLE_OVERDUE_TASKS = 3
LIMBO_ELIGIBLE_OVERDUE_DIARY_DAYS = 5


@dataclass(frozen=True)
class _UserProgress:
    window: ProgramWindow
    window_closed_on: date | None
    as_of: date
    stats: StatsResult
    pardons_used: int
    credits: set[date]


async def _load_user_progress(
    session: AsyncSession, user: User, *, freeze_on_graduation: bool
) -> _UserProgress:
    timeline = await load_timeline(session)
    window = await load_program_window(session, user, timeline)
    window_closed_on = await intake_window_closed(session, user.intake_id)
    as_of = (
        frozen_today(user, window_closed_on)
        if freeze_on_graduation
        else window_closed_on or platform_today()
    )
    messages, pardons, credits = await load_user_entries(
        session, user.id, timeline, window.start, as_of
    )
    # my-stats определяет текущий день на момент расчёта, календарь фиксирует
    # его до выборки сообщений и использует для всего ответа.
    stats_day = as_of if freeze_on_graduation else window_closed_on or platform_today()
    stats = calculate_stats(
        journal_categories_by_day(messages),
        pardons,
        window.start,
        timeline,
        credits,
        today=stats_day,
        program_days=window.days,
    )
    return _UserProgress(window, window_closed_on, as_of, stats, len(pardons), set(credits))


def _days_between(start: date, end: date) -> set[date]:
    if end < start:
        return set()
    return {start + timedelta(days=n) for n in range((end - start).days + 1)}


def _participant_day_statuses(
    user: User, progress: _UserProgress, window_start: date, window_end: date
) -> list[RecentDay]:
    closed_days = progress.stats["closed_days"]
    if user.role == "admin":
        # На Круге Экспедиции прожитые дни админа закрашиваются автоматически.
        closed_days = closed_days | _days_between(progress.window.start, progress.as_of)
    return build_day_statuses(
        closed_days,
        progress.stats["pardoned"],
        progress.window.start,
        progress.credits,
        today=progress.as_of,
        window_start=window_start,
        window_end=window_end,
        partial=set(progress.stats["partial_dates"]),
        program_days=progress.window.days,
    )


async def get_my_day_statuses(
    session: AsyncSession,
    current_user: User,
    window_start: date,
    window_end: date,
) -> list[RecentDay]:
    """Статусы Круга Экспедиции за указанный диапазон, в том числе для выпускника."""
    progress = await _load_user_progress(session, current_user, freeze_on_graduation=True)
    return _participant_day_statuses(current_user, progress, window_start, window_end)


def _build_my_stats(
    stats: StatsResult,
    window: ProgramWindow,
    pardons_used: int,
    *,
    window_closed: bool = False,
    overdue_tasks: list[OverdueTaskOut] | None = None,
    late_count: int = 0,
) -> MyDynamicsOut:
    program_end = window.end
    return MyDynamicsOut(
        streak=stats["streak"],
        overdue_dates=stats["overdue_dates"],
        pardons_used=pardons_used,
        pardons_remaining=max(0, MAX_PARDONS - pardons_used),
        today_progress=stats["today_cats"],
        program_start=window.start,
        program_days=window.days,
        window_closed=window_closed,
        partial_count=len(stats["partial_dates"]),
        closed_count=sum(1 for d in stats["closed_days"] if window.start <= d <= program_end),
        overdue_tasks=overdue_tasks or [],
        late_submissions_count=late_count,
    )


async def get_my_stats(
    current_user: User,
    session: AsyncSession,
) -> MyDynamicsOut:
    progress = await _load_user_progress(session, current_user, freeze_on_graduation=False)
    overdue_tasks = await overdue_tasks_for(session, current_user)
    late_count = await late_submissions_count(session, current_user)
    return _build_my_stats(
        progress.stats,
        progress.window,
        progress.pardons_used,
        window_closed=progress.window_closed_on is not None,
        overdue_tasks=[
            OverdueTaskOut(task_id=tid, title=title, deadline_at=deadline)
            for tid, title, deadline in overdue_tasks
        ],
        late_count=late_count,
    )


async def get_my_days(
    current_user: User,
    session: AsyncSession,
) -> list[RecentDay]:
    """Полный календарь программы. Ручной зачёт отображается как закрытый день."""
    progress = await _load_user_progress(session, current_user, freeze_on_graduation=True)
    days = _participant_day_statuses(
        current_user, progress, progress.window.start, progress.window.end
    )
    return [
        RecentDay(date=d.date, status="closed" if d.status == "credited" else d.status)
        for d in days
    ]


async def use_pardon(
    body: PardonRequest,
    current_user: User,
    session: AsyncSession,
) -> MyDynamicsOut:
    if await intake_window_closed(session, current_user.intake_id) is not None:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Окно набора закрыто — архив только для чтения"
        )
    timeline = await load_timeline(session)
    window = await load_program_window(session, current_user, timeline)
    today = platform_today()

    if body.date >= today:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Помиловать можно только прошедший день")
    if body.date < window.start:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "День раньше начала программы")
    if body.date > window.end:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "День после окончания экспедиции")

    existing_pardons = await load_pardons(session, current_user.id)
    if len(existing_pardons) >= MAX_PARDONS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Все помилования использованы")

    if body.date in existing_pardons:
        raise HTTPException(status.HTTP_409_CONFLICT, "Этот день уже помилован")

    session.add(JournalPardon(user_id=current_user.id, date=body.date))
    await session.flush()

    messages, pardons, credits = await load_user_entries(
        session, current_user.id, timeline, window.start, today
    )
    stats = calculate_stats(
        journal_categories_by_day(messages),
        pardons,
        window.start,
        timeline,
        credits,
        today=platform_today(),
        program_days=window.days,
    )
    return _build_my_stats(stats, window, len(pardons))


async def credit_day(
    session: AsyncSession, user_id: int, day: date, granted_by: int
) -> None:
    """Зачесть админом день пользователю (идемпотентно)."""
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Пользователь не найден")

    # Окно считаем от набора именно этого пользователя — «раньше начала программы»
    # у участников разных наборов наступает в разные даты.
    window = await load_program_window(session, user, await load_timeline(session))
    today = platform_today()
    if day < window.start:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "День раньше начала программы")
    if day > today:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Нельзя зачесть будущий день")

    existing = await session.scalar(
        select(JournalCredit).where(
            JournalCredit.user_id == user_id, JournalCredit.date == day
        )
    )
    if existing is None:
        session.add(JournalCredit(user_id=user_id, date=day, granted_by=granted_by))
        await session.flush()

    # Если пользователь потратил на этот день помилование («кита») — возвращаем его:
    # раз админ зачёл день, кит был не нужен. Удаляем pardon → pardons_remaining растёт.
    pardon = await session.scalar(
        select(JournalPardon).where(
            JournalPardon.user_id == user_id, JournalPardon.date == day
        )
    )
    if pardon is not None:
        await session.delete(pardon)
        await session.flush()


async def uncredit_day(session: AsyncSession, user_id: int, day: date) -> None:
    """Снять ранее выданный админом зачёт дня (идемпотентно)."""
    existing = await session.scalar(
        select(JournalCredit).where(
            JournalCredit.user_id == user_id, JournalCredit.date == day
        )
    )
    if existing is not None:
        await session.delete(existing)
        await session.flush()


async def get_all_dynamics(
    session: AsyncSession,
    intake_ids: Sequence[int] | None = None,
    plan_ids: Sequence[int] | None = None,
) -> AdminDynamicsOut:
    """Сводка + статистика участников для страницы Динамика в панели.

    `intake_ids`/`plan_ids` ограничивает выдачу набором(ами)/тарифом(ами): и
    список, и сводные счётчики считаются только по этим участникам. `None` —
    все наборы/тарифы сразу.
    """
    timeline = await load_timeline(session)
    intake_starts = await load_intake_starts(session)
    intake_ends = await load_intake_ends(session)

    stmt = (
        select(User, Plan.name, Plan.discipline_tracked)
        .outerjoin(Plan, Plan.id == User.plan_id)
        .where(User.role == "participant")
    )
    if intake_ids is not None:
        stmt = stmt.where(User.intake_id.in_(list(intake_ids)))
    if plan_ids is not None:
        stmt = stmt.where(User.plan_id.in_(list(plan_ids)))
    rows = (await session.execute(stmt.order_by(User.display_name))).all()
    participants = [row[0] for row in rows]
    plan_name_by_user: dict[int, str | None] = {row[0].id: row[1] for row in rows}
    # Тариф отмечен как «учитывать дисциплину» (ARG-129) — только на нём кандидат
    # может быть подсвечен для ручного перевода в Междумирье (ARG-132).
    discipline_tracked_by_user: dict[int, bool] = {
        row[0].id: bool(row[2]) for row in rows
    }

    if not participants:
        return AdminDynamicsOut(
            summary=DynamicsSummary(
                total_participants=0,
                active_today=0,
                journal_today=0,
                no_overdue=0,
                avg_streak=0.0,
            ),
            users=[],
        )

    user_ids = [u.id for u in participants]
    # Аватар — presigned media-URL (приоритет) либо legacy user.avatar_url.
    avatar_media_ids = {u.avatar_media_id for u in participants if u.avatar_media_id is not None}
    signed_avatars = await presign_asset_urls(session, avatar_media_ids)
    # У каждого участника своё начало окна — дата старта его набора. Сообщения
    # тянем от самого раннего из них, дальше режем по каждому пользователю.
    participant_intakes = {u.intake_id for u in participants if u.intake_id is not None}
    spans_by_intake = {
        intake_id: await get_stage_spans(session, intake_id) for intake_id in participant_intakes
    }
    start_by_user = {
        u.id: (
            spans_by_intake[u.intake_id][0].air_date
            if u.intake_id in spans_by_intake and spans_by_intake[u.intake_id]
            else program_start_for(u, intake_starts, timeline)
        )
        for u in participants
    }
    days_by_intake = {
        intake_id: (
            spans[-1].day_to if spans else DEFAULT_PROGRAM_DAYS
        )
        for intake_id, spans in spans_by_intake.items()
    }
    days_by_user = {
        u.id: days_by_intake[u.intake_id] if u.intake_id is not None else DEFAULT_PROGRAM_DAYS
        for u in participants
    }
    earliest_start = min(start_by_user.values())
    today = platform_today()
    today_start = datetime(today.year, today.month, today.day, tzinfo=UTC)

    msgs_by_user = await load_journal_messages_by_user(
        session, user_ids, timeline, earliest_start, today
    )

    # Кто отправил ЛЮБОЕ сообщение сегодня (активность на платформе).
    active_rows = await session.execute(
        select(Message.sender_id).distinct().where(
            Message.sender_id.in_(user_ids),
            Message.deleted_at.is_(None),
            Message.created_at >= today_start,
        )
    )
    active_today_ids: set[int] = {row[0] for row in active_rows.all()}

    # Помилования.
    pardon_rows = await session.execute(
        select(JournalPardon.user_id, JournalPardon.date).where(
            JournalPardon.user_id.in_(user_ids)
        )
    )
    pardons_by_user: dict[int, list[date]] = {}
    for uid, d in pardon_rows.all():
        pardons_by_user.setdefault(uid, []).append(d)

    # Ручные зачёты дней админом.
    credit_rows = await session.execute(
        select(JournalCredit.user_id, JournalCredit.date).where(
            JournalCredit.user_id.in_(user_ids)
        )
    )
    credits_by_user: dict[int, list[date]] = {}
    for uid, d in credit_rows.all():
        credits_by_user.setdefault(uid, []).append(d)

    users_out: list[UserDynamicsOut] = []
    for user in participants:
        messages = msgs_by_user.get(user.id, [])
        pardons = pardons_by_user.get(user.id, [])
        credits = credits_by_user.get(user.id, [])
        user_start = start_by_user[user.id]
        per_day = journal_categories_by_day(messages)
        # Выпускник: считаем его путь по состоянию на день выпуска — что он делал,
        # видно целиком, но экспедиция для него закончилась и дальше не «идёт».
        # Окно набора закрыто (ARG-96), но человек не выпускник — тот же приём:
        # замораживаем на дате закрытия, иначе просрочки копились бы бесконечно.
        graduated_on = platform_day(user.graduated_at) if user.graduated_at else None
        window_ends_on = intake_ends.get(user.intake_id) if user.intake_id else None
        window_closed_on = (
            window_ends_on if window_ends_on and today > window_ends_on else None
        )
        as_of = graduated_on or window_closed_on or today
        stats = calculate_stats(
            per_day, pardons, user_start, timeline, credits,
            today=as_of, program_days=days_by_user[user.id],
        )
        recent = build_day_statuses(
            stats["closed_days"],
            stats["pardoned"],
            user_start,
            set(credits),
            today=as_of,
            partial=set(stats["partial_dates"]),
            program_days=days_by_user[user.id],
        )
        journal_today = graduated_on is None and today in stats["closed_days"]
        overdue_tasks = await overdue_tasks_for(session, user)
        late_count = await late_submissions_count(session, user)
        limbo_eligible = discipline_tracked_by_user.get(user.id, False) and (
            len(overdue_tasks) >= LIMBO_ELIGIBLE_OVERDUE_TASKS
            or len(stats["overdue_dates"]) >= LIMBO_ELIGIBLE_OVERDUE_DIARY_DAYS
        )
        users_out.append(
            UserDynamicsOut(
                user_id=user.id,
                display_name=user.display_name,
                username=user.username,
                avatar_url=avatar_url(user, signed_avatars),
                streak=stats["streak"],
                overdue_count=len(stats["overdue_dates"]),
                partial_count=len(stats["partial_dates"]),
                pardons_used=len(pardons),
                active_today=user.id in active_today_ids,
                journal_today=journal_today,
                recent_days=recent,
                graduated_at=user.graduated_at,
                intake_id=user.intake_id,
                plan_id=user.plan_id,
                plan_name=plan_name_by_user.get(user.id),
                overdue_tasks_count=len(overdue_tasks),
                late_submissions_count=late_count,
                limbo_eligible=limbo_eligible,
            )
        )

    # Сводка — про тех, кто ещё в пути: выпускники в ней только размыли бы цифры
    # (у них навсегда «сегодня не писал»). В списке они при этом остаются.
    ongoing = [u for u in users_out if u.graduated_at is None]
    total = len(ongoing)
    streaks = [u.streak for u in ongoing]
    summary = DynamicsSummary(
        total_participants=total,
        active_today=sum(1 for u in ongoing if u.active_today),
        journal_today=sum(1 for u in ongoing if u.journal_today),
        no_overdue=sum(1 for u in ongoing if u.overdue_count == 0),
        avg_streak=round(sum(streaks) / total, 1) if total else 0.0,
        partial_total=sum(u.partial_count for u in ongoing),
    )
    return AdminDynamicsOut(summary=summary, users=users_out)


async def get_admin_user_days(session: AsyncSession, user_id: int) -> list[RecentDay]:
    """Полный календарь экспедиции одного участника — раскрытие карточки в
    админской Динамике по клику (список `get_all_dynamics` отдаёт только ±окно
    вокруг сегодня, см. WINDOW_PAST/WINDOW_FUTURE)."""
    user = await session.get(User, user_id)
    if user is None or user.role != "participant":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Участник не найден")

    timeline = await load_timeline(session)
    intake_ends = await load_intake_ends(session)
    window = await load_program_window(session, user, timeline)

    graduated_on = platform_day(user.graduated_at) if user.graduated_at else None
    window_ends_on = intake_ends.get(user.intake_id) if user.intake_id else None
    today = platform_today()
    window_closed_on = window_ends_on if window_ends_on and today > window_ends_on else None
    as_of = graduated_on or window_closed_on or today

    messages, pardons, credits = await load_user_entries(
        session, user.id, timeline, window.start, as_of
    )
    per_day = journal_categories_by_day(messages)

    stats = calculate_stats(
        per_day, pardons, window.start, timeline, credits,
        today=as_of, program_days=window.days,
    )
    return build_day_statuses(
        stats["closed_days"],
        stats["pardoned"],
        window.start,
        set(credits),
        today=as_of,
        window_start=window.start,
        window_end=window.end,
        partial=set(stats["partial_dates"]),
        program_days=window.days,
    )
