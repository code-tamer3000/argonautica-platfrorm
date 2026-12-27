from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_admin
from app.db.session import get_session
from app.models.user import User
from app.schemas.task import AdminAssignmentOut, AssignmentDeadlineUpdate
from app.services.tasks import assignments as assignment_service
from app.services.tasks.queries import get_task_assignments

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
    return await assignment_service.update_assignment_deadline(session, task_id, user_id, body)
