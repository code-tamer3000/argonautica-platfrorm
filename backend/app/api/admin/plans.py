"""Административные маршруты для раздела plans."""
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_authenticated_user, require_active_account
from app.core.config import get_settings
from app.db.session import get_session
from app.models.domain_catalog import Expedition, ExpeditionPlan
from app.models.plan import Plan
from app.models.user import User
from app.schemas.plan import PlanCreateRequest, PlanOut, PlanUpdateRequest
from app.services.participation_session import require_participation_context
from app.services.visibility import CHEAP_TARIFF_NAME

router = APIRouter(prefix="/api/admin")
expedition_router = APIRouter(prefix="/api/admin/expeditions/{expedition_id}/plans", tags=["admin"])
Session = Annotated[AsyncSession, Depends(get_session)]
Account = Annotated[User, Depends(get_authenticated_user)]
Revision = Annotated[str | None, Header(alias="X-Expedition-Revision")]


@router.get("/plans", response_model=list[PlanOut])
async def list_plans(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[PlanOut]:
    """Все тарифы (включая неактивные — админ должен видеть их, чтобы включить обратно)."""
    stmt = select(Plan).order_by(Plan.price)
    plans = list((await session.execute(stmt)).scalars().all())
    return [
        PlanOut.model_validate(plan).model_copy(
            update={"is_cheap": plan.name == CHEAP_TARIFF_NAME}
        )
        for plan in plans
    ]


@router.post("/plans", response_model=PlanOut, status_code=status.HTTP_201_CREATED)
async def create_plan(
    body: PlanCreateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Plan:
    """Создать тариф. Бот-воронка (ARG-92) читает активные тарифы напрямую из БД."""
    plan = Plan(
        name=body.name,
        price=body.price,
        description=body.description,
        is_active=body.is_active,
        discipline_tracked=body.discipline_tracked,
    )
    session.add(plan)
    await session.flush()
    await session.refresh(plan)
    return plan


@router.patch("/plans/{plan_id}", response_model=PlanOut)
async def update_plan(
    plan_id: int,
    body: PlanUpdateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Plan:
    """Частичное обновление тарифа — цена/название меняются без редеплоя бота."""
    plan = await session.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Тариф не найден")
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(plan, field, value)
    await session.flush()
    await session.refresh(plan)
    return plan


@router.delete("/plans/{plan_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_plan(
    plan_id: int,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Удалить тариф. 409, если на него ещё ссылаются участники/заявки.

    В этом случае деактивируй тариф вместо удаления.
    """
    plan = await session.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Тариф не найден")
    await session.delete(plan)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Тариф уже выбран участником — деактивируй вместо удаления",
        ) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


async def _check_expedition_plan_access(
    expedition_id: int,
    request: Request,
    user: Account,
    session: Session,
    revision: Revision = None,
) -> None:
    require_active_account(user)
    capabilities = await require_participation_context(
        session,
        user_id=user.id,
        sid=request.state.expedition_sid,
        expected_revision=revision,
        expedition_id=expedition_id,
    )
    if not capabilities.can_administer:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Нет доступа к тарифам экспедиции")
    if await session.get(Expedition, expedition_id) is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Тарифы экспедиции ещё не перенесены")


async def _require_expedition_plan_admin(
    expedition_id: int,
    request: Request,
    user: Account,
    session: Session,
    revision: Revision = None,
) -> None:
    if not get_settings().expedition_plan_admin_enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Раздел тарифов недоступен")
    await _check_expedition_plan_access(expedition_id, request, user, session, revision)


async def _scoped_plan(session: AsyncSession, expedition_id: int, plan_id: int) -> ExpeditionPlan:
    stmt = select(ExpeditionPlan).where(
        ExpeditionPlan.id == plan_id, ExpeditionPlan.expedition_id == expedition_id
    )
    plan = await session.scalar(stmt)
    if plan is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Тариф не найден")
    return plan


def _plan_out(plan: ExpeditionPlan) -> PlanOut:
    return PlanOut.model_validate(plan).model_copy(
        update={"is_cheap": plan.name == CHEAP_TARIFF_NAME}
    )


@expedition_router.get("")
async def list_expedition_plans(
    expedition_id: int,
    request: Request,
    user: Account,
    session: Session,
    revision: Revision = None,
) -> list[PlanOut] | None:
    if not get_settings().expedition_plan_admin_enabled:
        return None
    await _check_expedition_plan_access(expedition_id, request, user, session, revision)
    stmt = (
        select(ExpeditionPlan)
        .where(ExpeditionPlan.expedition_id == expedition_id)
        .order_by(ExpeditionPlan.price, ExpeditionPlan.id)
    )
    return [_plan_out(plan) for plan in await session.scalars(stmt)]


@expedition_router.post(
    "", status_code=status.HTTP_201_CREATED, dependencies=[Depends(_require_expedition_plan_admin)]
)
async def create_expedition_plan(
    expedition_id: int, body: PlanCreateRequest, session: Session
) -> PlanOut:
    plan = ExpeditionPlan(expedition_id=expedition_id, **body.model_dump())
    session.add(plan)
    await session.flush()
    await session.refresh(plan)
    return _plan_out(plan)


@expedition_router.patch("/{plan_id}", dependencies=[Depends(_require_expedition_plan_admin)])
async def update_expedition_plan(
    expedition_id: int, plan_id: int, body: PlanUpdateRequest, session: Session
) -> PlanOut:
    plan = await _scoped_plan(session, expedition_id, plan_id)
    for field, value in body.model_dump(exclude_unset=True).items():
        if value is None:
            raise HTTPException(422, f"Поле {field} не может быть пустым")
        setattr(plan, field, value)
    await session.flush()
    await session.refresh(plan)
    return _plan_out(plan)


@expedition_router.delete(
    "/{plan_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(_require_expedition_plan_admin)],
)
async def delete_expedition_plan(expedition_id: int, plan_id: int, session: Session) -> Response:
    plan = await _scoped_plan(session, expedition_id, plan_id)
    in_snapshot = await session.scalar(text("""
        SELECT EXISTS (
            SELECT 1 FROM commerce.intake_applications
            WHERE expedition_id = :expedition_id AND price_snapshot ? :plan_key
        )
    """), {"expedition_id": expedition_id, "plan_key": str(plan_id)})
    message = "Тариф связан с участником, заявкой или переносом данных. Деактивируйте его."
    if plan.legacy_plan_id is not None or in_snapshot:
        raise HTTPException(status.HTTP_409_CONFLICT, message)
    await session.delete(plan)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, message) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)
