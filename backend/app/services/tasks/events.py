"""Получатели и рассылка событий задач."""
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.task import Task, TaskAssignment, TaskPairMember, TaskPlan, TaskStreamNodeMember
from app.models.user import User
from app.ws.pubsub import publish_user_event


async def _admin_ids(session: AsyncSession) -> list[int]:
    rows = await session.execute(select(User.id).where(User.role == "admin"))
    return list(rows.scalars().all())


async def task_recipients(session: AsyncSession, task: Task) -> list[int]:
    """Кому доставлять WS-события задачи.

    common → все юзеры платформы; individual → адресаты + автор (для перекрёстной
    задачи это выдавший участник, у него нет назначения) + админы; pair → оба
    участника всех пар задания + админы; stream → все участники сетки + админы.
    """
    if task.type == "structure":
        plans = select(TaskPlan.plan_id).where(TaskPlan.task_id == task.id)
        members = await session.scalars(
            select(User.id).where(
                User.intake_id == task.intake_id,
                User.role == "participant",
                User.is_observer.is_(False),
                or_(~plans.exists(), User.plan_id.in_(plans)),
            )
        )
        return list(set(members.all()) | set(await _admin_ids(session)))

    if task.type == "common":
        rows = await session.execute(select(User.id))
        return list(rows.scalars().all())

    if task.type == "stream":
        member_rows = await session.execute(
            select(TaskStreamNodeMember.user_id).where(
                TaskStreamNodeMember.task_id == task.id
            )
        )
        ids = set(member_rows.scalars().all())
        ids.update(await _admin_ids(session))
        return list(ids)

    if task.type == "pair":
        member_rows = await session.execute(
            select(TaskPairMember.user_id).where(TaskPairMember.task_id == task.id)
        )
        ids = set(member_rows.scalars().all())
        ids.update(await _admin_ids(session))
        return list(ids)

    assignee_rows = await session.execute(
        select(TaskAssignment.user_id).where(TaskAssignment.task_id == task.id)
    )
    ids = set(assignee_rows.scalars().all())
    ids.add(task.created_by)  # автор перекрёстной задачи (у него нет назначения)
    ids.update(await _admin_ids(session))
    return list(ids)


async def fan_out_task_event(
    session: AsyncSession, task: Task, event: dict[str, object]
) -> None:
    """Разослать событие всем получателям задачи по персональным каналам.

    publish_user_event сам глотает ошибки Redis — реалтайм не должен ронять REST.
    """
    for user_id in await task_recipients(session, task):
        await publish_user_event(user_id, event)
