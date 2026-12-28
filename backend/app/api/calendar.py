"""Календарь (SPEC §4.10): общие события проекта, изолированные по потоку/тарифу.

Создаёт/правит/удаляет только admin. Чтение — любой активный участник: двойной
фильтр поток+тариф (ARG-96/ARG-111), тот же принцип, что у каналов/common-задач/
материалов КБ (services/visibility.py). Авторизация на КАЖДОМ запросе (CLAUDE.md п.1).
"""
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user, require_admin, require_participant
from app.db.session import get_session
from app.models.user import User
from app.schemas.calendar import CalendarEventCreate, CalendarEventOut, CalendarEventUpdate
from app.services import calendar

# Календарь — часть активной работы участника; наблюдателю закрыт.
router = APIRouter(
    prefix="/api/calendar",
    tags=["calendar"],
    dependencies=[Depends(require_participant)],
)


@router.post("/events", response_model=CalendarEventOut, status_code=201)
async def create_event(
    body: CalendarEventCreate,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> CalendarEventOut:
    """Создать событие."""
    return await calendar.create_event(session, body, created_by=current_admin.id)


@router.patch("/events/{event_id}", response_model=CalendarEventOut)
async def update_event(
    event_id: int,
    body: CalendarEventUpdate,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> CalendarEventOut:
    """Частичное обновление whitelisted-полей; согласованность дат проверяем по итогу."""
    return await calendar.update_event(session, event_id, body)


@router.delete("/events/{event_id}", status_code=204)
async def delete_event(
    event_id: int,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Удалить событие (и его связи с тарифами — FK)."""
    await calendar.delete_event(session, event_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/events", response_model=list[CalendarEventOut])
async def list_events(
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: Annotated[datetime | None, Query()] = None,
    intake_id: Annotated[int | None, Query()] = None,
) -> list[CalendarEventOut]:
    """События, видимые юзеру: двойной фильтр поток+тариф (ARG-96/ARG-111); admin — все.

    `intake_id` — «текущая экспедиция» админа (ARG-168), для остальных игнорируется:
    события потока и без потока; дедлайн не-общей задачи — только если у неё есть
    исполнитель из этого потока (или исполнителей нет вовсе).
    """
    return await calendar.get_visible_events(
        session, current_user, starts_from=from_, starts_to=to, intake_id=intake_id
    )


@router.get("/events/{event_id}", response_model=CalendarEventOut)
async def get_event(
    event_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> CalendarEventOut:
    """Одно событие. Двойной фильтр поток+тариф + видимость связанной задачи."""
    return await calendar.get_event_detail(session, current_user, event_id)
