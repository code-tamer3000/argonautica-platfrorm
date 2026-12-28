from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user, require_admin
from app.db.session import get_session
from app.models.user import User
from app.schemas.task import CrossTaskCreate, CrossTaskUpdate, MeetingUpdate, TaskOut
from app.services.tasks import commands
from app.services.tasks import pairs as pair_service
from app.services.tasks.queries import load_cross_task_out

router = APIRouter()


@router.patch("/{task_id}/pairs/{pair_id}", status_code=204)
async def replace_pair_member(
    task_id: int,
    pair_id: int,
    body: dict[str, int],
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    await pair_service.replace_pair_member(session, task_id, pair_id, body)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/{task_id}/pairs/{pair_id}", status_code=204)
async def delete_pair(
    task_id: int,
    pair_id: int,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    await pair_service.delete_pair(session, task_id, pair_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch("/{task_id}/pairs/{pair_id}/meeting", status_code=204)
async def update_meeting(
    task_id: int,
    pair_id: int,
    body: MeetingUpdate,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    await pair_service.update_meeting(session, task_id, pair_id, body, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{task_id}/pairs/{pair_id}/cross-task", response_model=TaskOut, status_code=201
)
async def create_cross_task(
    task_id: int,
    pair_id: int,
    body: CrossTaskCreate,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TaskOut:
    task = await commands.create_cross_task(session, task_id, pair_id, body, current_user)
    return await load_cross_task_out(session, task)


@router.patch(
    "/{task_id}/pairs/{pair_id}/cross-task/{cross_task_id}", response_model=TaskOut
)
async def update_cross_task(
    task_id: int,
    pair_id: int,
    cross_task_id: int,
    body: CrossTaskUpdate,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TaskOut:
    task = await commands.update_cross_task(
        session, task_id, pair_id, cross_task_id, body, current_user
    )
    return await load_cross_task_out(session, task)
