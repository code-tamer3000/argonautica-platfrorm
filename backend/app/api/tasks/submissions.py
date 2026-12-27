from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.core.config import settings
from app.db.session import get_session
from app.models.media import MediaAsset
from app.models.task import TaskAssignment, TaskComment, TaskSubmission, TaskSubmissionMedia
from app.models.user import User
from app.schemas.task import ReviewRequest, SubmissionCreate, SubmissionOut, TaskTrackOut
from app.services.graduation import assert_not_graduated
from app.services.media import resolve_submission_attachments
from app.services.notifications import notify_task_returned
from app.services.ratelimit import enforce_rate_limit
from app.services.tasks import (
    assert_can_write_or_backfill,
    assert_task_visible,
    effective_deadline,
    fan_out_task_event,
    get_or_create_assignment,
    late_submissions_count,
    load_pair,
    load_task,
    recompute_pair_completion,
)
from app.services.tasks.queries import get_task_tracks, load_task_track
from app.ws import schemas as ws_schemas

router = APIRouter()
review_router = APIRouter()


@review_router.post("/assignments/{assignment_id}/review", response_model=TaskTrackOut)
async def review_assignment(
    assignment_id: int,
    body: ReviewRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TaskTrackOut:
    """Ревью сдачи. accept → 'accepted'; return → 'returned' + необязательный
    комментарий на последнюю сдачу. Оба ставят reviewed_at. Фан-аут статуса адресату.

    Оба действия требуют хотя бы одну сдачу (400, если её нет) — принять/вернуть
    нечего, если участник ничего не отправлял.

    Право ревью: админ — всегда; плюс автор перекрёстной задачи (участник, выдавший
    задачу партнёру внутри пары) — по своей задаче. Приёмка/возврат перекрёстной
    задачи пересчитывает завершённость её пары.
    """
    assert_not_graduated(current_user)  # выпускник больше не проверяет чужие сдачи
    assignment = await session.get(TaskAssignment, assignment_id)
    if assignment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Assignment not found")
    task = await load_task(session, assignment.task_id)

    # Авторизация: админ ИЛИ автор перекрёстной задачи (task.created_by внутри пары).
    is_cross_author = task.pair_id is not None and task.created_by == current_user.id
    if current_user.role != "admin" and not is_cross_author:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not allowed to review")

    if task.type == "structure":
        await session.refresh(task, with_for_update=True)
        if body.action != "accept" or not task.deadline_at or datetime.now(UTC) < task.deadline_at:
            raise HTTPException(409, "Структуру можно только принять после дедлайна")

    # И accept, и return требуют хотя бы одну сдачу — принять/вернуть нечего,
    # если участник ничего не сдавал (иначе assignment зависает в 'accepted'
    # без единой submission, как случилось на проде с задачей #73).
    latest = await session.scalar(
        select(TaskSubmission)
        .where(TaskSubmission.assignment_id == assignment_id)
        .order_by(TaskSubmission.id.desc())
        .limit(1)
    )
    if latest is None:
        verb = "accept" if body.action == "accept" else "return"
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"Nothing to {verb}: no submission yet"
        )

    if body.action == "accept":
        assignment.status = "accepted"
    else:
        # return: комментарий на последнюю сдачу этого назначения — необязателен.
        comment = (body.comment or "").strip()
        if comment:
            session.add(
                TaskComment(
                    submission_id=latest.id,
                    author_id=current_user.id,
                    body=comment,
                )
            )
        assignment.status = "returned"
    assignment.reviewed_at = datetime.now(UTC)
    await session.flush()

    if assignment.status == "returned":
        await notify_task_returned(session, assignment.user_id, task.id, task.title)

    # Перекрёстная задача → пересчитать завершённость её пары (закрыть/откатить
    # родительское pair-задание обоих участников).
    if task.pair_id is not None:
        pair = await load_pair(session, task.pair_id)
        await recompute_pair_completion(session, pair)
        await fan_out_task_event(session, task, ws_schemas.task_updated_event(pair.task_id))

    # Статус — адресату назначения (персональный канал).
    from app.ws.pubsub import publish_user_event

    await publish_user_event(
        assignment.user_id,
        ws_schemas.task_submission_status_event(
            task.id, assignment.id, assignment.status
        ),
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
    """Сдать задачу: текст и/или свои вложения. Ставит назначение в 'submitted',
    late=True если дедлайн прошёл и это первая сдача трека. Фан-аут submission.new.

    Выпускник (`graduated_at`) обычно больше не сдаёт — исключение: задание,
    которое на момент выпуска осталось 'assigned'/'returned', можно доздать
    один раз (ARG-157, `assert_can_write_or_backfill`).
    """
    await enforce_rate_limit(
        f"rl:send:{current_user.id}", settings.rate_limit_send_per_minute
    )
    task = await load_task(session, task_id)
    await assert_task_visible(session, task, current_user)
    if task.type == "structure":
        raise HTTPException(400, "Заполните форму записи")
    assignment = await get_or_create_assignment(session, task, current_user)
    assert_can_write_or_backfill(current_user, assignment)

    if body.attachment_ids:
        # Прикрепить можно только свои ассеты (нельзя подставить чужой id — IDOR).
        found = await session.execute(
            select(MediaAsset.id).where(
                MediaAsset.id.in_(body.attachment_ids),
                MediaAsset.created_by == current_user.id,
            )
        )
        if set(found.scalars().all()) != set(body.attachment_ids):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Attachment not found")

    # Первая ли это сдача трека — определяем ДО вставки новой.
    is_first = (
        await session.scalar(
            select(func.count())
            .select_from(TaskSubmission)
            .where(TaskSubmission.assignment_id == assignment.id)
        )
    ) == 0

    submission = TaskSubmission(assignment_id=assignment.id, body=body.body)
    session.add(submission)
    await session.flush()

    for aid in dict.fromkeys(body.attachment_ids):
        session.add(
            TaskSubmissionMedia(submission_id=submission.id, media_asset_id=aid)
        )

    assignment.status = "submitted"
    deadline = effective_deadline(task, assignment)
    if is_first and deadline is not None and datetime.now(UTC) > deadline:
        assignment.late = True
    if task.sets_display_name and body.body and body.body.strip():
        current_user.display_name = body.body.strip()
    await session.flush()
    await session.refresh(submission)

    await fan_out_task_event(
        session,
        task,
        ws_schemas.task_submission_new_event(
            task.id, assignment.id, submission.id, current_user.id
        ),
    )
    attachments = (
        await resolve_submission_attachments(session, [submission.id])
    ).get(submission.id, [])
    late_count = (
        await late_submissions_count(session, current_user) if assignment.late else 0
    )
    return SubmissionOut(
        id=submission.id,
        assignment_id=assignment.id,
        user_id=current_user.id,
        body=submission.body,
        created_at=submission.created_at,
        attachments=attachments,
        late=assignment.late,
        late_submissions_count=late_count,
    )
