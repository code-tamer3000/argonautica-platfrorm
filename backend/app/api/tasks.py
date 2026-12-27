"""Задачи (SPEC: раздел «Задачи»): CRUD задач (admin), сдачи, ревью, комментарии.

Задача общая (`common`, видна всем активным участникам) или индивидуальная
(`individual`, адресована конкретным юзерам). Авторизация на КАЖДОМ запросе
(CLAUDE.md п.1, анти-IDOR): видимость задачи/сдачи проверяется на сервере, id от
клиента не доверяем. Мягкое удаление (п.6). Дедлайн синхронизируется с календарём.
Реалтайм — персональный канал user:{id} (publish_user_event), фан-аут по получателям.

Порядок маршрутов важен: литеральные префиксы (`/assignments/...`, `/submissions/...`,
`/comments/...`) объявлены ДО `/{task_id}`, иначе FastAPI перехватил бы их как task_id.
"""
import secrets
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import func, select
from sqlalchemy import delete as sa_delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user, require_admin, require_participant
from app.core.config import settings
from app.db.session import get_session
from app.models.intake import Intake
from app.models.kb import KbItem
from app.models.media import MediaAsset
from app.models.plan import Plan
from app.models.task import (
    Task,
    TaskAssignment,
    TaskComment,
    TaskMedia,
    TaskPair,
    TaskPairMember,
    TaskPlan,
    TaskStream,
    TaskStreamNode,
    TaskStreamNodeMember,
    TaskSubmission,
    TaskSubmissionMedia,
)
from app.models.user import User
from app.schemas.structure import StructureQuestion
from app.schemas.task import (
    AdminAssignmentOut,
    AssignmentDeadlineUpdate,
    CrossTaskCreate,
    CrossTaskUpdate,
    MeetingUpdate,
    ReviewRequest,
    SubmissionCreate,
    SubmissionOut,
    TaskCommentCreate,
    TaskCommentOut,
    TaskCreate,
    TaskListOut,
    TaskOut,
    TaskTrackOut,
    TaskUpdate,
    TaskWithStatusOut,
)
from app.services import stream as stream_service
from app.services.graduation import assert_not_graduated
from app.services.media import (
    load_attachable_playlist,
    presign_asset_urls,
    resolve_submission_attachments,
    resolve_task_attachments,
)
from app.services.notifications import notify_task_comment, notify_task_returned
from app.services.ratelimit import enforce_rate_limit
from app.services.tasks import (
    assert_can_write_or_backfill,
    assert_pair_member,
    assert_task_visible,
    cross_task_of,
    effective_deadline,
    fan_out_task_event,
    get_or_create_assignment,
    is_published,
    late_submissions_count,
    load_pair,
    load_task,
    pair_member_ids,
    partner_id,
    recompute_pair_completion,
    sync_task_calendar_event,
)
from app.services.tasks.queries import (
    get_task_assignments,
    get_task_detail,
    get_task_list,
    get_task_tracks,
    load_task_out,
    load_task_track,
)
from app.services.users import avatar_url
from app.ws import schemas as ws_schemas


# Задачи — активность участника; наблюдателю весь раздел закрыт (в т.ч. чтение).
router = APIRouter(
    prefix="/api/tasks",
    tags=["tasks"],
    dependencies=[Depends(require_participant)],
)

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


# --- admin CRUD ------------------------------------------------------------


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


# --- ревью / комментарии / сдачи по литеральным префиксам ------------------
# (объявлены ДО /{task_id}, чтобы не быть перехваченными как task_id)


