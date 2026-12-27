"""Членство в парах и пересчёт завершённости парных задач."""
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import ColumnElement, and_, func, select
from sqlalchemy import delete as sa_delete
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.task import Task, TaskAssignment, TaskPair, TaskPairMember, TaskSubmission
from app.models.user import User
from app.schemas.task import MeetingUpdate
from app.services.tasks.access import load_task
from app.services.tasks.assignments import assert_assignees_exist
from app.services.tasks.calendar import sync_task_calendar_event
from app.services.tasks.events import fan_out_task_event
from app.ws import schemas as ws_schemas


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


async def replace_pair_member(
    session: AsyncSession, task_id: int, pair_id: int, body: dict[str, int]
) -> None:
    """Заменить участника пары: `{old_user_id, new_user_id}`. Разрешено ТОЛЬКО пока
    внутри пары ещё ничего не выдано (нет перекрёстных задач), иначе 409.
    """
    task = await load_task(session, task_id)
    pair = await load_pair(session, pair_id)
    if pair.task_id != task.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pair not found")

    old_id = body.get("old_user_id")
    new_id = body.get("new_user_id")
    if old_id is None or new_id is None:
        raise HTTPException(422, "old_user_id and new_user_id are required")

    # Внутри пары уже что-то выдано? Тогда замена запрещена.
    existing_cross = await session.scalar(
        select(func.count())
        .select_from(Task)
        .where(Task.pair_id == pair.id, Task.deleted_at.is_(None))
    )
    if existing_cross:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Cannot replace: tasks already exchanged"
        )

    member = await session.scalar(
        select(TaskPairMember).where(
            TaskPairMember.pair_id == pair.id, TaskPairMember.user_id == old_id
        )
    )
    if member is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pair member not found")
    await assert_assignees_exist(session, [new_id])
    # new_id не должен уже быть в паре этого задания (UNIQUE поймает, но дадим 409).
    clash = await session.scalar(
        select(TaskPairMember.id).where(
            TaskPairMember.task_id == task.id, TaskPairMember.user_id == new_id
        )
    )
    if clash is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "User already in a pair")

    member.user_id = new_id
    if pair.meeting_organizer_id == old_id:
        pair.meeting_organizer_id = new_id
    # Перекинуть назначение родительского pair-задания на нового участника.
    old_assignment = await session.scalar(
        select(TaskAssignment).where(
            TaskAssignment.task_id == task.id, TaskAssignment.user_id == old_id
        )
    )
    if old_assignment is not None:
        old_assignment.user_id = new_id
    await session.flush()
    await fan_out_task_event(session, task, ws_schemas.task_updated_event(task.id))


async def delete_pair(session: AsyncSession, task_id: int, pair_id: int) -> None:
    """Расформировать пару (мягко). Скрывает перекрёстные задачи пары и снимает их
    дедлайн-события; родительские назначения обоих участников удаляются. Скрытое
    админское действие.
    """
    task = await load_task(session, task_id)
    pair = await load_pair(session, pair_id)
    if pair.task_id != task.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pair not found")

    member_ids = await pair_member_ids(session, pair.id)
    now = datetime.now(UTC)
    pair.deleted_at = now

    # Мягко удалить перекрёстные задачи пары + снять их дедлайн-события.
    cross_tasks = list(
        (
            await session.execute(
                select(Task).where(Task.pair_id == pair.id, Task.deleted_at.is_(None))
            )
        )
        .scalars()
        .all()
    )
    for ct in cross_tasks:
        ct.deleted_at = now
        await sync_task_calendar_event(session, ct)

    # Родительские назначения участников этой пары больше не нужны.
    await session.execute(
        sa_delete(TaskAssignment).where(
            TaskAssignment.task_id == task.id,
            TaskAssignment.user_id.in_(member_ids),
        )
    )
    await session.flush()
    await fan_out_task_event(session, task, ws_schemas.task_updated_event(task.id))


async def update_meeting(
    session: AsyncSession, task_id: int, pair_id: int, body: MeetingUpdate, current_user: User
) -> None:
    """Назначить/перенести/отменить встречу пары. Только организатор встречи (иначе
    403). Информационное поле — уведомления не шлём (люди общаются вне системы).
    """
    task = await load_task(session, task_id)
    pair = await load_pair(session, pair_id)
    if pair.task_id != task.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pair not found")
    if current_user.role != "admin" and current_user.id != pair.meeting_organizer_id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Only the meeting organizer may manage it"
        )
    pair.meeting_at = body.meeting_at
    await session.flush()
    await fan_out_task_event(session, task, ws_schemas.task_updated_event(task.id))
