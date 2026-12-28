"""Операции создания, изменения и удаления задач."""
import secrets
from dataclasses import dataclass, field
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import delete as sa_delete
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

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
    TaskSubmission,
)
from app.models.user import User
from app.schemas.structure import StructureQuestion
from app.schemas.task import CrossTaskCreate, CrossTaskUpdate, TaskCreate, TaskUpdate
from app.services import stream as stream_service
from app.services.media import load_attachable_playlist
from app.services.tasks import (
    assert_pair_member,
    cross_task_of,
    fan_out_task_event,
    is_published,
    load_pair,
    load_task,
    partner_id,
    sync_task_calendar_event,
)
from app.services.tasks.assignments import assert_assignees_exist
from app.ws import schemas as ws_schemas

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


@dataclass
class _TaskParticipants:
    assignees: list[int] = field(default_factory=list)
    pairs: list[list[int]] = field(default_factory=list)
    stream_ids: list[int] = field(default_factory=list)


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


async def _validate_new_task(
    session: AsyncSession, body: TaskCreate, current_admin: User
) -> _TaskParticipants:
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

    if body.type == "individual":
        assignee_ids = list(dict.fromkeys(body.assignee_ids))
        if not assignee_ids:
            raise HTTPException(422, "Individual task requires at least one assignee")
        await assert_assignees_exist(session, assignee_ids)
        return _TaskParticipants(assignees=assignee_ids)
    if body.type == "pair":
        if not body.pairs:
            raise HTTPException(422, "Pair task requires at least one pair")
        pairs = [p.user_ids for p in body.pairs]
        member_ids = [uid for pair in pairs for uid in pair]
        if len(set(member_ids)) != len(member_ids):
            # Один человек — максимум в одной паре задания (см. uq_task_pair_member).
            raise HTTPException(422, "A user may appear in only one pair")
        await assert_assignees_exist(session, member_ids)
        return _TaskParticipants(pairs=pairs)
    if body.type == "stream":
        stream_ids = list(dict.fromkeys(body.participant_ids))
        if len(stream_ids) < stream_service.MIN_PARTICIPANTS:
            raise HTTPException(422, "Stream task requires at least two participants")
        await assert_assignees_exist(session, stream_ids)
        return _TaskParticipants(stream_ids=stream_ids)
    return _TaskParticipants()


async def _setup_participants(
    session: AsyncSession, task: Task, participants: _TaskParticipants
) -> None:
    for uid in participants.assignees:
        session.add(TaskAssignment(task_id=task.id, user_id=uid))

    # Пары: task_pairs + members (случайный организатор встречи) + назначение
    # родительского pair-задания каждому участнику (для статуса «выполнено/нет»).
    for user_ids in participants.pairs:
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

    if participants.stream_ids:
        await _setup_stream(session, task, participants.stream_ids)


async def _setup_stream(session: AsyncSession, task: Task, stream_user_ids: list[int]) -> None:
    # Поток: сетку строит сервер (build_bracket), членство денормализуем на все
    # раунды, каждому участнику — назначение родительской задачи (бейдж/прогресс).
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


async def _link_task_media(
    session: AsyncSession,
    task_id: int,
    media_ids: list[int],
    owner_id: int,
    *,
    replace_existing: bool = True,
) -> None:
    """Привязать медиа-ассеты (владелец owner_id) к задаче как медиа условия.

    Ассеты должны существовать и принадлежать owner_id (иначе 404 — анти-IDOR).
    При обновлении полностью заменяет прежний набор TaskMedia.
    """
    ids = list(dict.fromkeys(media_ids))
    if replace_existing:
        await session.execute(sa_delete(TaskMedia).where(TaskMedia.task_id == task_id))
    if not ids:
        return
    found = await session.execute(
        select(MediaAsset.id).where(
            MediaAsset.id.in_(ids), MediaAsset.created_by == owner_id
        )
    )
    if set(found.scalars().all()) != set(ids):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Media asset not found")
    for asset_id in ids:
        session.add(TaskMedia(task_id=task_id, media_asset_id=asset_id))


