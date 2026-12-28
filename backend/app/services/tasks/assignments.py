"""Назначения, статусы и персональные дедлайны задач."""
from datetime import datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.task import Task, TaskAssignment, TaskSubmission
from app.models.user import User
from app.schemas.task import AdminAssignmentOut, AssignmentDeadlineUpdate
from app.services.media import presign_asset_urls
from app.services.tasks.access import load_task
from app.services.users import avatar_url


async def get_or_create_assignment(
    session: AsyncSession, task: Task, user: User
) -> TaskAssignment:
    """Назначение юзера на задачу.

    common → создаём лениво (как ленивое членство в канале, п.3). individual →
    должно уже существовать, иначе 403 (адресатов задаёт только автор).
    """
    assignment = await session.scalar(
        select(TaskAssignment).where(
            TaskAssignment.task_id == task.id,
            TaskAssignment.user_id == user.id,
        )
    )
    if assignment is not None:
        return assignment
    if task.type not in ("common", "structure"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "No access to this task")

    assignment = TaskAssignment(task_id=task.id, user_id=user.id)
    session.add(assignment)
    try:
        await session.flush()
    except IntegrityError:
        # Гонка (blue/green или двойной запрос) — строка уже создана, перечитываем.
        await session.rollback()
        assignment = await session.scalar(
            select(TaskAssignment).where(
                TaskAssignment.task_id == task.id,
                TaskAssignment.user_id == user.id,
            )
        )
        assert assignment is not None
    return assignment


def task_status(
    task_type: str, deadline: datetime | None, status: str | None, now: datetime
) -> str | None:
    """A structure's stored submission becomes reviewable at its deadline."""
    if task_type == "structure" and deadline:
        if status == "submitted" and now < deadline:
            return "in_progress"
        if status is None and now >= deadline:
            return "missed"
    return status


def deadline_soon(deadline_at: datetime | None, now: datetime, days: int) -> bool:
    """«Горит» ли дедлайн: задан и наступает в пределах `days` (и ещё не прошёл)."""
    if deadline_at is None:
        return False
    return now <= deadline_at <= now + timedelta(days=days)


def effective_deadline(task: Task, assignment: TaskAssignment | None) -> datetime | None:
    """Дедлайн для конкретного назначения: персональный override
    (`task_assignments.deadline_at`, только у common — ARG-133), иначе дедлайн
    самой задачи как есть."""
    if assignment is not None and assignment.deadline_at is not None:
        return assignment.deadline_at
    return task.deadline_at


async def assert_assignees_exist(session: AsyncSession, user_ids: list[int]) -> None:
    """Все переданные user_id должны существовать, иначе 422."""
    if not user_ids:
        return
    found = await session.execute(
        select(User.id).where(User.id.in_(user_ids))
    )
    if set(found.scalars().all()) != set(user_ids):
        # 422 как у pydantic-валидации (константа Starlette переименована).
        raise HTTPException(422, "Assignee not found")


async def update_assignment_deadline(
    session: AsyncSession, task_id: int, user_id: int, body: AssignmentDeadlineUpdate
) -> AdminAssignmentOut:
    """Продлить (или снять override) дедлайн ОДНОМУ участнику общей задачи, не
    трогая дедлайн остальных (ARG-133). Только для `type='common'` — у
    individual/pair/stream дедлайн уже осмысленно один через саму задачу.

    Если у участника ещё нет строки назначения (не сдавал) — создаём её здесь
    же (лениво, как get_or_create_assignment), иначе продлевать было бы нечему.
    """
    task = await load_task(session, task_id)
    if task.type != "common":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Персональный дедлайн доступен только для общих задач",
        )
    target = await session.get(User, user_id)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Пользователь не найден")

    assignment = await get_or_create_assignment(session, task, target)
    assignment.deadline_at = body.deadline_at
    await session.flush()

    submission_count = (
        await session.scalar(
            select(func.count())
            .select_from(TaskSubmission)
            .where(TaskSubmission.assignment_id == assignment.id)
        )
    ) or 0
    signed = await presign_asset_urls(
        session, {target.avatar_media_id} if target.avatar_media_id else set()
    )
    return AdminAssignmentOut(
        assignment_id=assignment.id,
        user_id=target.id,
        display_name=target.display_name,
        avatar_url=avatar_url(target, signed),
        status=assignment.status,
        late=assignment.late,
        reviewed_at=assignment.reviewed_at,
        submission_count=submission_count,
        deadline_at=effective_deadline(task, assignment),
    )
