"""Переиздание задач между потоками."""
from collections.abc import Sequence
from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.task import Task, TaskMedia, TaskPlan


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