async def create_task(
    session: AsyncSession, body: TaskCreate, current_admin: User
) -> Task:
    """Создать задачу. individual требует ≥1 существующего адресата (иначе 422).

    Для individual создаём строки назначений сразу; для common — лениво при сдаче.
    Дедлайн (если задан) синхронизируется с событием календаря. Фан-аут task.created.
    """
    participants = await _validate_new_task(session, body, current_admin)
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

    await _setup_participants(session, task, participants)
    await _link_task_media(
        session, task.id, body.media_asset_ids, current_admin.id, replace_existing=False
    )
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
    return task


async def update_task(
    session: AsyncSession, task_id: int, body: TaskUpdate, current_admin: User
) -> Task:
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
    for name, value in changes.items():
        if name in _PATCHABLE_FIELDS:
            setattr(task, name, value)

    # media_asset_ids: None — не трогаем; список — заменяем весь набор целиком.
    if "media_asset_ids" in changes and changes["media_asset_ids"] is not None:
        await _link_task_media(session, task.id, changes["media_asset_ids"], current_admin.id)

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
    return task


async def delete_task(session: AsyncSession, task_id: int) -> None:
    """Мягко удалить задачу (deleted_at, п.6) и снять её дедлайн-событие календаря."""
    task = await load_task(session, task_id)
    task.deleted_at = datetime.now(UTC)
    await session.flush()
    await sync_task_calendar_event(session, task)  # deleted → удалит событие


async def create_cross_task(
    session: AsyncSession, task_id: int, pair_id: int, body: CrossTaskCreate, current_user: User
) -> Task:
    """Выдать задачу партнёру. Получатель предопределён (второй участник пары).
    Ровно одна на выдающего (повтор → 409). Создаёт individual-задачу (автор —
    участник) с назначением на партнёра и связью pair_id.
    """
    task = await load_task(session, task_id)
    pair = await load_pair(session, pair_id)
    if pair.task_id != task.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pair not found")
    await assert_pair_member(session, pair, current_user)

    recipient_id = await partner_id(session, pair, current_user.id)
    if recipient_id is None:
        # Админ-неучастник не может выдавать задачу за участника.
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not a member of this pair")

    if await cross_task_of(session, pair.id, current_user.id) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Task already given")

    cross = Task(
        type="individual",
        title=body.title,
        body=body.body,
        deadline_at=body.deadline_at,
        created_by=current_user.id,
        pair_id=pair.id,
    )
    session.add(cross)
    await session.flush()
    session.add(TaskAssignment(task_id=cross.id, user_id=recipient_id))
    await _link_task_media(session, cross.id, body.media_asset_ids, current_user.id)
    await session.flush()

    if cross.deadline_at is not None:
        await sync_task_calendar_event(session, cross)
    await session.refresh(cross)
    await fan_out_task_event(
        session, cross, ws_schemas.task_created_event(cross.id, cross.type, cross.title)
    )
    return cross


async def update_cross_task(
    session: AsyncSession,
    task_id: int,
    pair_id: int,
    cross_task_id: int,
    body: CrossTaskUpdate,
    current_user: User,
) -> Task:
    """Править выданную перекрёстную задачу — только её автор и только пока нет сдач
    (иначе 409). Дедлайн ресинкается с календарём.
    """
    pair = await load_pair(session, pair_id)
    cross = await load_task(session, cross_task_id)
    if cross.pair_id != pair.id or pair.task_id != task_id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Task not found")
    if cross.created_by != current_user.id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Only the author may edit")

    # Есть ли уже сдачи? Тогда правка запрещена.
    has_submission = await session.scalar(
        select(func.count())
        .select_from(TaskSubmission)
        .join(TaskAssignment, TaskAssignment.id == TaskSubmission.assignment_id)
        .where(TaskAssignment.task_id == cross.id)
    )
    if has_submission:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Cannot edit: submission already exists"
        )

    changes = body.model_dump(exclude_unset=True)
    for name in ("title", "body", "deadline_at"):
        if name in changes:
            setattr(cross, name, changes[name])
    if "media_asset_ids" in changes and changes["media_asset_ids"] is not None:
        await _link_task_media(
            session, cross.id, changes["media_asset_ids"], current_user.id
        )
    await session.flush()
    await sync_task_calendar_event(session, cross)
    await session.refresh(cross)
    await fan_out_task_event(session, cross, ws_schemas.task_updated_event(cross.id))
    return cross
