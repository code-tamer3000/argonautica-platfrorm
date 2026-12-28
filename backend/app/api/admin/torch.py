"""Административные маршруты для раздела torch."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.models.intake import Intake
from app.models.user import User
from app.schemas.torch import (
    TorchAdminCandidateOut,
    TorchAdminUpdateRequest,
    TorchGrantRequest,
    TorchOverviewOut,
    TorchRowOut,
    TorchStubUpdateRequest,
)
from app.services.torch import get_or_create_torch_settings, grant_torch_access, revoke_torch_access

router = APIRouter(prefix="/api/admin")


@router.get("/torch", response_model=TorchOverviewOut)
async def torch_overview(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TorchOverviewOut:
    """Выпускники потоков с доступным Гротом и текущий текст заглушки."""
    users = (
        await session.execute(
            select(User)
            .outerjoin(Intake, Intake.id == User.intake_id)
            .where(
                User.role != "admin",
                User.graduated_at.is_not(None),
                Intake.torch_hidden.is_not(True),
            )
            .order_by(User.display_name)
        )
    ).scalars().all()
    admins = (
        await session.execute(
            select(User).where(User.role == "admin").order_by(User.display_name)
        )
    ).scalars().all()
    settings = await get_or_create_torch_settings(session)
    return TorchOverviewOut(
        rows=[
            TorchRowOut(
                user_id=user.id,
                username=user.username,
                display_name=user.display_name,
                torch_unlocked=user.torch_unlocked,
                torch_applied_at=user.torch_applied_at,
            )
            for user in users
        ],
        stub_text=settings.stub_text,
        admin_user_id=settings.admin_user_id,
        admin_candidates=[
            TorchAdminCandidateOut(user_id=a.id, display_name=a.display_name) for a in admins
        ],
    )


@router.post("/torch/grant", status_code=status.HTTP_204_NO_CONTENT)
async def grant_torch(
    body: TorchGrantRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Открыть клуб перечисленным выпускникам: тумблер + членство в общей комнате."""
    users = (
        await session.execute(
            select(User).outerjoin(Intake, Intake.id == User.intake_id).where(
                User.id.in_(body.user_ids),
                User.role != "admin",
                User.graduated_at.is_not(None),
                Intake.torch_hidden.is_not(True),
            )
        )
    ).scalars().all()
    for user in users:
        await grant_torch_access(session, user)


@router.delete("/torch/grant/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_torch(
    user_id: int,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Закрыть клуб: снять тумблер и убрать из комнаты (историю не трогаем)."""
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    await revoke_torch_access(session, user)


@router.patch("/torch/stub", status_code=status.HTTP_204_NO_CONTENT)
async def update_torch_stub(
    body: TorchStubUpdateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Обновить общий текст заглушки (один на всех закрытых)."""
    settings = await get_or_create_torch_settings(session)
    settings.stub_text = body.stub_text
    await session.flush()


@router.patch("/torch/admin", status_code=status.HTTP_204_NO_CONTENT)
async def update_torch_admin(
    body: TorchAdminUpdateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Назначить администратора Факела (ARG-158) — с кем сводит кнопка «Подать
    заявку» на гейте. `admin_user_id: null` снимает назначение (кнопка на гейте
    пропадает)."""
    if body.admin_user_id is not None:
        admin = await session.get(User, body.admin_user_id)
        if admin is None or admin.role != "admin":
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Admin user not found")
    settings = await get_or_create_torch_settings(session)
    settings.admin_user_id = body.admin_user_id
    await session.flush()
