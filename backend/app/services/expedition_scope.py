"""SQL predicates shared by admin lists, detail routes and chat subscriptions."""
from sqlalchemy import ColumnElement, and_, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.room import Room
from app.models.task import Task, TaskAssignment
from app.models.user import User


def selected_intake(session: AsyncSession) -> int | None:
    intake: int | None = session.info.get("expedition_intake_id")
    return intake


def room_in_expedition(intake: int, viewer: int) -> ColumnElement[bool]:
    diary_owner = exists().where(
        User.id == Room.created_by, or_(User.intake_id.is_(None), User.intake_id == intake),
    )
    return or_(
        Room.torch_scope,
        and_(Room.is_personal, or_(Room.created_by == viewer, diary_owner)),
        and_(~Room.is_personal, or_(Room.intake_id.is_(None), Room.intake_id == intake)),
    )


def task_in_expedition(intake: int) -> ColumnElement[bool]:
    cohort_assignee = exists(
        select(1).select_from(TaskAssignment).join(User, User.id == TaskAssignment.user_id)
        .where(TaskAssignment.task_id == Task.id, User.intake_id == intake)
    )
    any_assignee = exists().where(TaskAssignment.task_id == Task.id)
    return or_(
        and_(Task.type.in_(("common", "structure")),
             or_(Task.intake_id.is_(None), Task.intake_id == intake)),
        and_(Task.type.not_in(("common", "structure")), or_(cohort_assignee, ~any_assignee)),
    )
