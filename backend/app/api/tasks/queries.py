from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.db.session import get_session
from app.models.user import User
from app.schemas.task import TaskListOut, TaskWithStatusOut
from app.services.tasks.queries import get_task_detail, get_task_list

router = APIRouter()


@router.get("", response_model=TaskListOut)
async def list_tasks(
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    intake_id: Annotated[int | None, Query()] = None,
) -> TaskListOut:
    return await get_task_list(session, current_user, intake_id)


@router.get("/{task_id}", response_model=TaskWithStatusOut)
async def get_task(
    task_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TaskWithStatusOut:
    return await get_task_detail(session, task_id, current_user)
