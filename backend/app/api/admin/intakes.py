"""Административные маршруты для раздела intakes."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.models.expedition import STAGE_KINDS, IntakeStage
from app.models.intake import Intake
from app.models.user import User
from app.schemas.expedition import StageOut, StagesUpdate
from app.schemas.intake import (
    IntakeCreateRequest,
    IntakeOut,
    IntakeTorchRequest,
    IntakeUpdateRequest,
)

router = APIRouter(prefix="/api/admin")


def _intake_out(intake: Intake, user_count: int) -> IntakeOut:
    return IntakeOut(
        id=intake.id,
        name=intake.name,
        starts_on=intake.starts_on,
        ends_on=intake.ends_on,
        created_at=intake.created_at,
        user_count=user_count,
        graduation_popup_text=intake.graduation_popup_text,
        torch_stub_text=intake.torch_stub_text,
        torch_kb_intake_id=intake.torch_kb_intake_id,
        torch_hidden=intake.torch_hidden,
    )


@router.get("/intakes", response_model=list[IntakeOut])
async def list_intakes(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[IntakeOut]:
    """Наборы по убыванию starts_on. Первый — целевой набор intake-бота;
    платформа выбирает последний уже начавшийся поток по дате МСК.

    `user_count` считаем здесь, чтобы админка показывала и пустые наборы (только что
    созданный набор ещё никого не содержит, но выбрать его при заведении юзера надо).
    """
    counts = (
        select(User.intake_id.label("intake_id"), func.count().label("cnt"))
        .where(User.intake_id.is_not(None))
        .group_by(User.intake_id)
        .subquery()
    )
    rows = await session.execute(
        select(Intake, func.coalesce(counts.c.cnt, 0))
        .outerjoin(counts, counts.c.intake_id == Intake.id)
        .order_by(Intake.starts_on.desc())
    )
    return [_intake_out(intake, user_count) for intake, user_count in rows.all()]


@router.post("/intakes", response_model=IntakeOut, status_code=status.HTTP_201_CREATED)
async def create_intake(
    body: IntakeCreateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> IntakeOut:
    """Создать набор. Дата старта уникальна — два набора в один день бессмысленны."""
    intake = Intake(
        name=(body.name or "").strip() or None, starts_on=body.starts_on, ends_on=body.ends_on,
    )
    session.add(intake)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Набор с такой датой старта уже существует",
        ) from exc
    await session.refresh(intake)  # created_at приходит из server_default
    return _intake_out(intake, 0)


@router.patch("/intakes/{intake_id}", response_model=IntakeOut)
async def update_intake(
    intake_id: int,
    body: IntakeUpdateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> IntakeOut:
    """Подвинуть дату закрытия набора (`starts_on` без API — см. ARG-89)."""
    intake = await session.get(Intake, intake_id)
    if intake is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Набор не найден")
    if body.ends_on <= intake.starts_on:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Дата закрытия должна быть позже даты старта"
        )
    intake.ends_on = body.ends_on
    await session.flush()
    user_count = (
        await session.scalar(
            select(func.count()).select_from(User).where(User.intake_id == intake.id)
        )
    ) or 0
    return _intake_out(intake, user_count)


@router.patch("/intakes/{intake_id}/torch", response_model=IntakeOut)
async def update_intake_torch(
    intake_id: int,
    body: IntakeTorchRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> IntakeOut:
    """Видимость Грота, тексты и мост к базе знаний для потока."""
    intake = await session.get(Intake, intake_id)
    if intake is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Набор не найден")
    changes = body.model_dump(exclude_unset=True)
    for field in ("graduation_popup_text", "torch_stub_text"):
        if field in changes:
            setattr(intake, field, (changes[field] or "").strip() or None)
    if "torch_kb_intake_id" in changes:
        kb_id = changes["torch_kb_intake_id"]
        if kb_id is not None:
            if kb_id == intake.id:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST, "Поток не может ссылаться сам на себя"
                )
            if await session.get(Intake, kb_id) is None:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "Набор не найден")
        intake.torch_kb_intake_id = kb_id
    if "torch_hidden" in changes:
        intake.torch_hidden = body.torch_hidden
    await session.flush()
    user_count = (
        await session.scalar(
            select(func.count()).select_from(User).where(User.intake_id == intake.id)
        )
    ) or 0
    return _intake_out(intake, user_count)


@router.get("/intakes/{intake_id}/stages", response_model=list[StageOut])
async def get_intake_stages(
    intake_id: int,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[IntakeStage]:
    """Расписание Круга Экспедиции потока. Пустой список — не заведено: фронт/агрегат
    дашборда падает на равные четверти (см. app/services/expedition.fallback_stages)."""
    if await session.get(Intake, intake_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Набор не найден")
    rows = await session.execute(
        select(IntakeStage).where(IntakeStage.intake_id == intake_id)
    )
    by_kind = {s.kind: s for s in rows.scalars().all()}
    return [by_kind[k] for k in STAGE_KINDS if k in by_kind]


@router.put("/intakes/{intake_id}/stages", response_model=list[StageOut])
async def set_intake_stages(
    intake_id: int,
    body: StagesUpdate,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[IntakeStage]:
    """Заменяет расписание целиком — фиксированные шесть этапов, частичный PATCH
    только плодил бы несогласованные графики (пропущенный этап посреди круга)."""
    if await session.get(Intake, intake_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Набор не найден")

    kinds = [s.kind for s in body.stages]
    if set(kinds) != set(STAGE_KINDS):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Нужны все шесть этапов, каждый ровно один раз"
        )
    order_index = {k: i for i, k in enumerate(STAGE_KINDS)}
    ordered = sorted(body.stages, key=lambda s: order_index[s.kind])
    for prev, nxt in zip(ordered, ordered[1:], strict=False):
        if nxt.air_date <= prev.air_date:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"Эфир «{nxt.kind}» должен быть позже эфира «{prev.kind}»",
            )

    await session.execute(delete(IntakeStage).where(IntakeStage.intake_id == intake_id))
    rows = [
        IntakeStage(
            intake_id=intake_id,
            kind=s.kind,
            air_date=s.air_date,
            air_time=s.air_time,
            task_id=s.task_id,
        )
        for s in ordered
    ]
    session.add_all(rows)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Одно из заданий не существует"
        ) from exc
    return rows
