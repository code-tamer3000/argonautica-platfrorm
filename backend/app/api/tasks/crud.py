import secrets
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import delete as sa_delete
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_admin
from app.db.session import get_session
from app.models.intake import Intake
from app.models.kb import KbItem
from app.models.media import MediaAsset
from app.models.plan import Plan
from app.models.task import (
    Task,
    TaskAssignment,
    TaskMedia,
    TaskPair,
    TaskPairMember,
    TaskPlan,
    TaskStream,
    TaskStreamNode,
    TaskStreamNodeMember,
)
from app.models.user import User
from app.schemas.structure import StructureQuestion
from app.schemas.task import TaskCreate, TaskOut, TaskUpdate
from app.services import stream as stream_service
from app.services.media import load_attachable_playlist
from app.services.tasks import fan_out_task_event, is_published, load_task, sync_task_calendar_event
from app.services.tasks.queries import load_task_out
from app.ws import schemas as ws_schemas

router = APIRouter()

# Поля, которые admin вправе править через PATCH.
_PATCHABLE_FIELDS = {
    "title",
    "body",
    "deadline_at",
    "kb_item_id",
    "intake_id",
    "publish_at",
    "required_for_graduation",
}


def validate_structure(
    intake_id: int | None, deadline: datetime | None, questions: list[StructureQuestion] | None
) -> None:
    if intake_id is None or deadline is None or deadline.tzinfo is None or not questions:
        raise HTTPException(422, "Укажите поток, дедлайн и вопросы")
    if len({q.id for q in questions}) != len(questions):
        raise HTTPException(422, "Идентификаторы вопросов должны быть уникальны")


async def _assert_kb_item_exists(session: AsyncSession, kb_item_id: int | None) -> None:
    if kb_item_id is None:
        return
    if await session.get(KbItem, kb_item_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "KB item not found")


