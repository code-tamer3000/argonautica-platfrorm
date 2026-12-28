"""Прогресс, внимание и статистика просрочек задач."""
from datetime import UTC, datetime

from sqlalchemy import ColumnElement, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.task import Task, TaskAssignment, TaskPair, TaskPairMember, TaskSubmission
from app.models.user import User
from app.services.graduation import is_graduated
from app.services.tasks.access import GRADUATE_VISIBLE_STATUSES, _visible_common_where
from app.services.tasks.assignments import effective_deadline
from app.services.tasks.pairs import pair_both_submitted


async def _graduate_progress(session: AsyncSession, user: User) -> tuple[int, int]:
    """(done, total) выпускника: знаменатель — сданные задачи, числитель — принятые."""
    rows = await session.execute(
        select(TaskAssignment.status)
        .join(Task, Task.id == TaskAssignment.task_id)
        .where(
            Task.deleted_at.is_(None),
            TaskAssignment.user_id == user.id,
            TaskAssignment.status.in_(GRADUATE_VISIBLE_STATUSES),
        )
    )
    statuses = [r[0] for r in rows.all()]
    return sum(1 for st in statuses if st == "accepted"), len(statuses)


async def compute_progress(session: AsyncSession, user: User) -> tuple[int, int]:
    """(done, total) прогресса юзера.

    total (Y) = число общих неудалённых задач + число персональных задач юзера
    (неудалённых): individual (в т.ч. перекрёстные внутри пар) + pair (родительское
    парное задание — у юзера есть назначение) + stream (поток, назначение на каждого
    участника сетки). done (X) = сколько из них зачтено
    (назначение в статусе 'accepted'). Для общих задача в total считается всегда, а в
    done — только если юзер её сдал и она принята.
    """
    if is_graduated(user):
        # У выпускника раздел схлопнут до сданных задач — прогресс считаем по ним же,
        # иначе знаменатель ссылался бы на задачи, которых он уже не видит.
        return await _graduate_progress(session, user)

    common_total = (
        await session.scalar(
            select(func.count())
            .select_from(Task)
            .where(*_visible_common_where(user), Task.deleted_at.is_(None))
        )
    ) or 0
    individual_total = (
        await session.scalar(
            select(func.count())
            .select_from(TaskAssignment)
            .join(Task, Task.id == TaskAssignment.task_id)
            .where(
                Task.type.in_(("individual", "pair", "stream")),
                Task.deleted_at.is_(None),
                TaskAssignment.user_id == user.id,
            )
        )
    ) or 0

    done = (
        await session.scalar(
            select(func.count())
            .select_from(TaskAssignment)
            .join(Task, Task.id == TaskAssignment.task_id)
            .where(
                Task.deleted_at.is_(None),
                TaskAssignment.user_id == user.id,
                TaskAssignment.status == "accepted",
            )
        )
    ) or 0

    return done, common_total + individual_total


async def attention_count(session: AsyncSession, user: User) -> int:
    """Сколько задач требуют внимания юзера (бейдж раздела «Задачи»).

    Считаем задачи, которые ещё ждут действия юзача и НЕ приняты:
      (1) назначения юзера (common и individual) в статусах, отличных от
          'accepted' — т.е. 'assigned' / 'submitted' / 'returned'. Приём задачи
          ('accepted') уменьшает счётчик; когда всё принято — 0. Выданное
          индивидуальное задание ('assigned') сразу учитывается;
      (2) непочатые общие задачи, у которых строки назначения ещё нет (ленивое
          создание при первой сдаче) — участнику всё равно есть что сдать.
    """
    if is_graduated(user):
        return 0  # экспедиция пройдена — сдавать больше нечего, бейдж пуст

    active_assignments = (
        await session.scalar(
            select(func.count())
            .select_from(TaskAssignment)
            .join(Task, Task.id == TaskAssignment.task_id)
            .where(
                Task.deleted_at.is_(None),
                TaskAssignment.user_id == user.id,
                TaskAssignment.status != "accepted",
            )
        )
    ) or 0

    interacted = select(TaskAssignment.task_id).where(
        TaskAssignment.user_id == user.id
    )
    new_common = (
        await session.scalar(
            select(func.count())
            .select_from(Task)
            .where(
                *_visible_common_where(user),
                Task.deleted_at.is_(None),
                Task.id.not_in(interacted),
            )
        )
    ) or 0

    return active_assignments + new_common


# Дедлайны раньше этой даты не считаются просрочкой ни для кого — иначе выкат
# фичи разом подсветил бы всю историю задач с уже прошедшим сроком. Значение —
# дата выката; в отличие от `journal_program_start` (Динамика, per-intake) эта
# константа глобальна: просрочка задачи не привязана к дате старта набора.
OVERDUE_TASKS_SINCE = datetime(2026, 9, 11, tzinfo=UTC)

