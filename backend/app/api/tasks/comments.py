from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.core.config import settings
from app.db.session import get_session
from app.models.task import Task, TaskAssignment, TaskComment, TaskSubmission
from app.models.user import User
from app.schemas.task import TaskCommentCreate, TaskCommentOut
from app.services.notifications import notify_task_comment
from app.services.ratelimit import enforce_rate_limit
from app.services.tasks import (
    assert_can_write_or_backfill,
    assert_task_visible,
    fan_out_task_event,
    load_task,
)
from app.ws import schemas as ws_schemas

router = APIRouter()


@router.get(
    "/submissions/{submission_id}/comments", response_model=list[TaskCommentOut]
)
async def list_submission_comments(
    submission_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[TaskComment]:
    """Комментарии под сдачей (без удалённых), по возрастанию. Видимость = видимость задачи."""
    await _load_visible_submission(session, submission_id, current_user)
    rows = await session.execute(
        select(TaskComment)
        .where(
            TaskComment.submission_id == submission_id,
            TaskComment.deleted_at.is_(None),
        )
        .order_by(TaskComment.created_at, TaskComment.id)
    )
    return list(rows.scalars().all())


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
    """Комментарий под сдачей. Право = видимость задачи (individual — адресат/админ).

    Выпускник свои УЖЕ СДАННЫЕ задачи комментировать не может (как и раньше); на
    задании, которое ещё доздаёт (ARG-157, `assert_can_write_or_backfill`),
    комментарий разрешён — тот же track, по которому идёт дозадача.
    """
    await enforce_rate_limit(
        f"rl:send:{current_user.id}", settings.rate_limit_send_per_minute
    )
    _, assignment, task = await _load_visible_submission(session, submission_id, current_user)
    assert_can_write_or_backfill(current_user, assignment)

    comment = TaskComment(
        submission_id=submission_id,
        author_id=current_user.id,
        body=body.body,
    )
    session.add(comment)
    await session.flush()
    await session.refresh(comment)

    if current_user.role == "admin" and current_user.id != assignment.user_id:
        await notify_task_comment(session, assignment.user_id, task.id, task.title)

    await fan_out_task_event(
        session,
        task,
        ws_schemas.task_comment_new_event(task.id, submission_id, comment.id),
    )
    return comment


@router.delete("/comments/{comment_id}", status_code=204)
async def delete_comment(
    comment_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Мягко удалить комментарий: автор или admin (п.6). 404, если нет/уже удалён."""
    comment = await session.get(TaskComment, comment_id)
    if comment is None or comment.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Comment not found")
    if comment.author_id != current_user.id and current_user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not allowed")

    comment.deleted_at = datetime.now(UTC)
    await session.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _load_visible_submission(
    session: AsyncSession, submission_id: int, user: User
) -> tuple[TaskSubmission, TaskAssignment, Task]:
    """Загрузить сдачу, её назначение и задачу, проверив видимость задачи для юзера
    (анти-IDOR)."""
    submission = await session.get(TaskSubmission, submission_id)
    if submission is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Submission not found")
    assignment = await session.get(TaskAssignment, submission.assignment_id)
    if assignment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Submission not found")
    task = await load_task(session, assignment.task_id)
    await assert_task_visible(session, task, user)
    return submission, assignment, task
