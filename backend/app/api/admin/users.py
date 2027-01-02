"""Административные маршруты для раздела users."""
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, PositiveInt
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_authenticated_user,
    get_current_active_user,
    require_active_account,
    require_admin,
)
from app.core.config import get_settings
from app.db.session import get_session
from app.models.domain_catalog import ExpeditionPlan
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
from app.services.expedition_access import get_expedition_capabilities, list_accessible_expeditions
from app.services.participation_session import require_participation_context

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


enrollment_router = APIRouter(prefix="/api/admin/enrollment", tags=["admin"])
EnrollmentSession = Annotated[AsyncSession, Depends(get_session)]
EnrollmentOperator = Annotated[User, Depends(get_authenticated_user)]
Revision = Annotated[str | None, Header(alias="X-Expedition-Revision")]


class EnrollmentAccount(BaseModel):
    id: int
    username: str
    display_name: str


class EnrollmentPlan(BaseModel):
    id: int
    name: str


class EnrollmentExpedition(BaseModel):
    id: int
    name: str | None
    starts_on: str
    plans: list[EnrollmentPlan]


class EnrollmentOptions(BaseModel):
    accounts: list[EnrollmentAccount]
    expeditions: list[EnrollmentExpedition]


class EnrollmentRequest(BaseModel):
    user_id: PositiveInt
    expedition_id: PositiveInt
    plan_id: PositiveInt


class EnrollmentResult(BaseModel):
    membership_id: int
    expedition_id: int
    plan: EnrollmentPlan


async def _check_enrollment_context(
    context_expedition_id: int,
    request: Request,
    user: EnrollmentOperator,
    session: EnrollmentSession,
    revision: Revision = None,
) -> None:
    require_active_account(user)
    capabilities = await require_participation_context(
        session,
        user_id=user.id,
        sid=request.state.expedition_sid,
        expected_revision=revision,
        expedition_id=context_expedition_id,
    )
    if not capabilities.can_administer:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Нет права на зачисление")


@enrollment_router.get("")
async def enrollment_options(
    context_expedition_id: int,
    request: Request,
    user: EnrollmentOperator,
    session: EnrollmentSession,
    revision: Revision = None,
) -> EnrollmentOptions | None:
    if not get_settings().expedition_enrollment_enabled:
        return None
    await _check_enrollment_context(context_expedition_id, request, user, session, revision)

    expeditions: dict[int, EnrollmentExpedition] = {}
    for intake in await list_accessible_expeditions(session, user_id=user.id):
        capabilities = await get_expedition_capabilities(
            session, user_id=user.id, expedition_id=intake.id
        )
        if capabilities.can_administer:
            expeditions[intake.id] = EnrollmentExpedition(
                id=intake.id, name=intake.name, starts_on=intake.starts_on.isoformat(), plans=[]
            )
    plans = await session.scalars(
        select(ExpeditionPlan)
        .where(ExpeditionPlan.expedition_id.in_(list(expeditions)), ExpeditionPlan.is_active)
        .order_by(ExpeditionPlan.price, ExpeditionPlan.id)
    )
    for plan in plans:
        expeditions[plan.expedition_id].plans.append(EnrollmentPlan(id=plan.id, name=plan.name))

    accounts = await session.execute(
        select(User.id, User.username, User.display_name).order_by(User.display_name, User.id)
    )
    return EnrollmentOptions(
        accounts=[
            EnrollmentAccount(id=user_id, username=username, display_name=display_name)
            for user_id, username, display_name in accounts
        ],
        expeditions=list(expeditions.values()),
    )


@enrollment_router.post("")
async def enroll_user(
    context_expedition_id: int,
    body: EnrollmentRequest,
    request: Request,
    user: EnrollmentOperator,
    session: EnrollmentSession,
    revision: Revision = None,
) -> EnrollmentResult:
    if not get_settings().expedition_enrollment_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Зачисление недоступно")
    await _check_enrollment_context(context_expedition_id, request, user, session, revision)
    if body.expedition_id != context_expedition_id:
        capabilities = await get_expedition_capabilities(
            session, user_id=user.id, expedition_id=body.expedition_id
        )
        if not capabilities.can_administer:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Нет права на зачисление в экспедицию")

    participant, plan = await user_administration.enroll_participant(
        session, user_id=body.user_id, expedition_id=body.expedition_id, plan_id=body.plan_id
    )
    return EnrollmentResult(
        membership_id=participant.membership_id,
        expedition_id=body.expedition_id,
        plan=EnrollmentPlan(id=plan.id, name=plan.name),
    )
