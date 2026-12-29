"""Admin expedition selector and persistent account preference."""
from datetime import datetime
from typing import Annotated
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_admin
from app.db.session import get_session
from app.models.intake import ExpeditionSession, Intake
from app.models.user import User
from app.schemas.intake import ExpeditionContext, ExpeditionSelection

router = APIRouter(prefix="/api/admin")
Session = Annotated[AsyncSession, Depends(get_session)]
Admin = Annotated[User, Depends(require_admin)]


@router.get("/expedition-context")
async def get_context(request: Request, session: Session, admin: Admin) -> ExpeditionContext:
    sid = request.state.expedition_sid
    if not sid:
        raise HTTPException(401, "Обновите сессию")
    row = await session.get(ExpeditionSession, sid)
    if row is None:
        preference = admin.last_expedition_id
        intake = await session.get(Intake, preference) if preference else None
        if preference != 0 and intake is None:
            today = datetime.now(ZoneInfo("Europe/Moscow")).date()
            intake = await session.scalar(
                select(Intake).where(Intake.starts_on <= today).order_by(Intake.starts_on.desc())
                .limit(1)
            )
        await session.execute(insert(ExpeditionSession).values(
            sid=sid, user_id=admin.id, intake_id=intake.id if intake else None,
            revision=str(uuid4()),
        ).on_conflict_do_nothing())
        row = await session.get(ExpeditionSession, sid)
    assert row is not None
    return ExpeditionContext(intake_id=row.intake_id, revision=row.revision)


@router.put("/expedition-context")
async def switch_context(
    body: ExpeditionSelection, request: Request, session: Session, admin: Admin,
) -> ExpeditionContext:
    row = await session.get(ExpeditionSession, request.state.expedition_sid)
    if row is None:
        raise HTTPException(409, "Сначала загрузите текущую экспедицию")
    if body.intake_id is not None and await session.get(Intake, body.intake_id) is None:
        raise HTTPException(404, "Экспедиция не найдена")
    row.intake_id = body.intake_id
    row.revision = str(uuid4())
    admin.last_expedition_id = body.intake_id or 0
    return ExpeditionContext(intake_id=row.intake_id, revision=row.revision)
