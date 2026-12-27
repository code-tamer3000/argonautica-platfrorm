"""Членство в парах и пересчёт завершённости парных задач."""
from fastapi import HTTPException, status
from sqlalchemy import ColumnElement, and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.task import Task, TaskAssignment, TaskPair, TaskPairMember, TaskSubmission
from app.models.user import User


async def load_pair(session: AsyncSession, pair_id: int) -> TaskPair:
    """Пара существует и не удалена, иначе 404."""
    pair = await session.get(TaskPair, pair_id)
    if pair is None or pair.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pair not found")
    return pair


async def pair_member_ids(session: AsyncSession, pair_id: int) -> list[int]:
    """user_id обоих участников пары."""
    rows = await session.execute(
        select(TaskPairMember.user_id).where(TaskPairMember.pair_id == pair_id)
    )
    return list(rows.scalars().all())


async def assert_pair_member(
    session: AsyncSession, pair: TaskPair, user: User
) -> None:
    """Юзер — участник этой пары ИЛИ админ, иначе 403."""
    if user.role == "admin":
        return
    if user.id not in await pair_member_ids(session, pair.id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not a member of this pair")


async def partner_id(
    session: AsyncSession, pair: TaskPair, user_id: int
) -> int | None:
    """Второй участник пары для данного user_id (None, если сам не в паре)."""
    ids = await pair_member_ids(session, pair.id)
    others = [uid for uid in ids if uid != user_id]
    return others[0] if others else None


async def cross_task_of(
    session: AsyncSession, pair_id: int, author_id: int
) -> Task | None:
    """Перекрёстная задача, выданная данным автором в этой паре (если уже создана)."""
    task: Task | None = await session.scalar(
        select(Task).where(
            Task.pair_id == pair_id,
            Task.created_by == author_id,
            Task.deleted_at.is_(None),
        )
    )
    return task


def pair_both_submitted() -> ColumnElement[bool]:
    """Both members of the selected TaskPair have handed in work at least once."""
    cross_task = aliased(Task)
    cross_assignment = aliased(TaskAssignment)
    submitted_members = (
        select(func.count(func.distinct(cross_assignment.user_id)))
        .select_from(cross_task)
        .join(cross_assignment, cross_assignment.task_id == cross_task.id)
        .join(
            TaskPairMember,
            and_(
                TaskPairMember.pair_id == cross_task.pair_id,
                TaskPairMember.user_id == cross_assignment.user_id,
            ),
        )
        .where(
            cross_task.pair_id == TaskPair.id,
            cross_task.deleted_at.is_(None),
            select(TaskSubmission.id)
            .where(TaskSubmission.assignment_id == cross_assignment.id)
            .exists(),
        )
        .correlate(TaskPair)
        .scalar_subquery()
    )
    return submitted_members == 2


async def recompute_pair_completion(session: AsyncSession, pair: TaskPair) -> None:
    """Пересчитать статус родительского парного задания для пары.

    Пара завершена, когда ОБЕ перекрёстные задачи (по одной от каждого участника)
    приняты (accepted). Тогда назначения родительского pair-задания у обоих
    участников переводим в 'accepted'; иначе — держим в 'assigned' (откат, если
    приёмку сняли возвратом). Достаточно одной приёмки на каждую перекрёстную —
    это отражено уже в статусе назначения перекрёстной задачи.
    """
    cross_tasks = list(
        (
            await session.execute(
                select(Task).where(
                    Task.pair_id == pair.id, Task.deleted_at.is_(None)
                )
            )
        )
        .scalars()
        .all()
    )
    members = await pair_member_ids(session, pair.id)
    # Обе перекрёстные должны существовать и обе быть accepted.
    accepted_cross = 0
    for ct in cross_tasks:
        st = await session.scalar(
            select(TaskAssignment.status).where(TaskAssignment.task_id == ct.id)
        )
        if st == "accepted":
            accepted_cross += 1
    complete = len(cross_tasks) == 2 and accepted_cross == 2

    new_status = "accepted" if complete else "assigned"
    parent_assignments = list(
        (
            await session.execute(
                select(TaskAssignment).where(
                    TaskAssignment.task_id == pair.task_id,
                    TaskAssignment.user_id.in_(members),
                )
            )
        )
        .scalars()
        .all()
    )
    for a in parent_assignments:
        if a.status != new_status:
            a.status = new_status
    await session.flush()
