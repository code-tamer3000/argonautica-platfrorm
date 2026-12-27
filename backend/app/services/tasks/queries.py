"""Выборки задач и загрузка данных для карточек и треков."""
from datetime import UTC, datetime

from sqlalchemy import ColumnElement, and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.task import Task, TaskAssignment, TaskPair, TaskPairMember, TaskPlan, TaskSubmission
from app.models.user import User
from app.schemas.task import (
    AdminAssignmentOut,
    PairMemberOut,
    PairOut,
    ProgressOut,
    StreamOut,
    TaskListOut,
    TaskOut,
    TaskTrackOut,
    TaskWithStatusOut,
)
from app.services import stream as stream_service
from app.services.graduation import is_graduated
from app.services.media import (
    presign_asset_urls,
    resolve_playlists,
    resolve_submission_attachments,
    resolve_task_attachments,
)
from app.services.tasks import (
    GRADUATE_BACKFILLABLE_STATUSES,
    GRADUATE_VISIBLE_STATUSES,
    _visible_common_where,
    assert_task_visible,
    attention_count,
    compute_progress,
    cross_task_of,
    effective_deadline,
    load_task,
    pair_both_submitted,
    pair_member_ids,
    participant_count,
    published_where,
    required_task_ids_snapshot,
    task_status,
)
from app.services.tasks.presenters import (
    AssignmentCounts,
    cross_task_out,
    task_out,
    task_track_out,
    task_with_status_out,
)
from app.services.users import avatar_url


async def _assignment_counts(
    session: AsyncSession, task_ids: list[int]
) -> dict[int, AssignmentCounts]:
    if not task_ids:
        return {}
    rows = await session.execute(
        select(
            TaskAssignment.task_id,
            func.count(),
            func.count().filter(TaskAssignment.status.in_(("submitted", "returned", "accepted"))),
            func.count().filter(TaskAssignment.status == "accepted"),
            func.count().filter(TaskAssignment.status == "submitted"),
        )
        .where(TaskAssignment.task_id.in_(task_ids))
        .group_by(TaskAssignment.task_id)
    )
    return {
        task_id: AssignmentCounts(total, submitted, accepted, unreviewed)
        for task_id, total, submitted, accepted, unreviewed in rows.all()
    }


async def load_task_out(session: AsyncSession, task: Task) -> TaskOut:
    attachments = (await resolve_task_attachments(session, [task.id])).get(task.id, [])
    playlist = (
        (await resolve_playlists(session, [task.playlist_id])).get(task.playlist_id)
        if task.playlist_id is not None
        else None
    )
    return task_out(
        task, attachments, playlist=playlist, plan_ids=await task_plan_ids(session, task.id)
    )


async def task_plan_ids(session: AsyncSession, task_id: int) -> list[int]:
    rows = await session.execute(
        select(TaskPlan.plan_id).where(TaskPlan.task_id == task_id).order_by(TaskPlan.plan_id)
    )
    return list(rows.scalars().all())


async def _build_pair_out(
    session: AsyncSession, pair: TaskPair, viewer: User, both_submitted: bool
) -> PairOut:
    """Собрать PairOut: участники, их перекрёстные задачи, встреча, права смотрящего."""
    member_ids = await pair_member_ids(session, pair.id)
    members: list[PairMemberOut] = []
    for uid in member_ids:
        ct = await cross_task_of(session, pair.id, uid)
        editable = False
        if ct is not None:
            has_submission = await session.scalar(
                select(func.count())
                .select_from(TaskSubmission)
                .join(TaskAssignment, TaskAssignment.id == TaskSubmission.assignment_id)
                .where(TaskAssignment.task_id == ct.id)
            )
            editable = not has_submission
        members.append(
            PairMemberOut(
                user_id=uid,
                is_meeting_organizer=(uid == pair.meeting_organizer_id),
                cross_task_id=ct.id if ct else None,
                cross_task_editable=editable,
            )
        )
    viewer_uid = viewer.id if viewer.id in member_ids else None
    return PairOut(
        pair_id=pair.id,
        members=members,
        both_submitted=both_submitted,
        meeting_at=pair.meeting_at,
        viewer_user_id=viewer_uid,
        can_manage_meeting=(viewer.id == pair.meeting_organizer_id),
    )


