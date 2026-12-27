"""Преобразование загруженных данных в ответы API задач."""
from datetime import datetime
from typing import NamedTuple

from app.core.config import settings
from app.models.task import Task, TaskAssignment, TaskSubmission
from app.schemas.media import AttachmentOut, PlaylistOut
from app.schemas.task import (
    PairOut,
    StreamOut,
    SubmissionOut,
    TaskOut,
    TaskTrackOut,
    TaskWithStatusOut,
)
from app.services.tasks import deadline_soon, effective_deadline, task_status


def task_out(
    task: Task,
    attachments: list[AttachmentOut],
    *,
    playlist: PlaylistOut | None = None,
    plan_ids: list[int] | None = None,
) -> TaskOut:
    return TaskOut(
        id=task.id,
        type=task.type,
        questions=task.questions,
        title=task.title,
        body=task.body,
        kb_item_id=task.kb_item_id,
        pair_id=task.pair_id,
        deadline_at=task.deadline_at,
        publish_at=task.publish_at,
        is_draft=task.is_draft,
        created_by=task.created_by,
        created_at=task.created_at,
        attachments=attachments,
        playlist=playlist,
        intake_id=task.intake_id,
        plan_ids=plan_ids if plan_ids is not None else [],
        source_task_id=task.source_task_id,
        required_for_graduation=task.required_for_graduation,
    )


class AssignmentCounts(NamedTuple):
    total: int = 0
    submitted: int = 0
    accepted: int = 0
    unreviewed: int = 0


def task_with_status_out(
    task: Task,
    card: TaskOut,
    assignment: TaskAssignment | None,
    counts: AssignmentCounts,
    *,
    now: datetime,
    participant_count: int,
    pairs: list[PairOut] | None,
    stream: StreamOut | None = None,
) -> TaskWithStatusOut:
    return TaskWithStatusOut(
        **dict(card),
        pairs=pairs,
        stream=stream,
        my_status=task_status(
            task.type, task.deadline_at, assignment.status if assignment else None, now
        ),
        late=bool(assignment.late) if assignment else False,
        deadline_soon=deadline_soon(
            effective_deadline(task, assignment), now, settings.task_deadline_soon_days
        ),
        assignee_count=counts.total if task.type in ("individual", "pair") else None,
        submitted_count=counts.submitted,
        accepted_count=counts.accepted,
        unreviewed_count=(
            0 if task.type == "structure" and task.deadline_at and task.deadline_at > now
            else counts.unreviewed
        ),
        total_recipients=(
            counts.total if task.type in ("individual", "pair", "stream") else participant_count
        ),
    )


def task_track_out(
    assignment: TaskAssignment,
    submissions: list[TaskSubmission],
    attachments: dict[int, list[AttachmentOut]],
) -> TaskTrackOut:
    """Собрать трек из назначения, сдач и уже загруженных вложений."""
    return TaskTrackOut(
        assignment_id=assignment.id,
        user_id=assignment.user_id,
        status=assignment.status,
        late=assignment.late,
        reviewed_at=assignment.reviewed_at,
        submissions=[
            SubmissionOut(
                id=s.id,
                assignment_id=assignment.id,
                user_id=assignment.user_id,
                body=s.body,
                answers=s.answers,
                created_at=s.created_at,
                attachments=attachments.get(s.id, []),
            )
            for s in submissions
        ],
    )



def cross_task_out(cross: Task, attachments: list[AttachmentOut]) -> TaskOut:
    """Ответ записи перекрёстной задачи с исходным составом полей."""
    return TaskOut(
        id=cross.id,
        type=cross.type,
        title=cross.title,
        body=cross.body,
        kb_item_id=cross.kb_item_id,
        pair_id=cross.pair_id,
        deadline_at=cross.deadline_at,
        created_by=cross.created_by,
        created_at=cross.created_at,
        attachments=attachments,
    )
