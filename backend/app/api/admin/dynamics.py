"""Административные маршруты для раздела dynamics."""
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.db.session import get_session
from app.models.user import User
from app.schemas.journal import AdminCreditRequest, AdminDynamicsOut, RecentDay
from app.services.dynamics import credit_day, get_admin_user_days, get_all_dynamics, uncredit_day

router = APIRouter(prefix="/api/admin")


@router.get("/dynamics", response_model=AdminDynamicsOut)
async def admin_dynamics(
    session: Annotated[AsyncSession, Depends(get_session)],
    intake_id: Annotated[list[int] | None, Query()] = None,
    plan_id: Annotated[list[int] | None, Query()] = None,
) -> AdminDynamicsOut:
    """Сводка + динамика ДЗ участников. `intake_id`/`plan_id` (можно несколько
    каждый) режут по набору(ам)/тарифу(ам).

    Без параметра — все наборы/тарифы сразу. Сводные счётчики считаются по той же
    выборке, что и список: фильтр меняет и её.
    """
    return await get_all_dynamics(session, intake_id, plan_id)


@router.get("/dynamics/{user_id}/days", response_model=list[RecentDay])
async def admin_dynamics_user_days(
    user_id: int,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[RecentDay]:
    """Полный период экспедиции одного участника — раскрытие карточки по клику
    (список `/dynamics` отдаёт только ±окно вокруг сегодня)."""
    return await get_admin_user_days(session, user_id)


@router.post("/dynamics/credit", response_model=AdminDynamicsOut)
async def admin_credit_day(
    body: AdminCreditRequest,
    admin: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AdminDynamicsOut:
    """Вручную зачесть (или снять зачёт) день пользователю. Возвращает свежую динамику."""
    if body.credited:
        await credit_day(session, body.user_id, body.date, granted_by=admin.id)
    else:
        await uncredit_day(session, body.user_id, body.date)
    return await get_all_dynamics(session)
