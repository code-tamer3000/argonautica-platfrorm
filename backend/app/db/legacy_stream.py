"""Read compatibility while the two ARG-196 releases overlap."""

from sqlalchemy import event, or_, text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.orm import ORMExecuteState, Session, with_loader_criteria

from app.models.calendar import CalendarEvent
from app.models.message import Message, MessageRef
from app.models.notification import Notification
from app.models.room import Room
from app.models.task import Task, TaskAssignment

_LEGACY_IDS = text("""
    SELECT 'task' AS kind, id FROM tasks WHERE type = 'stream'
    UNION ALL
    SELECT DISTINCT 'room', room_id FROM task_stream_nodes WHERE room_id IS NOT NULL
""")


class LegacyStreamSession(Session):
    """Apply the temporary visibility rules to application sessions only."""


@event.listens_for(LegacyStreamSession, "do_orm_execute")
def hide_legacy_stream(state: ORMExecuteState) -> None:
    if not state.is_select or not state.is_orm_statement:
        return

    session = state.session
    transaction = session.get_transaction()
    cached = session.info.get("legacy_stream_ids")
    if cached is None or cached[0] is not transaction or transaction is None:
        connection = session.connection()
        try:
            # A savepoint lets this release continue serving requests after the
            # cleanup migration commits, while blue-green switches the traffic.
            with connection.begin_nested():
                rows = connection.execute(_LEGACY_IDS).all()
        except ProgrammingError as error:
            if getattr(error.orig, "sqlstate", None) != "42P01":  # undefined_table
                raise
            rows = []
        task_ids = tuple(row.id for row in rows if row.kind == "task")
        room_ids = tuple(row.id for row in rows if row.kind == "room")
        session.info["legacy_stream_ids"] = (session.get_transaction(), task_ids, room_ids)
    else:
        _, task_ids, room_ids = cached

    options = []
    if task_ids:
        options += [
            with_loader_criteria(Task, Task.id.not_in(task_ids), include_aliases=True),
            with_loader_criteria(
                TaskAssignment, TaskAssignment.task_id.not_in(task_ids), include_aliases=True
            ),
            with_loader_criteria(
                CalendarEvent,
                or_(CalendarEvent.task_id.is_(None), CalendarEvent.task_id.not_in(task_ids)),
                include_aliases=True,
            ),
            with_loader_criteria(
                Notification,
                or_(Notification.task_id.is_(None), Notification.task_id.not_in(task_ids)),
                include_aliases=True,
            ),
            with_loader_criteria(
                MessageRef,
                or_(MessageRef.kind != "task", MessageRef.ref_id.not_in(task_ids)),
                include_aliases=True,
            ),
        ]
    if room_ids:
        options += [
            with_loader_criteria(Room, Room.id.not_in(room_ids), include_aliases=True),
            with_loader_criteria(Message, Message.room_id.not_in(room_ids), include_aliases=True),
            with_loader_criteria(
                Notification,
                or_(Notification.room_id.is_(None), Notification.room_id.not_in(room_ids)),
                include_aliases=True,
            ),
        ]
    if options:
        state.statement = state.statement.options(*options)
