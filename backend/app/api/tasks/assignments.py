from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_admin
from app.db.session import get_session
from app.models.task import TaskSubmission
from app.models.user import User
from app.schemas.task import AdminAssignmentOut, AssignmentDeadlineUpdate
from app.services.media import presign_asset_urls
from app.services.tasks import effective_deadline, get_or_create_assignment, load_task
from app.services.tasks.queries import get_task_assignments
from app.services.users import avatar_url

router = APIRouter()


@router.get("/{task_id}/assignments", response_model=list[AdminAssignmentOut])
async def list_task_assignments(
    task_id: int,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[AdminAssignmentOut]:
    return await get_task_assignments(session, task_id)


@router.patch("/{task_id}/assignments/{user_id}/deadline", response_model=AdminAssignmentOut)
async def update_assignment_deadline(
    task_id: int,
    user_id: int,
    body: AssignmentDeadlineUpdate,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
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
