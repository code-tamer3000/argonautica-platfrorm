from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.core.config import settings
from app.db.session import get_session
from app.models.task import TaskComment
from app.models.user import User
from app.schemas.task import TaskCommentCreate, TaskCommentOut
from app.services.ratelimit import enforce_rate_limit
from app.services.tasks import comments as comment_service

router = APIRouter()


@router.get(
    "/submissions/{submission_id}/comments", response_model=list[TaskCommentOut]
)
async def list_submission_comments(
    submission_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[TaskComment]:
    return await comment_service.list_submission_comments(
        session, submission_id, current_user
    )


@router.post(
    "/submissions/{submission_id}/comments",
    response_model=TaskCommentOut,
    status_code=201,
)
async def create_submission_comment(
    submission_id: int,
    body: TaskCommentCreate,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TaskComment:
    await enforce_rate_limit(
        f"rl:send:{current_user.id}", settings.rate_limit_send_per_minute
    )
    return await comment_service.create_submission_comment(
        session, submission_id, body, current_user
    )


@router.delete("/comments/{comment_id}", status_code=204)
async def delete_comment(
    comment_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    await comment_service.delete_comment(session, comment_id, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