async def _assert_intake_exists(session: AsyncSession, intake_id: int | None) -> None:
    if intake_id is None:
        return
    if await session.get(Intake, intake_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Intake not found")


async def _assert_plans_exist(session: AsyncSession, plan_ids: list[int]) -> None:
    if not plan_ids:
        return
    found = await session.execute(select(Plan.id).where(Plan.id.in_(plan_ids)))
    if set(found.scalars().all()) != set(plan_ids):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Plan not found")


async def _set_task_plans(session: AsyncSession, task_id: int, plan_ids: list[int]) -> None:
    """Полностью заменить набор тарифов задачи."""
    await session.execute(sa_delete(TaskPlan).where(TaskPlan.task_id == task_id))
    for plan_id in dict.fromkeys(plan_ids):
        session.add(TaskPlan(task_id=task_id, plan_id=plan_id))


async def _assert_users_exist(session: AsyncSession, user_ids: list[int]) -> None:
    """Все переданные user_id должны существовать, иначе 422."""
    if not user_ids:
        return
    found = await session.execute(
        select(User.id).where(User.id.in_(user_ids))
    )
    if set(found.scalars().all()) != set(user_ids):
        # 422 как у pydantic-валидации (константа Starlette переименована).
        raise HTTPException(422, "Assignee not found")


@router.post("", response_model=TaskOut, status_code=201)
async def create_task(
    body: TaskCreate,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TaskOut:
    """Создать задачу. individual требует ≥1 существующего адресата (иначе 422).

    Для individual создаём строки назначений сразу; для common — лениво при сдаче.
    Дедлайн (если задан) синхронизируется с событием календаря. Фан-аут task.created.
    """
    await _assert_kb_item_exists(session, body.kb_item_id)
    await _assert_intake_exists(session, body.intake_id)
    await _assert_plans_exist(session, body.plan_ids)
    if body.playlist_id is not None:
        # Свой плейлист или уже доступный админу (пикер «выбрать существующий»).
        await load_attachable_playlist(session, body.playlist_id, current_admin)

    if body.type == "structure":
        validate_structure(body.intake_id, body.deadline_at, body.questions)
    elif body.questions is not None:
        raise HTTPException(422, "Only structure tasks have questions")

    pairs_input: list[list[int]] = []
    stream_user_ids: list[int] = []
    if body.type == "individual":
        assignee_ids = list(dict.fromkeys(body.assignee_ids))
        if not assignee_ids:
            raise HTTPException(
                422, "Individual task requires at least one assignee"
            )
        await _assert_users_exist(session, assignee_ids)
    elif body.type == "pair":
        if not body.pairs:
            raise HTTPException(422, "Pair task requires at least one pair")
        pairs_input = [p.user_ids for p in body.pairs]
        flat = [uid for pair in pairs_input for uid in pair]
        if len(set(flat)) != len(flat):
            # Один человек — максимум в одной паре задания (см. uq_task_pair_member).
            raise HTTPException(422, "A user may appear in only one pair")
        await _assert_users_exist(session, flat)
        assignee_ids = []
    elif body.type == "stream":
        stream_user_ids = list(dict.fromkeys(body.participant_ids))
        if len(stream_user_ids) < stream_service.MIN_PARTICIPANTS:
            raise HTTPException(422, "Stream task requires at least two participants")
        await _assert_users_exist(session, stream_user_ids)
        assignee_ids = []
    else:
        assignee_ids = []

    task = Task(
        type=body.type,
        questions=[q.model_dump() for q in body.questions] if body.questions else None,
        title=body.title,
        body=body.body,
        kb_item_id=body.kb_item_id,
        deadline_at=body.deadline_at,
        publish_at=body.publish_at,
        is_draft=body.is_draft,
        created_by=current_admin.id,
        intake_id=body.intake_id,
        playlist_id=body.playlist_id,
    )
    session.add(task)
    await session.flush()
    await _set_task_plans(session, task.id, body.plan_ids)

    for uid in assignee_ids:
        session.add(TaskAssignment(task_id=task.id, user_id=uid))

    # Пары: task_pairs + members (случайный организатор встречи) + назначение
    # родительского pair-задания каждому участнику (для статуса «выполнено/нет»).
    for user_ids in pairs_input:
        organizer_id = secrets.choice(user_ids)
        pair = TaskPair(
            task_id=task.id, meeting_organizer_id=organizer_id
        )
        session.add(pair)
        await session.flush()
        for uid in user_ids:
            session.add(
                TaskPairMember(pair_id=pair.id, task_id=task.id, user_id=uid)
            )
            session.add(TaskAssignment(task_id=task.id, user_id=uid))

    # Поток: сетку строит сервер (build_bracket), членство денормализуем на все
    # раунды, каждому участнику — назначение родительской задачи (бейдж/прогресс).
    if stream_user_ids:
        specs = stream_service.build_bracket(stream_user_ids)
        depth = max(spec.round for spec in specs)
        node_ids: list[int] = []
        for spec in specs:
            node = TaskStreamNode(
                task_id=task.id,
                round=spec.round,
                position=spec.position,
                side=spec.side,
                parent_id=None,  # проставим вторым проходом: родитель создаётся позже
            )
            session.add(node)
            await session.flush()
            node_ids.append(node.id)
            for uid in spec.member_ids:
                session.add(
                    TaskStreamNodeMember(
                        node_id=node.id, task_id=task.id, user_id=uid
                    )
                )
        for spec, node_id in zip(specs, node_ids, strict=True):
            if spec.parent_index is not None:
                child = await session.get(TaskStreamNode, node_id)
                if child is not None:
                    child.parent_id = node_ids[spec.parent_index]
        for uid in stream_user_ids:
            session.add(TaskAssignment(task_id=task.id, user_id=uid))
        session.add(TaskStream(task_id=task.id, stage=0, depth=depth))
        await session.flush()

    media_ids = list(dict.fromkeys(body.media_asset_ids))
    if media_ids:
        found = await session.execute(
            select(MediaAsset.id).where(
                MediaAsset.id.in_(media_ids),
                MediaAsset.created_by == current_admin.id,
            )
        )
        if set(found.scalars().all()) != set(media_ids):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Media asset not found")
        for asset_id in media_ids:
            session.add(TaskMedia(task_id=task.id, media_asset_id=asset_id))

    await session.flush()

    if task.deadline_at is not None:
        await sync_task_calendar_event(session, task)

    await session.refresh(task)
    # Запланированная (publish_at в будущем) задача пока скрыта от всех, кроме
    # админа — фан-аут task.created прошёл бы мимо смысла: получатели ещё не
    # видят задачу ни в списке, ни по прямому запросу (assert_task_visible).
    if is_published(task):
        await fan_out_task_event(
            session, task, ws_schemas.task_created_event(task.id, task.type, task.title)
        )
    return await load_task_out(session, task)


@router.patch("/{task_id}", response_model=TaskOut)
async def update_task(
    task_id: int,
    body: TaskUpdate,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TaskOut:
    """Частичное обновление whitelisted-полей. Ресинк календаря, фан-аут task.updated."""
    task = await load_task(session, task_id)

    changes = body.model_dump(exclude_unset=True)
    if task.type == "structure":
        await session.refresh(task, with_for_update=True)
        questions = (
            body.questions if "questions" in changes
            else [StructureQuestion.model_validate(q) for q in task.questions or []]
        )
        validate_structure(changes.get("intake_id", task.intake_id),
                           changes.get("deadline_at", task.deadline_at), questions)
        if "questions" in changes and changes["questions"] != task.questions:
            started = await session.scalar(
                select(TaskAssignment.id).where(TaskAssignment.task_id == task.id).limit(1)
            )
            if started is not None:
                raise HTTPException(409, "После первой записи вопросы изменить нельзя")
            task.questions = changes["questions"]
    elif "questions" in changes:
        raise HTTPException(422, "Only structure tasks have questions")
    # Черновик → публикация. Запоминаем ДО применения изменений: получателям
    # такая задача ни разу не показывалась, поэтому им уходит task.created
    # (как при обычном создании), а не task.updated про «изменилось условие».
    was_draft = task.is_draft
    if changes.get("is_draft") is not None:
        task.is_draft = changes["is_draft"]
    # playlist_id: не передан — не трогаем; id — прикрепить/заменить (та же
    # проверка владения, что при создании); явный null — отцепить.
    if "playlist_id" in changes:
        new_playlist_id = changes["playlist_id"]
        if new_playlist_id is not None:
            await load_attachable_playlist(session, new_playlist_id, current_admin)
        task.playlist_id = new_playlist_id
    if "kb_item_id" in changes:
        await _assert_kb_item_exists(session, changes["kb_item_id"])
    if "intake_id" in changes:
        await _assert_intake_exists(session, changes["intake_id"])
    if changes.get("required_for_graduation") and task.type != "common":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Only common tasks can be required for the expedition artifact",
        )
    if "plan_ids" in changes and changes["plan_ids"] is not None:
        await _assert_plans_exist(session, changes["plan_ids"])
        await _set_task_plans(session, task.id, changes["plan_ids"])
    for field, value in changes.items():
        if field in _PATCHABLE_FIELDS:
            setattr(task, field, value)

    # media_asset_ids: None — не трогаем; список — заменяем весь набор целиком.
    if "media_asset_ids" in changes and changes["media_asset_ids"] is not None:
        new_ids = list(dict.fromkeys(changes["media_asset_ids"]))
        await session.execute(sa_delete(TaskMedia).where(TaskMedia.task_id == task.id))
        if new_ids:
            found = await session.execute(
                select(MediaAsset.id).where(
                    MediaAsset.id.in_(new_ids),
                    MediaAsset.created_by == current_admin.id,
                )
            )
            if set(found.scalars().all()) != set(new_ids):
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Media asset not found")
            for asset_id in new_ids:
                session.add(TaskMedia(task_id=task.id, media_asset_id=asset_id))

    await session.flush()

    await sync_task_calendar_event(session, task)
    await session.refresh(task)
    if is_published(task):
        await fan_out_task_event(
            session,
            task,
            ws_schemas.task_created_event(task.id, task.type, task.title)
            if was_draft
            else ws_schemas.task_updated_event(task.id),
        )
    return await load_task_out(session, task)


@router.delete("/{task_id}", status_code=204)
async def delete_task(
    task_id: int,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Мягко удалить задачу (deleted_at, п.6) и снять её дедлайн-событие календаря."""
    task = await load_task(session, task_id)
    task.deleted_at = datetime.now(UTC)
    await session.flush()
    await sync_task_calendar_event(session, task)  # deleted → удалит событие
    return Response(status_code=status.HTTP_204_NO_CONTENT)
