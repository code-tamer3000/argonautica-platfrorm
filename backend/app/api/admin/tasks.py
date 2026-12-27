"""Административные маршруты для раздела tasks."""
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy import ColumnElement, and_, case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import require_admin
from app.db.session import get_session
from app.models.plan import Plan
from app.models.task import Task, TaskAssignment, TaskPlan, TaskSubmission
from app.models.user import User
from app.schemas.task import (
    RepublishRequest,
    ReviewQueueItemOut,
    TaskLibraryItemOut,
    TaskLibraryListOut,
    TaskOut,
)
from app.services.media import presign_asset_urls, resolve_playlists, resolve_task_attachments
from app.services.tasks import family_published_intake_ids, participant_count, published_where
from app.services.tasks.library import republish_task as republish_library_task
from app.services.tasks.queries import load_task_out
from app.services.users import avatar_url

router = APIRouter(prefix="/api/admin")


@router.get("/review-queue", response_model=list[ReviewQueueItemOut])
async def review_queue(
    session: Annotated[AsyncSession, Depends(get_session)],
    intake_id: Annotated[int | None, Query()] = None,
) -> list[ReviewQueueItemOut]:
    """Все сдачи в статусе 'submitted' по ВСЕМ задачам сразу (ARG-134) — один
    экран вместо обхода карточек задач по очереди. `submitted_at` — момент
    последней сдачи трека (той, что и поставила статус 'submitted'), сортировка
    по нему по возрастанию (старые ожидающие — первыми). `intake_id` («текущая
    экспедиция», ARG-168) оставляет только сдачи участников этого потока.
    """
    latest_submission_at = (
        select(func.max(TaskSubmission.created_at))
        .where(TaskSubmission.assignment_id == TaskAssignment.id)
        .correlate(TaskAssignment)
        .scalar_subquery()
    )
    ready_at = case((Task.type == "structure", Task.deadline_at), else_=latest_submission_at)
    stmt = (
        select(
            TaskAssignment,
            Task.id,
            Task.title,
            Task.type,
            User,
            Plan.id,
            Plan.name,
            ready_at.label("submitted_at"),
        )
        .join(Task, Task.id == TaskAssignment.task_id)
        .join(User, User.id == TaskAssignment.user_id)
        .outerjoin(Plan, Plan.id == User.plan_id)
        .where(TaskAssignment.status == "submitted", Task.deleted_at.is_(None))
        .where(or_(Task.type != "structure", and_(Task.deadline_at <= func.now(),
                                                 published_where())))
        .order_by(ready_at.asc())
    )
    if intake_id is not None:
        stmt = stmt.where(User.intake_id == intake_id)
    rows = (await session.execute(stmt)).tuples().all()

    signed = await presign_asset_urls(
        session,
        {u.avatar_media_id for _a, _tid, _tt, _ty, u, _pid, _pn, _s in rows if u.avatar_media_id},
    )
    return [
        ReviewQueueItemOut(
            assignment_id=a.id,
            task_id=task_id,
            task_title=task_title,
            task_type=task_type,
            user_id=u.id,
            display_name=u.display_name,
            avatar_url=avatar_url(u, signed),
            submitted_at=submitted_at,
            late=a.late,
            plan_id=plan_id,
            plan_name=plan_name,
        )
        for a, task_id, task_title, task_type, u, plan_id, plan_name, submitted_at in rows
    ]