@router.post("/assignments/{assignment_id}/review", response_model=TaskTrackOut)
async def review_assignment(
    assignment_id: int,
    body: ReviewRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TaskTrackOut:
    """Ревью сдачи. accept → 'accepted'; return → 'returned' + необязательный
    комментарий на последнюю сдачу. Оба ставят reviewed_at. Фан-аут статуса адресату.

    Оба действия требуют хотя бы одну сдачу (400, если её нет) — принять/вернуть
    нечего, если участник ничего не отправлял.

    Право ревью: админ — всегда; плюс автор перекрёстной задачи (участник, выдавший
    задачу партнёру внутри пары) — по своей задаче. Приёмка/возврат перекрёстной
    задачи пересчитывает завершённость её пары.
    """
    assert_not_graduated(current_user)  # выпускник больше не проверяет чужие сдачи
    assignment = await session.get(TaskAssignment, assignment_id)
    if assignment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Assignment not found")
    task = await load_task(session, assignment.task_id)

    # Авторизация: админ ИЛИ автор перекрёстной задачи (task.created_by внутри пары).
    is_cross_author = task.pair_id is not None and task.created_by == current_user.id
    if current_user.role != "admin" and not is_cross_author:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not allowed to review")

    if task.type == "structure":
        await session.refresh(task, with_for_update=True)
        if body.action != "accept" or not task.deadline_at or datetime.now(UTC) < task.deadline_at:
            raise HTTPException(409, "Структуру можно только принять после дедлайна")

    # И accept, и return требуют хотя бы одну сдачу — принять/вернуть нечего,
    # если участник ничего не сдавал (иначе assignment зависает в 'accepted'
    # без единой submission, как случилось на проде с задачей #73).
    latest = await session.scalar(
        select(TaskSubmission)
        .where(TaskSubmission.assignment_id == assignment_id)
        .order_by(TaskSubmission.id.desc())
        .limit(1)
    )
    if latest is None:
        verb = "accept" if body.action == "accept" else "return"
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"Nothing to {verb}: no submission yet"
        )

    if body.action == "accept":
        assignment.status = "accepted"
    else:
        # return: комментарий на последнюю сдачу этого назначения — необязателен.
        comment = (body.comment or "").strip()
        if comment:
            session.add(
                TaskComment(
                    submission_id=latest.id,
                    author_id=current_user.id,
                    body=comment,
                )
            )
        assignment.status = "returned"
    assignment.reviewed_at = datetime.now(UTC)
    await session.flush()

    if assignment.status == "returned":
        await notify_task_returned(session, assignment.user_id, task.id, task.title)

    # Перекрёстная задача → пересчитать завершённость её пары (закрыть/откатить
    # родительское pair-задание обоих участников).
    if task.pair_id is not None:
        pair = await load_pair(session, task.pair_id)
        await recompute_pair_completion(session, pair)
        await fan_out_task_event(session, task, ws_schemas.task_updated_event(pair.task_id))

    # Статус — адресату назначения (персональный канал).
    from app.ws.pubsub import publish_user_event

    await publish_user_event(
        assignment.user_id,
        ws_schemas.task_submission_status_event(
            task.id, assignment.id, assignment.status
        ),
    )
    return await load_task_track(session, assignment)


