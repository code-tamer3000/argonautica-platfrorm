"""Административные маршруты для раздела survey."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import get_session
from app.models.intake import Intake
from app.models.media import MediaAsset
from app.models.plan import Plan
from app.models.survey import SurveyResponse
from app.models.task import Task, TaskAssignment
from app.models.user import User
from app.schemas.expedition import PendingGraduationTaskOut
from app.schemas.survey import (
    SurveyGiftRequest,
    SurveyInviteRequest,
    SurveyOverviewOut,
    SurveyRowOut,
)
from app.services.survey_form import question_form

router = APIRouter(prefix="/api/admin")


@router.get("/survey", response_model=SurveyOverviewOut)
async def survey_overview(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SurveyOverviewOut:
    """Кому показана анкета, кто её сдал и что ответил — одной таблицей.

    Форму отдаём вместе со строками: админка подписывает ответы по канону, а не
    по своей копии вопросов. Тариф/поток денормализуем сюда же (тот же приём,
    что и `list_users`) — админка фильтрует и группирует без второго запроса.
    """
    rows = (
        await session.execute(
            select(User, SurveyResponse, Intake.starts_on, Plan.name)
            .outerjoin(SurveyResponse, SurveyResponse.user_id == User.id)
            .outerjoin(Intake, Intake.id == User.intake_id)
            .outerjoin(Plan, Plan.id == User.plan_id)
            .where(User.role != "admin")
            .order_by(User.display_name)
        )
    ).all()

    # Гейт артефакта (ARG-159/ARG-162): сколько из обязательных заданий, зафикси-
    # рованных снимком на момент сдачи анкеты, уже принято — считаем одним батчем
    # на все строки, а не запросом на человека (пачка может быть в сотню людей).
    required_by_user: dict[int, list[int]] = {
        user.id: response.required_task_ids
        for user, response, _, _ in rows
        if response is not None and response.required_task_ids
    }
    all_required_ids = {tid for ids in required_by_user.values() for tid in ids}
    titles_by_task: dict[int, str] = {}
    accepted_by_user: dict[int, set[int]] = {}
    if all_required_ids:
        titles_by_task = dict(
            (
                await session.execute(
                    select(Task.id, Task.title).where(
                        Task.id.in_(all_required_ids), Task.deleted_at.is_(None)
                    )
                )
            ).all()
        )
        accepted_rows = await session.execute(
            select(TaskAssignment.user_id, TaskAssignment.task_id).where(
                TaskAssignment.user_id.in_(required_by_user.keys()),
                TaskAssignment.task_id.in_(all_required_ids),
                TaskAssignment.status == "accepted",
            )
        )
        for uid, tid in accepted_rows.all():
            accepted_by_user.setdefault(uid, set()).add(tid)

    items = []
    for user, response, starts_on, plan_name in rows:
        required_ids = required_by_user.get(user.id, [])
        accepted_ids = accepted_by_user.get(user.id, set())
        pending = [
            PendingGraduationTaskOut(id=tid, title=titles_by_task[tid])
            for tid in required_ids
            if tid not in accepted_ids and tid in titles_by_task
        ]
        items.append(
            SurveyRowOut(
                user_id=user.id,
                username=user.username,
                display_name=user.display_name,
                invited=user.survey_required or response is not None,
                completed_at=response.created_at if response else None,
                publish_consent=bool(response and response.publish_consent),
                has_gift=user.survey_gift_asset_id is not None,
                gift_asset_id=user.survey_gift_asset_id,
                answers=response.answers if response else None,
                version=response.version if response else None,
                plan_id=user.plan_id,
                plan_name=plan_name,
                intake_id=user.intake_id,
                intake_starts_on=starts_on,
                mandatory_total=(
                    len(required_ids) if response is not None and required_ids else None
                ),
                mandatory_pending=pending,
            )
        )
    return SurveyOverviewOut(
        form=question_form(),
        rows=items,
        invited_count=sum(1 for i in items if i.invited),
        completed_count=sum(1 for i in items if i.completed_at is not None),
    )


@router.post("/survey/invite", status_code=status.HTTP_204_NO_CONTENT)
async def invite_to_survey(
    body: SurveyInviteRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Показать анкету перечисленным участникам — платформа для них закрывается.

    Тем, кто анкету уже сдал, флаг не поднимаем: сдавать её можно один раз, иначе
    человек упрётся в 409 и останется заперт.
    """
    already_done = (
        (
            await session.execute(
                select(SurveyResponse.user_id).where(
                    SurveyResponse.user_id.in_(body.user_ids)
                )
            )
        )
        .scalars()
        .all()
    )
    targets = set(body.user_ids) - set(already_done)
    if not targets:
        return
    await session.execute(
        update(User)
        .where(User.id.in_(targets), User.role != "admin")
        .values(survey_required=True)
    )
    await session.flush()


@router.delete("/survey/invite/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_survey_invite(
    user_id: int,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Снять блокировку с человека, не дожидаясь анкеты."""
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    user.survey_required = False
    await session.flush()


@router.patch("/survey/gift/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def set_survey_gift(
    user_id: int,
    body: SurveyGiftRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Привязать участнику его личную книгу (media_asset_id) или отвязать (null)."""
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    if body.media_asset_id is not None:
        asset = await session.get(MediaAsset, body.media_asset_id)
        if asset is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Media asset not found")
    user.survey_gift_asset_id = body.media_asset_id
    await session.flush()
