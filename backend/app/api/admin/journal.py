"""Административные маршруты для раздела journal."""
from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.db.session import get_session
from app.models.user import User
from app.schemas.journal import JournalProgramIn, JournalProgramOut, JournalProgramUpdate
from app.services.journal import create_program, delete_program, list_programs, update_program

router = APIRouter(prefix="/api/admin")


@router.get("/journal/programs", response_model=list[JournalProgramOut])
async def admin_list_programs(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[JournalProgramOut]:
    """Все задания дневника с разделами (по возрастанию даты старта)."""
    return await list_programs(session)


@router.post("/journal/programs", response_model=JournalProgramOut, status_code=201)
async def admin_create_program(
    body: JournalProgramIn,
    admin: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> JournalProgramOut:
    """Создать новое задание (версию структуры), действующее с `starts_on`."""
    return await create_program(session, body, created_by=admin.id)


@router.patch("/journal/programs/{program_id}", response_model=JournalProgramOut)
async def admin_update_program(
    program_id: int,
    body: JournalProgramUpdate,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> JournalProgramOut:
    """Изменить задание. Замена набора разделов у прошлого/активного задания
    пересчитает те дни — фронтенд предупреждает об этом."""
    return await update_program(session, program_id, body)


@router.delete("/journal/programs/{program_id}", status_code=204)
async def admin_delete_program(
    program_id: int,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Удалить задание (кроме самого раннего)."""
    await delete_program(session, program_id)