# Статусы назначения, которые всё ещё считаются просрочкой при прошедшем
# дедлайне — 'submitted'/'accepted' уже не просрочка (что-то сдано и рассмотрено
# независимо от исхода 'submitted'; принято — тем более).
_OVERDUE_ASSIGNMENT_STATUSES = ("assigned", "returned")


async def overdue_tasks_for(
    session: AsyncSession, user: User, now: datetime | None = None
) -> list[tuple[int, str, datetime]]:
    """Задачи юзера с прошедшим (эффективным) дедлайном, ещё не сданные/не принятые.

    common (через `_visible_common_where`, включая те, где строки назначения ещё
    нет вообще — implicit-доступ, не открыл к сроку тоже просрочка; учитывает
    персональный override `task_assignments.deadline_at`, ARG-133) +
    individual/pair/stream (через явное назначение, дедлайн только задачный —
    override для них не заводится). Дедлайны раньше `OVERDUE_TASKS_SINCE` не
    учитываются. Возвращает (task_id, title, effective_deadline_at),
    отсортировано по дедлайну (старые сначала).
    """
    now = now or datetime.now(UTC)
    if is_graduated(user):
        return []  # экспедиция пройдена — новых просрочек для выпускника не считаем

    common_task_rows = (
        await session.execute(
            select(Task)
            .where(
                *_visible_common_where(user),
                Task.deleted_at.is_(None),
                Task.deadline_at.is_not(None),
            )
        )
    ).scalars().all()
    common_assignments: dict[int, TaskAssignment] = {}
    if common_task_rows:
        rows = await session.execute(
            select(TaskAssignment).where(
                TaskAssignment.task_id.in_([t.id for t in common_task_rows]),
                TaskAssignment.user_id == user.id,
            )
        )
        common_assignments = {a.task_id: a for a in rows.scalars().all()}

    result: list[tuple[int, str, datetime]] = []
    for t in common_task_rows:
        a = common_assignments.get(t.id)
        if a is not None and a.status not in _OVERDUE_ASSIGNMENT_STATUSES:
            continue  # сдано/принято — не просрочка
        deadline = effective_deadline(t, a)
        if deadline is not None and OVERDUE_TASKS_SINCE <= deadline < now:
            result.append((t.id, t.title, deadline))

    submitted_pair = (
        select(TaskPair.id)
        .join(TaskPairMember, TaskPairMember.pair_id == TaskPair.id)
        .where(
            TaskPair.task_id == Task.id,
            TaskPair.deleted_at.is_(None),
            TaskPairMember.user_id == user.id,
            pair_both_submitted(),
        )
        .exists()
    )
    individual_rows = await session.execute(
        select(Task.id, Task.title, Task.deadline_at)
        .join(TaskAssignment, TaskAssignment.task_id == Task.id)
        .where(
            Task.type.in_(("individual", "pair", "stream")),
            Task.deleted_at.is_(None),
            Task.deadline_at.is_not(None),
            Task.deadline_at >= OVERDUE_TASKS_SINCE,
            Task.deadline_at < now,
            TaskAssignment.user_id == user.id,
            TaskAssignment.status.in_(_OVERDUE_ASSIGNMENT_STATUSES),
            or_(Task.type != "pair", ~submitted_pair),
        )
    )
    for task_id, title, deadline_at in individual_rows.all():
        # Отфильтровано в SQL (Task.deadline_at.is_not(None)) — сужаем тип для mypy.
        assert deadline_at is not None
        result.append((task_id, title, deadline_at))
    result.sort(key=lambda row: row[2])
    return result


async def late_submissions_count(session: AsyncSession, user: User) -> int:
    """Сколько раз юзер сдавал задачу после дедлайна (`task_assignments.late`),
    считая с `users.discipline_reset_at` (NULL — с начала). Считаем по времени
    ПЕРВОЙ сдачи трека (та, что и ставит `late=True` при создании — см.
    `create_submission`), а не по `task_assignments.created_at`: для
    individual/pair/stream строка назначения создаётся при выдаче задачи, а не
    в момент сдачи, и её `created_at` не совпадает с моментом просрочки.
    """
    first_submission_at = (
        select(func.min(TaskSubmission.created_at))
        .where(TaskSubmission.assignment_id == TaskAssignment.id)
        .correlate(TaskAssignment)
        .scalar_subquery()
    )
    filters: list[ColumnElement[bool]] = [
        TaskAssignment.user_id == user.id,
        TaskAssignment.late.is_(True),
    ]
    if user.discipline_reset_at is not None:
        filters.append(first_submission_at >= user.discipline_reset_at)
    return (
        await session.scalar(
            select(func.count()).select_from(TaskAssignment).where(*filters)
        )
    ) or 0