async def _visible_pairs_for(
    session: AsyncSession, task: Task, viewer: User
) -> list[PairOut] | None:
    """Пары парного задания, видимые смотрящему: участник — только свою; админ — все.
    None для обычных (не pair) задач."""
    if task.type != "pair":
        return None
    stmt = select(TaskPair, pair_both_submitted()).where(
        TaskPair.task_id == task.id, TaskPair.deleted_at.is_(None)
    )
    if viewer.role != "admin":
        my_pair_ids = select(TaskPairMember.pair_id).where(
            TaskPairMember.task_id == task.id, TaskPairMember.user_id == viewer.id
        )
        stmt = stmt.where(TaskPair.id.in_(my_pair_ids))
    pairs = (await session.execute(stmt.order_by(TaskPair.id))).all()
    return [await _build_pair_out(session, pair, viewer, submitted) for pair, submitted in pairs]


async def _visible_stream_for(
    session: AsyncSession, task: Task, viewer: User
) -> StreamOut | None:
    """Состояние потока глазами смотрящего. None для задач других типов.

    Едет прямо в ответе задачи (как `pairs`), чтобы экран сетки открывался одним
    запросом. Фильтрация видимости — внутри build_stream_out.
    """
    if task.type != "stream":
        return None
    stream = await stream_service.load_stream(session, task.id)
    return await stream_service.build_stream_out(session, task, stream, viewer)


