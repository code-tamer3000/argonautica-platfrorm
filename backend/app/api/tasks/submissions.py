from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.core.config import settings
from app.db.session import get_session
from app.models.user import User
from app.schemas.task import ReviewRequest, SubmissionCreate, SubmissionOut, TaskTrackOut
from app.services.ratelimit import enforce_rate_limit
from app.services.tasks import submissions as submission_service
from app.services.tasks.queries import get_task_tracks, load_task_track

router = APIRouter()
review_router = APIRouter()


@review_router.post("/assignments/{assignment_id}/review", response_model=TaskTrackOut)
async def review_assignment(
    assignment_id: int,
    body: ReviewRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TaskTrackOut:
    assignment = await submission_service.review_assignment(
        session, assignment_id, body, current_user
    )
    return await load_task_track(session, assignment)


@router.get("/{task_id}/submissions", response_model=list[TaskTrackOut])
async def list_task_submissions(
    task_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[TaskTrackOut]:
    return await get_task_tracks(session, task_id, current_user)


@router.post("/{task_id}/submissions", response_model=SubmissionOut, status_code=201)
async def create_submission(
    task_id: int,
    body: SubmissionCreate,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SubmissionOut:
    await enforce_rate_limit(
        f"rl:send:{current_user.id}", settings.rate_limit_send_per_minute
    )
    return await submission_service.create_submission(session, task_id, body, current_user)