@router.get("/tasks", response_model=TaskLibraryListOut)
async def list_task_library(
    session: Annotated[AsyncSession, Depends(get_session)],
    intake_id: Annotated[
        str | None,
        Query(description="ID потока, 'null' — только кросс-потоковые, не передан — все"),
    ] = None,
    type: Annotated[str | None, Query()] = None,
    q: Annotated[str | None, Query()] = None,
    state: Annotated[Literal["published", "scheduled", "draft", "all"], Query()] = "all",
) -> TaskLibraryListOut:
    """База заданий (админский хаб): все неудалённые задачи всех потоков, кроме
    перекрёстных задач парного обучения (`pair_id IS NOT NULL` — те участники
    выдают друг другу, в общую базу им не место). Отсюда задачу «переиздают»
    (клонируют) на другой поток — POST /api/admin/tasks/{id}/republish.
    """
    where: list[ColumnElement[bool]] = [Task.deleted_at.is_(None), Task.pair_id.is_(None)]
    if intake_id == "null":
        where.append(Task.intake_id.is_(None))
    elif intake_id is not None:
        where.append(Task.intake_id == int(intake_id))
    if type is not None:
        where.append(Task.type == type)
    if q:
        where.append(Task.title.ilike(f"%{q}%"))
    if state == "published":
        where.append(published_where())
    elif state == "scheduled":
        # «Запланировано» — именно отложенная публикация по дате, без черновиков:
        # у черновика даты может не быть вовсе, и смешивать их в одном фильтре
        # значит потерять и то и другое.
        where.append(and_(~published_where(), Task.is_draft.is_(False)))
    elif state == "draft":
        where.append(Task.is_draft.is_(True))

    tasks = list(
        (
            await session.execute(
                select(Task).where(*where).order_by(Task.created_at.desc())
            )
        )
        .scalars()
        .all()
    )
    task_ids = [t.id for t in tasks]

    task_plans: dict[int, list[int]] = {}
    if task_ids:
        plan_rows = await session.execute(
            select(TaskPlan.task_id, TaskPlan.plan_id)
            .where(TaskPlan.task_id.in_(task_ids))
            .order_by(TaskPlan.plan_id)
        )
        for tid, pid in plan_rows.all():
            task_plans.setdefault(tid, []).append(pid)

    assignee_counts: dict[int, int] = {}
    submitted_counts: dict[int, int] = {}
    if task_ids:
        agg = await session.execute(
            select(
                TaskAssignment.task_id,
                func.count(),
                func.count().filter(
                    TaskAssignment.status.in_(("submitted", "returned", "accepted"))
                ),
            )
            .where(TaskAssignment.task_id.in_(task_ids))
            .group_by(TaskAssignment.task_id)
        )
        for tid, total, submitted in agg.all():
            assignee_counts[tid] = total
            submitted_counts[tid] = submitted

    root_ids = {t.source_task_id or t.id for t in tasks}
    published_intakes = await family_published_intake_ids(session, list(root_ids))
    task_attachments = await resolve_task_attachments(session, task_ids) if task_ids else {}
    # Плейлисты резолвим пачкой — форма редактирования задачи инициализируется
    # этим объектом (без него прикреплённый плейлист исчезал из формы).
    task_playlists = await resolve_playlists(
        session, [t.playlist_id for t in tasks if t.playlist_id is not None]
    )

    items = []
    for t in tasks:
        total_recipients = (
            assignee_counts.get(t.id, 0)
            if t.type in ("individual", "pair", "stream")
            else await participant_count(session, t, plan_ids=task_plans.get(t.id, []))
        )
        root = t.source_task_id or t.id
        items.append(
            TaskLibraryItemOut(
                id=t.id,
                type=t.type,
                questions=t.questions,
                title=t.title,
                body=t.body,
                kb_item_id=t.kb_item_id,
                attachments=task_attachments.get(t.id, []),
                playlist=task_playlists.get(t.playlist_id) if t.playlist_id else None,
                intake_id=t.intake_id,
                plan_ids=task_plans.get(t.id, []),
                deadline_at=t.deadline_at,
                publish_at=t.publish_at,
                is_draft=t.is_draft,
                created_at=t.created_at,
                created_by=t.created_by,
                submitted_count=submitted_counts.get(t.id, 0),
                total_recipients=total_recipients,
                source_task_id=t.source_task_id,
                published_intake_ids=published_intakes.get(root, []),
                required_for_graduation=t.required_for_graduation,
            )
        )
    return TaskLibraryListOut(items=items)


@router.post("/tasks/{task_id}/republish", response_model=TaskOut, status_code=201)
async def republish_task(
    task_id: int,
    body: RepublishRequest,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TaskOut:
    """Переиздать задачу («База заданий»): клон без сдач для другого потока.

    Всегда создаёт `common`-задачу — переиздание не переносит конкретных
    адресатов прошлого потока (individual/pair/stream переиздаются только
    вручную через обычное «Создать», подбором новых участников). Источник —
    `pair`/`stream`, либо перекрёстная задача (`pair_id` не NULL) — 400: их
    сетка/пары строятся от конкретных выбранных людей, клонировать нечего.
    409, если семейство этой задачи уже переиздано на целевой поток.
    """
    clone = await republish_library_task(session, task_id, body, created_by=current_admin.id)
    return await load_task_out(session, clone)
