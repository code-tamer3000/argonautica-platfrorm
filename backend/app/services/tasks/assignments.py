"""Назначения, статусы и персональные дедлайны задач."""
from datetime import datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.task import Task, TaskAssignment
from app.models.user import User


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
