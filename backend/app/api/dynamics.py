"""Динамика ежедневных заданий участника."""
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user, require_ongoing_participant
from app.db.session import get_session
from app.models.user import User
from app.schemas.journal import JournalStructureOut, MyDynamicsOut, PardonRequest, RecentDay
from app.services import dynamics, journal

# Динамика (личный дневник/журнал ДЗ) — активность участника; наблюдателю закрыта,
# а выпускнику (graduated_at) исчезает целиком: экспедиция пройдена, считать больше
# нечего.
router = APIRouter(
    prefix="/api/dynamics",
    tags=["dynamics"],
    dependencies=[Depends(require_ongoing_participant)],
)


@router.get("/my-stats", response_model=MyDynamicsOut)
async def get_my_stats(
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> MyDynamicsOut:
    return await dynamics.get_my_stats(current_user, session)


@router.get("/my-days", response_model=list[RecentDay])
async def get_my_days(
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[RecentDay]:
    """Календарь на весь период экспедиции — для блока Динамики в профиле,
    в отличие от `my-stats`, который не отдаёт сетку дней вовсе (только числа).

    Зачтённый админом день (`credited`) участнику не отличим от закрытого им самим
    (`closed`) — эта разница важна только админу (см. `get_all_dynamics`).
    """
    return await dynamics.get_my_days(current_user, session)


@router.post("/pardon", response_model=MyDynamicsOut)
async def use_pardon(
    body: PardonRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> MyDynamicsOut:
    return await dynamics.use_pardon(body, current_user, session)


@router.get("/structure", response_model=JournalStructureOut)
async def get_structure(
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> JournalStructureOut:
    """Активное на сегодня задание — разделы для виджета/композера участника."""
    return await journal.get_active_structure(session)
