"""Сервисы задач. Совместимые импорты для потребителей раздела."""
from app.services.tasks.access import (
    GRADUATE_BACKFILLABLE_STATUSES,
    GRADUATE_VISIBLE_STATUSES,
    _visible_common_where,
    assert_can_write_or_backfill,
    assert_task_visible,
    is_published,
    load_task,
    participant_count,
    published_where,
    required_task_ids_snapshot,
)
from app.services.tasks.assignments import (
    deadline_soon,
    effective_deadline,
    get_or_create_assignment,
    task_status,
)
from app.services.tasks.calendar import sync_task_calendar_event
from app.services.tasks.events import fan_out_task_event, task_recipients
from app.services.tasks.graduation import artifact_gate_for, required_graduation_task_ids
from app.services.tasks.library import clone_task, family_published_intake_ids
from app.services.tasks.pairs import (
    assert_pair_member,
    cross_task_of,
    load_pair,
    pair_both_submitted,
    pair_member_ids,
    partner_id,
    recompute_pair_completion,
)
from app.services.tasks.progress import (
    OVERDUE_TASKS_SINCE,
    attention_count,
    compute_progress,
    late_submissions_count,
    overdue_tasks_for,
)

__all__ = [
    "GRADUATE_BACKFILLABLE_STATUSES",
    "GRADUATE_VISIBLE_STATUSES",
    "OVERDUE_TASKS_SINCE",
    "_visible_common_where",
    "artifact_gate_for",
    "assert_can_write_or_backfill",
    "assert_pair_member",
    "assert_task_visible",
    "attention_count",
    "clone_task",
    "compute_progress",
    "cross_task_of",
    "deadline_soon",
    "effective_deadline",
    "family_published_intake_ids",
    "fan_out_task_event",
    "get_or_create_assignment",
    "is_published",
    "late_submissions_count",
    "load_pair",
    "load_task",
    "overdue_tasks_for",
    "pair_both_submitted",
    "pair_member_ids",
    "participant_count",
    "partner_id",
    "published_where",
    "recompute_pair_completion",
    "required_graduation_task_ids",
    "required_task_ids_snapshot",
    "sync_task_calendar_event",
    "task_recipients",
    "task_status",
]
