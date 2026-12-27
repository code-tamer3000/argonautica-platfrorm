"""Синхронизация дедлайнов задач с календарём."""
from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.calendar import CalendarEvent, CalendarEventPlan
from app.models.task import Task


async def _linked_event(session: AsyncSession, task_id: int) -> CalendarEvent | None:
    event: CalendarEvent | None = await session.scalar(
        select(CalendarEvent).where(CalendarEvent.task_id == task_id)
    )
    return event


async def sync_task_calendar_event(session: AsyncSession, task: Task) -> None:
    """Привести дедлайн-событие календаря в соответствие задаче.

    Дедлайн задан и задача жива → upsert события (адресность наследуется от задачи —
    видимость гейтит эндпоинт календаря по task_id). Дедлайн снят или задача удалена
    → удалить связанное событие.
    """
    event = await _linked_event(session, task.id)
    should_exist = task.deadline_at is not None and task.deleted_at is None

    if not should_exist:
        if event is not None:
            await session.execute(
                sa_delete(CalendarEventPlan).where(
                    CalendarEventPlan.calendar_event_id == event.id
                )
            )
            await session.delete(event)
            await session.flush()
        return

    assert task.deadline_at is not None
    title = f"Дедлайн: {task.title}"
    if event is None:
        event = CalendarEvent(
            title=title,
            starts_at=task.deadline_at,
            all_day=False,
            task_id=task.id,
            created_by=task.created_by,
        )
        session.add(event)
    else:
        event.title = title
        event.starts_at = task.deadline_at
    await session.flush()
