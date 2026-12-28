"""Стартовый экран — один агрегат вместо семи запросов на первом же рендере
после логина (ровно там, где клиентский RUM меряет LCP, см. docs/FRONTEND.md
«Клиентский RUM»). Каждое поле собрано вызовом уже существующей функции своего
раздела — новой бизнес-логики здесь нет, только сборка.
"""
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user, require_participant
from app.db.session import get_session
from app.models.message import Message
from app.models.room import Room, RoomPlan
from app.models.user import User
from app.schemas.expedition import DashboardOut, ExpeditionOut, NewsPreviewOut, StageSpanOut
from app.schemas.task import ProgressOut, TaskWithStatusOut
from app.services.calendar import get_visible_events
from app.services.dynamics import get_my_day_statuses
from app.services.dynamics_queries import frozen_today
from app.services.expedition import circle_day_number, get_stage_spans, lock_states_for
from app.services.graduation import is_graduated
from app.services.journal import get_active_structure, intake_window_closed
from app.services.notifications import get_notification_feed
from app.services.redaction import redact_zoom_links
from app.services.tasks import artifact_gate_for
from app.services.tasks.queries import get_task_list
from app.services.text_marks import strip_inline_marks
from app.services.visibility import is_cheap_tariff, plan_visibility_clause

router = APIRouter(
    prefix="/api/dashboard",
    tags=["dashboard"],
    dependencies=[Depends(require_participant)],
)

# Сколько строк показывать в каждой карточке — экран, не полный список раздела.
# Задачи без лимита — см. активные ниже.
UPCOMING_EVENTS_LIMIT = 3
NOTIFICATIONS_LIMIT = 5
# Незавершённые статусы (не 'accepted'); common без назначения — my_status is None.
ACTIVE_TASK_STATUSES: tuple[str | None, ...] = (
    None, "assigned", "returned", "in_progress", "missed",
)


async def _build_expedition(session: AsyncSession, current_user: User) -> ExpeditionOut | None:
    spans = await get_stage_spans(session, current_user.intake_id)
    if not spans:
        return None

    circle_start = spans[0].air_date
    circle_end_day = spans[-1].day_to
    circle_end_date = circle_start + timedelta(days=circle_end_day - 1)

    # «Сегодня» замирает на дне выпуска/закрытия окна — та же граница, что уже
    # применена внутри get_my_day_statuses, иначе маркер «сегодня» на круге и
    # статусы дней разошлись бы у выпускника (см. frozen_today).
    window_closed_on = await intake_window_closed(session, current_user.intake_id)
    today = frozen_today(current_user, window_closed_on)
    days = await get_my_day_statuses(session, current_user, circle_start, circle_end_date)
    locks, states = await lock_states_for(session, current_user, spans)

    return ExpeditionOut(
        total_days=circle_end_day,
        today=circle_day_number(spans, today),
        stages=[
            StageSpanOut(
                kind=s.kind,
                air_date=s.air_date,
                air_time=s.air_time,
                task_id=s.task_id,
                day_from=s.day_from,
                day_to=s.day_to,
            )
            for s in spans
        ],
        days=days,
        locks=locks,
        lock_states=states,
    )


async def _news_preview(
    session: AsyncSession, current_user: User, selected_intake_id: int | None,
) -> NewsPreviewOut | None:
    stmt = select(Room.id).where(Room.is_news.is_(True))
    if current_user.role == "admin":
        if selected_intake_id is not None:
            stmt = stmt.where(Room.intake_id == selected_intake_id)
        else:
            # «Все экспедиции»: сначала собственный поток админа, затем общий список.
            stmt = stmt.order_by(
                Room.intake_id.is_not_distinct_from(current_user.intake_id).desc(), Room.id
            )
    else:
        if current_user.intake_id is None:
            return None
        stmt = stmt.where(
            Room.intake_id == current_user.intake_id,
            plan_visibility_clause(
                RoomPlan.plan_id, RoomPlan.room_id, Room.id, current_user.plan_id
            ),
        )
    news_room_id = await session.scalar(stmt.limit(1))
    if news_room_id is None:
        return None

    row = (
        await session.execute(
            select(Message.content, Message.created_at, User.display_name)
            .join(User, User.id == Message.sender_id)
            .where(
                Message.room_id == news_room_id,
                Message.deleted_at.is_(None),
                Message.thread_root_id.is_(None),
            )
            .order_by(Message.id.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    content, created_at, author_name = row
    preview = strip_inline_marks((content or "").strip())
    # ARG-116: превью новости всегда из новостного канала — is_news не перепроверяем.
    if await is_cheap_tariff(session, current_user):
        preview = redact_zoom_links(preview)
    if len(preview) > 200:
        preview = preview[:200].rstrip() + "…"
    return NewsPreviewOut(
        room_id=news_room_id, author_name=author_name, preview=preview, created_at=created_at
    )


@router.get("", response_model=DashboardOut)
async def get_dashboard(
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    intake_id: Annotated[int | None, Query(ge=1)] = None,
) -> DashboardOut:
    expedition = await _build_expedition(session, current_user)

    journal = None
    journal_today_done = False
    journal_locked = False
    active_tasks: list[TaskWithStatusOut] = []
    tasks_progress: ProgressOut | None = None
    tasks_in_review = 0
    if current_user.role != "admin":
        journal = await get_active_structure(session)
        window_closed_on = await intake_window_closed(session, current_user.intake_id)
        if expedition is not None:
            today = frozen_today(current_user, window_closed_on)
            today_status = next(
                (d.status for d in expedition.days if d.date == today), None
            )
            journal_today_done = today_status == "today_closed"
        journal_locked = is_graduated(current_user) or window_closed_on is not None
        task_list = await get_task_list(session, current_user)
        # Без обрезки по количеству: у выпускника список «надо доздать»
        # (ARG-157) может быть длиннее старого лимита в 5 — прятать часть
        # долга участнику неправильно, он должен видеть его целиком.
        active_tasks = [
            t for t in task_list.items if t.my_status in ACTIVE_TASK_STATUSES
        ]
        tasks_progress = task_list.progress
        tasks_in_review = sum(1 for t in task_list.items if t.my_status == "submitted")

    events = await get_visible_events(
        session, current_user, starts_from=datetime.now(UTC), starts_to=None, intake_id=None
    )
    notifications = await get_notification_feed(
        session, current_user, limit=NOTIFICATIONS_LIMIT, intake_id=intake_id
    )
    news = await _news_preview(session, current_user, intake_id)
    artifact_gate = await artifact_gate_for(session, current_user)

    return DashboardOut(
        expedition=expedition,
        journal=journal,
        journal_today_done=journal_today_done,
        journal_locked=journal_locked,
        upcoming_events=events[:UPCOMING_EVENTS_LIMIT],
        active_tasks=active_tasks,
        tasks_progress=tasks_progress,
        tasks_in_review=tasks_in_review,
        notifications=notifications.items,
        unread_notifications=notifications.unread_count,
        news_preview=news,
        artifact_gate=artifact_gate,
    )