@router.get(
    "/submissions/{submission_id}/comments", response_model=list[TaskCommentOut]
)
async def list_submission_comments(
    submission_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[TaskComment]:
    """Комментарии под сдачей (без удалённых), по возрастанию. Видимость = видимость задачи."""
    await _load_visible_submission(session, submission_id, current_user)
    rows = await session.execute(
        select(TaskComment)
        .where(
            TaskComment.submission_id == submission_id,
            TaskComment.deleted_at.is_(None),
        )
        .order_by(TaskComment.created_at, TaskComment.id)
    )
    return list(rows.scalars().all())


@router.post(
    "/submissions/{submission_id}/comments",
    response_model=TaskCommentOut,
    status_code=201,
)
async def create_submission_comment(
    submission_id: int,
    body: TaskCommentCreate,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TaskComment:
    """Комментарий под сдачей. Право = видимость задачи (individual — адресат/админ).

    Выпускник свои УЖЕ СДАННЫЕ задачи комментировать не может (как и раньше); на
    задании, которое ещё доздаёт (ARG-157, `assert_can_write_or_backfill`),
    комментарий разрешён — тот же track, по которому идёт дозадача.
    """
    await enforce_rate_limit(
        f"rl:send:{current_user.id}", settings.rate_limit_send_per_minute
    )
    _, assignment, task = await _load_visible_submission(session, submission_id, current_user)
    assert_can_write_or_backfill(current_user, assignment)

    comment = TaskComment(
        submission_id=submission_id,
        author_id=current_user.id,
        body=body.body,
    )
    session.add(comment)
    await session.flush()
    await session.refresh(comment)

    if current_user.role == "admin" and current_user.id != assignment.user_id:
        await notify_task_comment(session, assignment.user_id, task.id, task.title)

    await fan_out_task_event(
        session,
        task,
        ws_schemas.task_comment_new_event(task.id, submission_id, comment.id),
    )
    return comment


@router.delete("/comments/{comment_id}", status_code=204)
async def delete_comment(
    comment_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Мягко удалить комментарий: автор или admin (п.6). 404, если нет/уже удалён."""
    comment = await session.get(TaskComment, comment_id)
    if comment is None or comment.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Comment not found")
    if comment.author_id != current_user.id and current_user.role != "admin":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not allowed")

    comment.deleted_at = datetime.now(UTC)
    await session.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# --- пары (взаимное обучение) ----------------------------------------------
# (литеральный префикс /pairs/... объявлен ДО /{task_id})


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


# --- список / деталь / сдачи задачи ----------------------------------------


@router.get("", response_model=TaskListOut)
async def list_tasks(
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    intake_id: Annotated[int | None, Query()] = None,
) -> TaskListOut:
    return await get_task_list(session, current_user, intake_id)


@router.get("/{task_id}", response_model=TaskWithStatusOut)
async def get_task(
    task_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TaskWithStatusOut:
    return await get_task_detail(session, task_id, current_user)


@router.get("/{task_id}/submissions", response_model=list[TaskTrackOut])
async def list_task_submissions(
    task_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[TaskTrackOut]:
    return await get_task_tracks(session, task_id, current_user)


@router.post("/{task_id}/submissions", response_model=SubmissionOut, status_code=201)
async def create_submission(
    task_id: int,
    body: SubmissionCreate,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SubmissionOut:
    """Сдать задачу: текст и/или свои вложения. Ставит назначение в 'submitted',
    late=True если дедлайн прошёл и это первая сдача трека. Фан-аут submission.new.

    Выпускник (`graduated_at`) обычно больше не сдаёт — исключение: задание,
    которое на момент выпуска осталось 'assigned'/'returned', можно доздать
    один раз (ARG-157, `assert_can_write_or_backfill`).
    """
    await enforce_rate_limit(
        f"rl:send:{current_user.id}", settings.rate_limit_send_per_minute
    )
    task = await load_task(session, task_id)
    await assert_task_visible(session, task, current_user)
    if task.type == "structure":
        raise HTTPException(400, "Заполните форму записи")
    assignment = await get_or_create_assignment(session, task, current_user)
    assert_can_write_or_backfill(current_user, assignment)

    if body.attachment_ids:
        # Прикрепить можно только свои ассеты (нельзя подставить чужой id — IDOR).
        found = await session.execute(
            select(MediaAsset.id).where(
                MediaAsset.id.in_(body.attachment_ids),
                MediaAsset.created_by == current_user.id,
            )
        )
        if set(found.scalars().all()) != set(body.attachment_ids):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Attachment not found")

    # Первая ли это сдача трека — определяем ДО вставки новой.
    is_first = (
        await session.scalar(
            select(func.count())
            .select_from(TaskSubmission)
            .where(TaskSubmission.assignment_id == assignment.id)
        )
    ) == 0

    submission = TaskSubmission(assignment_id=assignment.id, body=body.body)
    session.add(submission)
    await session.flush()

    for aid in dict.fromkeys(body.attachment_ids):
        session.add(
            TaskSubmissionMedia(submission_id=submission.id, media_asset_id=aid)
        )

    assignment.status = "submitted"
    deadline = effective_deadline(task, assignment)
    if is_first and deadline is not None and datetime.now(UTC) > deadline:
        assignment.late = True
    if task.sets_display_name and body.body and body.body.strip():
        current_user.display_name = body.body.strip()
    await session.flush()
    await session.refresh(submission)

    await fan_out_task_event(
        session,
        task,
        ws_schemas.task_submission_new_event(
            task.id, assignment.id, submission.id, current_user.id
        ),
    )
    attachments = (
        await resolve_submission_attachments(session, [submission.id])
    ).get(submission.id, [])
    late_count = (
        await late_submissions_count(session, current_user) if assignment.late else 0
    )
    return SubmissionOut(
        id=submission.id,
        assignment_id=assignment.id,
        user_id=current_user.id,
        body=submission.body,
        created_at=submission.created_at,
        attachments=attachments,
        late=assignment.late,
        late_submissions_count=late_count,
    )


@router.get("/{task_id}/assignments", response_model=list[AdminAssignmentOut])
async def list_task_assignments(
    task_id: int,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[AdminAssignmentOut]:
    return await get_task_assignments(session, task_id)


@router.patch("/{task_id}/assignments/{user_id}/deadline", response_model=AdminAssignmentOut)
async def update_assignment_deadline(
    task_id: int,
    user_id: int,
    body: AssignmentDeadlineUpdate,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AdminAssignmentOut:
    """Продлить (или снять override) дедлайн ОДНОМУ участнику общей задачи, не
    трогая дедлайн остальных (ARG-133). Только для `type='common'` — у
    individual/pair/stream дедлайн уже осмысленно один через саму задачу.

    Если у участника ещё нет строки назначения (не сдавал) — создаём её здесь
    же (лениво, как get_or_create_assignment), иначе продлевать было бы нечему.
    """
    task = await load_task(session, task_id)
    if task.type != "common":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Персональный дедлайн доступен только для общих задач",
        )
    target = await session.get(User, user_id)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Пользователь не найден")

    assignment = await get_or_create_assignment(session, task, target)
    assignment.deadline_at = body.deadline_at
    await session.flush()

    submission_count = (
        await session.scalar(
            select(func.count())
            .select_from(TaskSubmission)
            .where(TaskSubmission.assignment_id == assignment.id)
        )
    ) or 0
    signed = await presign_asset_urls(
        session, {target.avatar_media_id} if target.avatar_media_id else set()
    )
    return AdminAssignmentOut(
        assignment_id=assignment.id,
        user_id=target.id,
        display_name=target.display_name,
        avatar_url=avatar_url(target, signed),
        status=assignment.status,
        late=assignment.late,
        reviewed_at=assignment.reviewed_at,
        submission_count=submission_count,
        deadline_at=effective_deadline(task, assignment),
    )


# --- внутренние хелперы -----------------------------------------------------


async def _load_visible_submission(
    session: AsyncSession, submission_id: int, user: User
) -> tuple[TaskSubmission, TaskAssignment, Task]:
    """Загрузить сдачу, её назначение и задачу, проверив видимость задачи для юзера
    (анти-IDOR)."""
    submission = await session.get(TaskSubmission, submission_id)
    if submission is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Submission not found")
    assignment = await session.get(TaskAssignment, submission.assignment_id)
    if assignment is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Submission not found")
    task = await load_task(session, assignment.task_id)
    await assert_task_visible(session, task, user)
    return submission, assignment, task
