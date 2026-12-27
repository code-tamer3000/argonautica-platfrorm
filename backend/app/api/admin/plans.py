"""Административные маршруты для раздела plans."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.models.plan import Plan
from app.schemas.plan import PlanCreateRequest, PlanOut, PlanUpdateRequest
from app.services.visibility import CHEAP_TARIFF_NAME

router = APIRouter(prefix="/api/admin")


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
