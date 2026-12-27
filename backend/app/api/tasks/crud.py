from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_admin
from app.db.session import get_session
from app.models.user import User
from app.schemas.task import TaskCreate, TaskOut, TaskUpdate
from app.services.tasks import commands
from app.services.tasks.queries import load_task_out

router = APIRouter()


@router.post("", response_model=TaskOut, status_code=201)
async def create_task(
    body: TaskCreate,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TaskOut:
    task = await commands.create_task(session, body, current_admin)
    return await load_task_out(session, task)


@router.patch("/{task_id}", response_model=TaskOut)
async def update_task(
    task_id: int,
    body: TaskUpdate,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TaskOut:
    task = await commands.update_task(session, task_id, body, current_admin)
    return await load_task_out(session, task)


@router.delete("/{task_id}", status_code=204)
async def delete_task(
    task_id: int,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    await commands.delete_task(session, task_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
