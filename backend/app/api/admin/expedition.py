"""Административные маршруты для раздела expedition."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.models.expedition import ELEMENTS, ExpeditionLock
from app.models.intake import Intake
from app.models.plan import Plan
from app.models.user import User
from app.schemas.expedition import AdminExpeditionLockOut, Element

router = APIRouter(prefix="/api/admin")


@router.get("/expedition/locks/{element}", response_model=list[AdminExpeditionLockOut])
async def list_expedition_locks(
    element: Element,
    session: Annotated[AsyncSession, Depends(get_session)],
    intake_id: Annotated[int | None, Query()] = None,
) -> list[AdminExpeditionLockOut]:
    """Кто уже ввёл гейт данной стихии — просмотр для `LockDialog` на дашборде
    админа. `intake_id` фильтрует по набору, как и GET /api/admin/users; тариф
    отдаём тем же приёмом (денормализован рядом), чтобы список группировался на
    клиенте без второго запроса."""
    if element not in ELEMENTS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown element")
    stmt = (
        select(
            ExpeditionLock,
            User.display_name,
            User.intake_id,
            Intake.starts_on,
            Plan.name,
        )
        .join(User, User.id == ExpeditionLock.user_id)
        .outerjoin(Intake, Intake.id == User.intake_id)
        .outerjoin(Plan, Plan.id == User.plan_id)
        .where(ExpeditionLock.element == element)
        .order_by(User.display_name)
    )
    if intake_id is not None:
        stmt = stmt.where(User.intake_id == intake_id)
    rows = await session.execute(stmt)
    return [
        AdminExpeditionLockOut(
            user_id=lock.user_id,
            display_name=display_name,
            intake_id=user_intake_id,
            intake_starts_on=intake_starts_on,
            plan_name=plan_name,
            key_number=lock.key_number,
            hexagram=lock.hexagram,
            created_at=lock.created_at,
        )
        for lock, display_name, user_intake_id, intake_starts_on, plan_name in rows.all()
    ]
