"""Административные маршруты для раздела users."""
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user, require_admin
from app.db.session import get_session
from app.models.intake import Intake
from app.models.plan import Plan
from app.models.user import User
from app.schemas.user import (
    AdminCreateUserRequest,
    AdminCreateUserResponse,
    AdminUpdateUserRequest,
    AdminUserOut,
    UserOut,
)
from app.services import user_administration, user_deletion

router = APIRouter(prefix="/api/admin")


@router.get("/users", response_model=list[AdminUserOut])
async def list_users(
    session: Annotated[AsyncSession, Depends(get_session)],
    intake_id: Annotated[int | None, Query()] = None,
) -> list[AdminUserOut]:
    """Список пользователей с admin-полями. `intake_id` фильтрует по набору.

    Дату старта набора и имя тарифа отдаём рядом с юзером, чтобы админка
    группировала/подписывала список, не сопоставляя его со вторым запросом на
    клиенте (тот же приём, что и с intake_starts_on).
    """
    stmt = (
        select(User, Intake.starts_on, Plan.name)
        .outerjoin(Intake, Intake.id == User.intake_id)
        .outerjoin(Plan, Plan.id == User.plan_id)
        .order_by(User.display_name)
    )
    if intake_id is not None:
        stmt = stmt.where(User.intake_id == intake_id)
    rows = await session.execute(stmt)
    return [
        AdminUserOut.model_validate(user).model_copy(
            update={"intake_starts_on": starts_on, "plan_name": plan_name}
        )
        for user, starts_on, plan_name in rows.all()
    ]


@router.post(
    "/users",
    response_model=AdminCreateUserResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_user(
    body: AdminCreateUserRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AdminCreateUserResponse:
    """Создать юзера. Сервер генерит одноразовый пароль и отдаёт его ОДИН раз.

    Набор обязателен: от его `starts_on` считается окно Динамики участника.
    """
    user, password = await user_administration.provision_user(session, body)
    return AdminCreateUserResponse(
        id=user.id, username=user.username, one_time_password=password
    )


@router.patch("/users/{user_id}", response_model=UserOut)
async def update_user(
    user_id: int,
    body: AdminUpdateUserRequest,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> User:
    """Частичное обновление юзера: применяем только переданные whitelisted-поля."""
    return await user_administration.update_user(session, user_id, body, current_admin)


@router.post("/users/{user_id}/limbo", response_model=UserOut)
async def send_to_limbo(
    user_id: int,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> User:
    """Явный ручной вход в Междумирье (ARG-132) — из кнопки в AdminDynamics, а
    не как побочный эффект смены тарифа через PATCH /users/{id}. Переиспользует
    тот же `apply_plan_change`, что и PATCH: только источник события другой
    (кнопка «Отправить в Междумирье», а не форма редактирования тарифа).

    Требует, чтобы участник реально понижался (платный тариф → «Наблюдатель») —
    та же логика, что решает `apply_plan_change`; иначе отказ 400, чтобы админ
    не думал, что что-то произошло, когда на самом деле ничего не изменилось.
    """
    return await user_administration.send_to_limbo(session, user_id, current_admin)


@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(
    user_id: int,
    admin: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Полностью удалить пользователя и его личный след.

    Отказываемся удалять, если юзер владеет ДОЛГОИГРАЮЩИМ/ОБЩИМ контентом (статьи БЗ,
    стикерпаки, события календаря, группы/каналы) — такое нельзя молча стереть, оно
    видно другим. Личный след (членства, состояние прочтения, закрепы, свои сообщения,
    личный канал, DM с любым собеседником) удаляем каскадно в одной транзакции — DM
    двусторонний и без одного из двух участников теряет смысл, поэтому блокером не
    считается.

    Рассчитано на удаление служебных/тестовых учёток. Роутер уже под require_admin.
    """
    await user_deletion.delete_user(session, user_id, actor_id=admin.id)