async def get_task_list(
    session: AsyncSession, viewer: User, intake_id: int | None = None
) -> TaskListOut:
    """Задачи, видимые юзеру: все общие + свои индивидуальные (неудалённые).

    `intake_id` — «текущая экспедиция» админа (ARG-168), для остальных игнорируется:
    оставляет общие задачи потока (или без потока) и не-общие, где есть исполнитель
    из этого потока (или исполнителей нет вовсе).

    Каждая обогащена состоянием юзера (my_status/late/deadline_soon) и агрегатами
    (assignee_count для individual, submitted_count, accepted_count). Порядок:
    сначала с дедлайном (по возрастанию), затем без дедлайна — по created_at desc.
    Плюс прогресс X/Y и счётчик «требует внимания».
    """
    now = datetime.now(UTC)

    # Видимые задачи: админ видит ВСЕ неудалённые (он модератор и автор — иначе
    # созданная им individual-задача, где он не адресат, выпала бы из его списка).
    # Участник: common ∪ (individual, где у него есть назначение).
    # Выпускник: экспедиция пройдена — в разделе остаются задачи, которые он успел
    # сдать, плюс те, что ещё можно доздать (GRADUATE_BACKFILLABLE_STATUSES,
    # ARG-157), плюс обязательные для артефакта задания из снимка required_task_ids
    # (ARG-159) даже без назначения — та же логика, что и в assert_task_visible,
    # иначе гейт на дашборде ссылался бы на задачу, которой нет в самом списке.
    where: list[ColumnElement[bool]] = [Task.deleted_at.is_(None)]
    if viewer.role != "admin":
        if is_graduated(viewer):
            my_submitted = select(TaskAssignment.task_id).where(
                TaskAssignment.user_id == viewer.id,
                TaskAssignment.status.in_(
                    GRADUATE_VISIBLE_STATUSES + GRADUATE_BACKFILLABLE_STATUSES
                ),
            )
            required_ids = await required_task_ids_snapshot(session, viewer)
            where.append(Task.id.in_(my_submitted) | Task.id.in_(required_ids))
        else:
            my_assigned_tasks = select(TaskAssignment.task_id).where(
                TaskAssignment.user_id == viewer.id
            )
            completed_common = exists(
                select(1).where(
                    TaskAssignment.task_id == Task.id,
                    TaskAssignment.user_id == viewer.id,
                    TaskAssignment.status.in_(GRADUATE_VISIBLE_STATUSES),
                )
            )
            # common-задача — с двойным фильтром поток+тариф (ARG-96, через тот же
            # _visible_common_where что и compute_progress/attention_count — не
            # дублируем условие второй раз, иначе Междумирье легко забыть починить
            # в одном месте и не в другом, как уже случилось здесь). Завершённая
            # common остаётся видимой после смены тарифа, но только в своём потоке;
            # явные назначения остальных типов тоже не зависят от потока.
            visible_common = and_(*_visible_common_where(viewer))
            where.append(
                visible_common
                | and_(
                    Task.type.in_(("common", "structure")),
                    or_(Task.intake_id.is_(None), Task.intake_id == viewer.intake_id),
                    completed_common,
                )
                | and_(Task.type.not_in(("common", "structure")), Task.id.in_(my_assigned_tasks))
            )
            # Отложенная публикация (база заданий): запланированная задача не
            # видна не-админу, включая свою individual/pair/stream — common уже
            # закрыт внутри _visible_common_where, здесь добиваем остальные типы.
            where.append(published_where())
    elif intake_id is not None:
        cohort_assignee = exists(
            select(1)
            .select_from(TaskAssignment)
            .join(User, User.id == TaskAssignment.user_id)
            .where(TaskAssignment.task_id == Task.id, User.intake_id == intake_id)
        )
        any_assignee = exists(
            select(1).where(TaskAssignment.task_id == Task.id)
        )
        where.append(
            or_(
                and_(
                    Task.type.in_(("common", "structure")),
                    or_(Task.intake_id.is_(None), Task.intake_id == intake_id),
                ),
                and_(
                    Task.type.not_in(("common", "structure")), or_(cohort_assignee, ~any_assignee)
                ),
            )
        )
    stmt = (
        select(Task)
        .where(*where)
        .order_by(
            Task.deadline_at.is_(None),  # False (есть дедлайн) — раньше
            Task.deadline_at.asc(),
            Task.created_at.desc(),
        )
    )
    tasks = list((await session.execute(stmt)).scalars().all())
    task_ids = [t.id for t in tasks]

    # Назначения текущего юзера по видимым задачам (my_status/late).
    my_assignments: dict[int, TaskAssignment] = {}
    if task_ids:
        rows = await session.execute(
            select(TaskAssignment).where(
                TaskAssignment.task_id.in_(task_ids),
                TaskAssignment.user_id == viewer.id,
            )
        )
        my_assignments = {a.task_id: a for a in rows.scalars().all()}

    assignment_counts = await _assignment_counts(session, task_ids)

    task_attachments = await resolve_task_attachments(session, task_ids) if task_ids else {}
    task_playlist_ids = [t.playlist_id for t in tasks if t.playlist_id is not None]
    task_playlists = await resolve_playlists(session, task_playlist_ids)

    # Тарифы каждой задачи (ARG-96) — батчем, без N+1.
    task_plans: dict[int, list[int]] = {}
    if task_ids:
        plan_rows = await session.execute(
            select(TaskPlan.task_id, TaskPlan.plan_id)
            .where(TaskPlan.task_id.in_(task_ids))
            .order_by(TaskPlan.plan_id)
        )
        for tid, pid in plan_rows.all():
            task_plans.setdefault(tid, []).append(pid)

    # Знаменатель «сдали X из Y» для common — число участников, кому она видна
    # (поток+тариф ARG-96, без наблюдателей); переиспользуем уже забаченные
    # task_plans, чтобы не делать по запросу на задачу.
    participant_counts: dict[int, int] = {
        t.id: await participant_count(session, t, plan_ids=task_plans.get(t.id, []))
        for t in tasks
        if t.type in ("common", "structure")
    }

    # Пары для парных заданий (участник видит свою, админ — все).
    pairs_by_task: dict[int, list[PairOut]] = {}
    for t in tasks:
        if t.type == "pair":
            visible = await _visible_pairs_for(session, t, viewer)
            if visible is not None:
                pairs_by_task[t.id] = visible

    items = [
        task_with_status_out(
            task,
            task_out(
                task,
                task_attachments.get(task.id, []),
                playlist=task_playlists.get(task.playlist_id) if task.playlist_id else None,
                plan_ids=task_plans.get(task.id, []),
            ),
            my_assignments.get(task.id),
            assignment_counts.get(task.id, AssignmentCounts()),
            now=now,
            participant_count=participant_counts.get(task.id, 0),
            pairs=pairs_by_task.get(task.id),
        )
        for task in tasks
    ]

    done, total = await compute_progress(session, viewer)
    attention = await attention_count(session, viewer)
    return TaskListOut(
        items=items,
        progress=ProgressOut(done=done, total=total),
        attention_count=attention,
    )


