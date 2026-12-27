"""Переиздание задач между потоками."""
from collections.abc import Sequence
from datetime import datetime

from fastapi import HTTPException, status
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.intake import Intake
from app.models.plan import Plan
from app.models.task import Task, TaskMedia, TaskPlan
from app.schemas.task import RepublishRequest
from app.services.tasks.access import is_published, load_task
from app.services.tasks.calendar import sync_task_calendar_event
from app.services.tasks.events import fan_out_task_event
from app.ws import schemas as ws_schemas


async def clone_task(
    session: AsyncSession,
    source: Task,
    *,
    intake_id: int,
    created_by: int,
    deadline_at: datetime | None,
    publish_at: datetime | None,
    plan_ids: list[int] | None,
) -> Task:
    """Клонировать задачу для другого потока («База заданий», переиздание).

    Всегда создаёт `common`-задачу (адресатов прошлого потока не переносим —
    у common-типа их и не было явно, а individual/pair/stream переиздаются
    только вручную через «Создать на основе», см. docs/TASKS.md — их сетка/пары
    строятся от конкретных выбранных участников). Копирует текст, привязку к
    KB, флаг sets_display_name и медиа условия (те же media_asset_id — доступ к
    медиа гейтится по задаче, а не по владельцу ассета, переливать файлы не
    нужно). НЕ копирует task_assignments/submissions/comments — ради этого клон
    и существует: у нового потока, включая тех, кто уже сдавал оригинал в
    прошлом потоке, чистый старт (нет строки назначения — нечему мешать).

    `source_task_id` нового клона указывает на корень «семейства» переизданий
    (сам `source`, если он оригинал, иначе — уже проставленный у него
    `source_task_id`) — так список базы заданий может показать, на какие
    потоки семейство уже переиздано, не обходя цепочку клонов.
    """
    root_id = source.source_task_id or source.id
    clone = Task(
        type="common",
        title=source.title,
        body=source.body,
        kb_item_id=source.kb_item_id,
        # Тот же playlist_id, что у источника — как и media_asset_id ниже: доступ
        # к трекам гейтится по задаче-носителю, а не по владельцу плейлиста, так
        # что переливать файлы не нужно. Без этого переиздание теряло плейлист.
        playlist_id=source.playlist_id,
        deadline_at=deadline_at,
        publish_at=publish_at,
        created_by=created_by,
        intake_id=intake_id,
        sets_display_name=source.sets_display_name,
        source_task_id=root_id,
    )
    session.add(clone)
    await session.flush()

    if plan_ids is None:
        plan_ids = list(
            (
                await session.scalars(
                    select(TaskPlan.plan_id).where(TaskPlan.task_id == source.id)
                )
            ).all()
        )
    for plan_id in dict.fromkeys(plan_ids):
        session.add(TaskPlan(task_id=clone.id, plan_id=plan_id))

    media_asset_ids = (
        await session.scalars(
            select(TaskMedia.media_asset_id).where(TaskMedia.task_id == source.id)
        )
    ).all()
    for media_asset_id in media_asset_ids:
        session.add(TaskMedia(task_id=clone.id, media_asset_id=media_asset_id))

    await session.flush()
    return clone


async def family_published_intake_ids(
    session: AsyncSession, root_ids: Sequence[int]
) -> dict[int, list[int]]:
    """Для каждого корня «семейства» переизданий — потоки, куда оно уже
    переиздано (сам корень + все его клоны, кроме мягко удалённых, с
    непустым `intake_id`). База заданий использует это, чтобы не дать
    переиздать семейство дважды на один и тот же поток.
    """
    if not root_ids:
        return {}
    rows = await session.execute(
        select(Task.id, Task.source_task_id, Task.intake_id, Task.deleted_at).where(
            or_(Task.id.in_(root_ids), Task.source_task_id.in_(root_ids))
        )
    )
    result: dict[int, list[int]] = {rid: [] for rid in root_ids}
    for task_id, source_task_id, intake_id, deleted_at in rows.all():
        if deleted_at is not None or intake_id is None:
            continue
        root = source_task_id or task_id
        if root in result:
            result[root].append(intake_id)
    return result


async def republish_task(
    session: AsyncSession, task_id: int, body: RepublishRequest, *, created_by: int
) -> Task:
    """Проверить и переиздать задачу в другом потоке, обновить календарь и уведомить."""
    source = await load_task(session, task_id)
    if source.type not in ("individual", "common") or source.pair_id is not None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Pair/stream tasks and cross-tasks cannot be republished; use «Создать на основе»",
        )
    if await session.get(Intake, body.intake_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Intake not found")
    if body.plan_ids:
        found = await session.execute(select(Plan.id).where(Plan.id.in_(body.plan_ids)))
        if set(found.scalars().all()) != set(body.plan_ids):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Plan not found")

    root_id = source.source_task_id or source.id
    already = await family_published_intake_ids(session, [root_id])
    if body.intake_id in already.get(root_id, []):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "This task family is already republished for this intake",
        )

    clone = await clone_task(
        session,
        source,
        intake_id=body.intake_id,
        created_by=created_by,
        deadline_at=body.deadline_at,
        publish_at=body.publish_at,
        plan_ids=body.plan_ids,
    )
    if clone.deadline_at is not None:
        await sync_task_calendar_event(session, clone)
    await session.refresh(clone)
    if is_published(clone):
        await fan_out_task_event(
            session,
            clone,
            ws_schemas.task_created_event(clone.id, clone.type, clone.title),
        )
    return clone
