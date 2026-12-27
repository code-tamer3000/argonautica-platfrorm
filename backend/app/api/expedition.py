"""Круг Экспедиции — замки-гексаграммы участника.

Четыре слота (по стихии), закреплённые за пользователем навсегда: ввод —
идемпотентный upsert, не бросок (правится, если человек ошибся). Доступен и
выпускнику, и участнику с закрытым окном набора («смысл добирают и после
финиша») — поэтому за `require_participant`, а не `require_ongoing_participant`
(тот дополнительно блокирует выпускника, здесь это не нужно).
"""
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user, require_participant
from app.db.session import get_session
from app.models.expedition import ELEMENTS, ExpeditionLock
from app.models.user import User
from app.schemas.expedition import Element, LockIn, LockOut
from app.services.expedition import (
    get_stage_spans,
    hexagram_for,
    list_locks_for,
    stage_by_kind,
    unlock_moment,
)

router = APIRouter(
    prefix="/api/expedition",
    tags=["expedition"],
    dependencies=[Depends(require_participant)],
)


@router.get("/locks", response_model=list[LockOut])
async def list_locks(
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[ExpeditionLock]:
    return await list_locks_for(session, current_user.id)


@router.put("/locks/{element}", response_model=LockOut)
async def set_lock(
    element: Element,
    body: LockIn,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> LockOut:
    if element not in ELEMENTS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown element")

    spans = await get_stage_spans(session, current_user.intake_id)
    stage = stage_by_kind(spans, element)
    if stage is None or datetime.now(UTC) < unlock_moment(stage):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Замок этой стихии ещё не открыт — эфир не прошёл"
        )

    hexagram = hexagram_for(body.key_number)
    stmt = (
        pg_insert(ExpeditionLock)
        .values(
            user_id=current_user.id,
            element=element,
            key_number=body.key_number,
            hexagram=hexagram,
        )
        .on_conflict_do_update(
            index_elements=["user_id", "element"],
            set_={"key_number": body.key_number, "hexagram": hexagram},
        )
        .returning(ExpeditionLock)
    )
    lock = (await session.execute(stmt)).scalar_one()
    await session.flush()
    return LockOut.model_validate(lock)