async def get_task_detail(
    session: AsyncSession, task_id: int, current_user: User
) -> TaskWithStatusOut:
    """Одна задача с состоянием юзера. individual — только адресат/админ (иначе 403)."""
    task = await load_task(session, task_id)
    await assert_task_visible(session, task, current_user)

    now = datetime.now(UTC)
    my = await session.scalar(
        select(TaskAssignment).where(
            TaskAssignment.task_id == task.id,
            TaskAssignment.user_id == current_user.id,
        )
    )
    counts = await _assignment_counts(session, [task.id])
    # Список не загружает состояние stream. Деталь включает его для экрана сетки.
    card = await load_task_out(session, task)
    pairs = await _visible_pairs_for(session, task, current_user)
    stream = await _visible_stream_for(session, task, current_user)
    recipients = (
        0 if task.type in ("individual", "pair", "stream")
        else await participant_count(session, task)
    )
    return task_with_status_out(
        task, card, my, counts.get(task.id, AssignmentCounts()),
        now=now, participant_count=recipients, pairs=pairs, stream=stream,
    )


async def load_task_track(session: AsyncSession, assignment: TaskAssignment) -> TaskTrackOut:
    submissions = list(
        (
            await session.execute(
                select(TaskSubmission)
                .where(TaskSubmission.assignment_id == assignment.id)
                .order_by(TaskSubmission.created_at, TaskSubmission.id)
            )
        )
        .scalars()
        .all()
    )
    attachments = await resolve_submission_attachments(
        session, [s.id for s in submissions]
    )
    return task_track_out(assignment, submissions, attachments)


async def get_task_tracks(
    session: AsyncSession, task_id: int, current_user: User
) -> list[TaskTrackOut]:
    """Треки сдач по задаче.

    common: публично — все треки, где есть ≥1 сдача. individual: admin → все треки
    адресатов; участник → только собственный трек.
    """
    task = await load_task(session, task_id)
    await assert_task_visible(session, task, current_user)

    assignments = list(
        (
            await session.execute(
                select(TaskAssignment).where(TaskAssignment.task_id == task.id)
            )
        )
        .scalars()
        .all()
    )

    if task.type == "structure" and current_user.role != "admin":
        assignments = [a for a in assignments if a.user_id == current_user.id]

    if task.type == "individual" and current_user.role != "admin":
        # Обычно участник видит только свой трек. Исключение: автор перекрёстной
        # задачи (выдал её партнёру) — видит трек партнёра, чтобы её проверить.
        is_cross_author = task.pair_id is not None and task.created_by == current_user.id
        if not is_cross_author:
            assignments = [a for a in assignments if a.user_id == current_user.id]

    tracks = [await load_task_track(session, a) for a in assignments]

    if task.type == "common":
        # Публичны только треки с хотя бы одной сдачей.
        tracks = [t for t in tracks if t.submissions]
    return tracks


