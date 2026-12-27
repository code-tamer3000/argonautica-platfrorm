from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import delete as sa_delete
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user, require_admin
from app.api.tasks.crud import _assert_users_exist
from app.db.session import get_session
from app.models.media import MediaAsset
from app.models.task import Task, TaskAssignment, TaskMedia, TaskPairMember, TaskSubmission
from app.models.user import User
from app.schemas.task import CrossTaskCreate, CrossTaskUpdate, MeetingUpdate, TaskOut
from app.services.media import resolve_task_attachments
from app.services.tasks import (
    assert_pair_member,
    cross_task_of,
    fan_out_task_event,
    load_pair,
    load_task,
    pair_member_ids,
    partner_id,
    sync_task_calendar_event,
)
from app.ws import schemas as ws_schemas

router = APIRouter()


async def _link_task_media(
    session: AsyncSession, task_id: int, media_ids: list[int], owner_id: int
) -> None:
    """Привязать медиа-ассеты (владелец owner_id) к задаче как медиа условия.

    Ассеты должны существовать и принадлежать owner_id (иначе 404 — анти-IDOR).
    Полностью заменяет набор TaskMedia у задачи.
    """
    ids = list(dict.fromkeys(media_ids))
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


@router.patch("/{task_id}/pairs/{pair_id}", status_code=204)
async def replace_pair_member(
    task_id: int,
    pair_id: int,
    body: dict[str, int],
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Заменить участника пары: `{old_user_id, new_user_id}`. Разрешено ТОЛЬКО пока
    внутри пары ещё ничего не выдано (нет перекрёстных задач), иначе 409.
    """
    task = await load_task(session, task_id)
    pair = await load_pair(session, pair_id)
    if pair.task_id != task.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pair not found")

    old_id = body.get("old_user_id")
    new_id = body.get("new_user_id")
    if old_id is None or new_id is None:
        raise HTTPException(422, "old_user_id and new_user_id are required")

    # Внутри пары уже что-то выдано? Тогда замена запрещена.
    existing_cross = await session.scalar(
        select(func.count())
        .select_from(Task)
        .where(Task.pair_id == pair.id, Task.deleted_at.is_(None))
    )
    if existing_cross:
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Cannot replace: tasks already exchanged"
        )

    member = await session.scalar(
        select(TaskPairMember).where(
            TaskPairMember.pair_id == pair.id, TaskPairMember.user_id == old_id
        )
    )
    if member is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pair member not found")
    await _assert_users_exist(session, [new_id])
    # new_id не должен уже быть в паре этого задания (UNIQUE поймает, но дадим 409).
    clash = await session.scalar(
        select(TaskPairMember.id).where(
            TaskPairMember.task_id == task.id, TaskPairMember.user_id == new_id
        )
    )
    if clash is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "User already in a pair")

    member.user_id = new_id
    if pair.meeting_organizer_id == old_id:
        pair.meeting_organizer_id = new_id
    # Перекинуть назначение родительского pair-задания на нового участника.
    old_assignment = await session.scalar(
        select(TaskAssignment).where(
            TaskAssignment.task_id == task.id, TaskAssignment.user_id == old_id
        )
    )
    if old_assignment is not None:
        old_assignment.user_id = new_id
    await session.flush()
    await fan_out_task_event(session, task, ws_schemas.task_updated_event(task.id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/{task_id}/pairs/{pair_id}", status_code=204)
async def delete_pair(
    task_id: int,
    pair_id: int,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Расформировать пару (мягко). Скрывает перекрёстные задачи пары и снимает их
    дедлайн-события; родительские назначения обоих участников удаляются. Скрытое
    админское действие.
    """
    task = await load_task(session, task_id)
    pair = await load_pair(session, pair_id)
    if pair.task_id != task.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pair not found")

    member_ids = await pair_member_ids(session, pair.id)
    now = datetime.now(UTC)
    pair.deleted_at = now

    # Мягко удалить перекрёстные задачи пары + снять их дедлайн-события.
    cross_tasks = list(
        (
            await session.execute(
                select(Task).where(Task.pair_id == pair.id, Task.deleted_at.is_(None))
            )
        )
        .scalars()
        .all()
    )
    for ct in cross_tasks:
        ct.deleted_at = now
        await sync_task_calendar_event(session, ct)

    # Родительские назначения участников этой пары больше не нужны.
    await session.execute(
        sa_delete(TaskAssignment).where(
            TaskAssignment.task_id == task.id,
            TaskAssignment.user_id.in_(member_ids),
        )
    )
    await session.flush()
    await fan_out_task_event(session, task, ws_schemas.task_updated_event(task.id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.patch("/{task_id}/pairs/{pair_id}/meeting", status_code=204)
async def update_meeting(
    task_id: int,
    pair_id: int,
    body: MeetingUpdate,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Назначить/перенести/отменить встречу пары. Только организатор встречи (иначе
    403). Информационное поле — уведомления не шлём (люди общаются вне системы).
    """
    task = await load_task(session, task_id)
    pair = await load_pair(session, pair_id)
    if pair.task_id != task.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pair not found")
    if current_user.role != "admin" and current_user.id != pair.meeting_organizer_id:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Only the meeting organizer may manage it"
        )
    pair.meeting_at = body.meeting_at
    await session.flush()
    await fan_out_task_event(session, task, ws_schemas.task_updated_event(task.id))
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/{task_id}/pairs/{pair_id}/cross-task", response_model=TaskOut, status_code=201
)
async def create_cross_task(
    task_id: int,
    pair_id: int,
    body: CrossTaskCreate,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TaskOut:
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
    attachments = (await resolve_task_attachments(session, [cross.id])).get(cross.id, [])
    return TaskOut(
        id=cross.id,
        type=cross.type,
        title=cross.title,
        body=cross.body,
        kb_item_id=cross.kb_item_id,
        pair_id=cross.pair_id,
        deadline_at=cross.deadline_at,
        created_by=cross.created_by,
        created_at=cross.created_at,
        attachments=attachments,
    )


@router.patch(
    "/{task_id}/pairs/{pair_id}/cross-task/{cross_task_id}", response_model=TaskOut
)
async def update_cross_task(
    task_id: int,
    pair_id: int,
    cross_task_id: int,
    body: CrossTaskUpdate,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TaskOut:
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
    for field in ("title", "body", "deadline_at"):
        if field in changes:
            setattr(cross, field, changes[field])
    if "media_asset_ids" in changes and changes["media_asset_ids"] is not None:
        await _link_task_media(
            session, cross.id, changes["media_asset_ids"], current_user.id
        )
    await session.flush()
    await sync_task_calendar_event(session, cross)
    await session.refresh(cross)
    await fan_out_task_event(session, cross, ws_schemas.task_updated_event(cross.id))
    attachments = (await resolve_task_attachments(session, [cross.id])).get(cross.id, [])
    return TaskOut(
        id=cross.id,
        type=cross.type,
        title=cross.title,
        body=cross.body,
        kb_item_id=cross.kb_item_id,
        pair_id=cross.pair_id,
        deadline_at=cross.deadline_at,
        created_by=cross.created_by,
        created_at=cross.created_at,
        attachments=attachments,
    )