async def get_task_assignments(
    session: AsyncSession, task_id: int
) -> list[AdminAssignmentOut]:
    """Админский экран прогресса задачи: строки назначений + число сдач.

    Для common (ARG-133) — ПОЛНЫЙ список тех, кому задача видна (участники по
    потоку+тарифу, `participant_count`'s набор фильтров), включая тех, кто ещё
    не сдавал (строки назначения у них нет — ленивое создание): у таких
    `assignment_id`/`status`/`reviewed_at` = None, submission_count = 0,
    deadline_at = дедлайн задачи как есть (override нечему быть — назначения нет).
    Для individual/pair/stream — только реально назначенные (видимость там уже
    через явное членство).
    """
    task = await load_task(session, task_id)

    sub_count_rows = await session.execute(
        select(TaskAssignment.id, func.count(TaskSubmission.id))
        .outerjoin(TaskSubmission, TaskSubmission.assignment_id == TaskAssignment.id)
        .where(TaskAssignment.task_id == task.id)
        .group_by(TaskAssignment.id)
    )
    sub_counts: dict[int, int] = {aid: count for aid, count in sub_count_rows.all()}

    if task.type not in ("common", "structure"):
        rows = (
            await session.execute(
                select(TaskAssignment).where(TaskAssignment.task_id == task.id)
            )
        ).scalars().all()
        users = {
            u.id: u
            for u in (
                await session.execute(
                    select(User).where(User.id.in_([a.user_id for a in rows]))
                )
            ).scalars().all()
        }
        signed = await presign_asset_urls(
            session, {u.avatar_media_id for u in users.values() if u.avatar_media_id}
        )
        return [
            AdminAssignmentOut(
                assignment_id=a.id,
                user_id=a.user_id,
                display_name=(
                    u.display_name if (u := users.get(a.user_id)) else f"#{a.user_id}"
                ),
                avatar_url=(avatar_url(u, signed) if (u := users.get(a.user_id)) else None),
                status=a.status,
                late=a.late,
                reviewed_at=a.reviewed_at,
                submission_count=sub_counts.get(a.id, 0),
                deadline_at=effective_deadline(task, a),
            )
            for a in sorted(rows, key=lambda a: a.id)
        ]

    now = datetime.now(UTC)
    # common: полный ростер видящих + LEFT JOIN уже созданных назначений.
    plan_ids = await task_plan_ids(session, task.id)
    filters: list[ColumnElement[bool]] = [
        User.role == "participant",
        User.is_observer.is_(False),
    ]
    if task.intake_id is not None:
        filters.append(User.intake_id == task.intake_id)
    if plan_ids:
        filters.append(User.plan_id.in_(plan_ids))
    participants = (
        await session.execute(select(User).where(*filters).order_by(User.display_name))
    ).scalars().all()
    assignments_by_user = {
        a.user_id: a
        for a in (
            await session.execute(
                select(TaskAssignment).where(TaskAssignment.task_id == task.id)
            )
        ).scalars().all()
    }
    signed = await presign_asset_urls(
        session, {u.avatar_media_id for u in participants if u.avatar_media_id}
    )
    return [
        AdminAssignmentOut(
            assignment_id=a.id if a else None,
            user_id=u.id,
            display_name=u.display_name,
            avatar_url=avatar_url(u, signed),
            status=task_status(task.type, task.deadline_at, a.status if a else None, now),
            late=bool(a.late) if a else False,
            reviewed_at=a.reviewed_at if a else None,
            submission_count=sub_counts.get(a.id, 0) if a else 0,
            deadline_at=effective_deadline(task, a),
        )
        for u in participants
        for a in [assignments_by_user.get(u.id)]
    ]



async def load_cross_task_out(session: AsyncSession, task: Task) -> TaskOut:
    attachments = (await resolve_task_attachments(session, [task.id])).get(task.id, [])
    return cross_task_out(task, attachments)
