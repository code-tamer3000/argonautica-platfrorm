"""Бизнес-логика раздела «Задачи»: видимость, ленивые назначения, прогресс,
синхронизация дедлайн-событий календаря, фан-аут WS.

Авторизация на КАЖДОМ запросе (CLAUDE.md п.1, анти-IDOR): видимость задачи и её
сдач всегда проверяется на сервере, id от клиента не доверяем. Общая задача видна
любому активному участнику; индивидуальная — только адресатам и админу. Назначения
общих задач создаём лениво (как ленивое членство в каналах, п.3).
"""
import logging
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, status
from sqlalchemy import ColumnElement, and_, case, func, or_, select
from sqlalchemy import delete as sa_delete
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from app.models.calendar import CalendarEvent, CalendarEventPlan
from app.models.survey import SurveyResponse
from app.models.task import (
    Task,
    TaskAssignment,
    TaskMedia,
    TaskPair,
    TaskPairMember,
    TaskPlan,
    TaskStreamNodeMember,
    TaskSubmission,
)
from app.models.user import User
from app.schemas.expedition import ArtifactGateOut, PendingGraduationTaskOut
from app.services import stream as stream_service
from app.services.graduation import GRADUATED_MESSAGE, is_graduated
from app.services.visibility import intake_visible, plan_visibility_clause, plan_visible
from app.ws.pubsub import publish_user_event

logger = logging.getLogger(__name__)

# Что остаётся в разделе «Задачи» у выпускника (`graduated_at`) без права дозадачи:
# то, что он успел сдать.
GRADUATE_VISIBLE_STATUSES = ("submitted", "accepted")

# Задания, которые выпускник не успел сдать (или которые вернули на доработку) —
# остаются видимыми и доступными для сдачи/комментария бессрочно (ARG-157:
# «доздать» задание после экспедиции). Задача, которую участник вообще не открывал
# до выпуска (нет строки task_assignments), доступной не становится — только уже
# назначенные.
GRADUATE_BACKFILLABLE_STATUSES = ("assigned", "returned")


def _effective_plan_id(user: User) -> int | None:
    """Тариф для проверки видимости common-задачи. В Междумирье (см.
    services/limbo.py) — эффективно «как будто ещё держит прошлый тариф»:
    задачи прошлого тарифа не закрываются раньше 5-дневного срока, отдельно от
    live-проверки для всего остального (та по-прежнему смотрит на текущий
    `user.plan_id` — Междумирье касается только задач)."""
    if user.limbo_deadline_at is not None:
        return user.limbo_previous_plan_id
    return user.plan_id


def task_participant_plan_clause(plan_ids: Sequence[int]) -> ColumnElement[bool]:
    """Тариф участников ростера/счётчиков, как в `_effective_plan_id`.

    Междумирье действует, пока его не разрешил обычный запрос участника:
    здесь не проверяем срок и не меняем состояние пользователя.
    """
    return case(
        (User.limbo_deadline_at.is_not(None), User.limbo_previous_plan_id),
        else_=User.plan_id,
    ).in_(plan_ids)


def published_where(now: datetime | None = None) -> ColumnElement[bool]:
    """WHERE «задача уже опубликована» (база заданий, отложенная публикация).

    Черновик (`is_draft`) не опубликован никогда, независимо от даты.
    NULL `publish_at` — опубликована сразу (все исторические строки). Иначе
    видна не-админу только когда `now() >= publish_at` — считается лениво на
    каждом чтении, без планировщика (в проекте его нет принципиально, см.
    services/limbo.py). Не применяется к админу — тот видит запланированные
    задачи всегда, с отдельной пометкой в хабе.
    """
    now = now or datetime.now(UTC)
    return and_(
        Task.is_draft.is_(False),
        or_(Task.publish_at.is_(None), Task.publish_at <= now),
    )


def is_published(task: Task, now: datetime | None = None) -> bool:
    """Скалярный эквивалент published_where для уже загруженного объекта Task."""
    if task.is_draft:
        return False
    if task.publish_at is None:
        return True
    return task.publish_at <= (now or datetime.now(UTC))


def _visible_common_where(user: User) -> tuple[ColumnElement[bool], ...]:
    """Условия WHERE «common-задача видна юзеру по потоку+тарифу» (ARG-96).

    Общий кусок для compute_progress/attention_count — считать личный прогресс и
    бейдж по задачам чужого потока/тарифа было бы неверно (участник их не видит).
    Плюс отложенная публикация: запланированная задача не считается видимой,
    пока не наступил её publish_at.
    """
    return (
        Task.type.in_(("common", "structure")),
        or_(Task.intake_id.is_(None), Task.intake_id == user.intake_id),
        plan_visibility_clause(
            TaskPlan.plan_id, TaskPlan.task_id, Task.id, _effective_plan_id(user)
        ),
        published_where(),
    )


async def load_task(session: AsyncSession, task_id: int) -> Task:
    """Задача существует и не удалена, иначе 404."""
    task = await session.get(Task, task_id)
    if task is None or task.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Task not found")
    return task


async def required_task_ids_snapshot(session: AsyncSession, user: User) -> list[int]:
    """Снимок `survey_responses.required_task_ids` выпускника (ARG-159) — задания,
    обязательные для артефакта на момент сдачи ИМ АНКЕТЫ, независимо от текущего
    состояния `Task.required_for_graduation` (см. `artifact_gate_for`). Пусто, если
    анкеты нет или гейта не было."""
    required_ids = await session.scalar(
        select(SurveyResponse.required_task_ids).where(SurveyResponse.user_id == user.id)
    )
    return required_ids or []


async def assert_task_visible(
    session: AsyncSession, task: Task, user: User
) -> None:
    """Проверить видимость задачи для юзера (анти-IDOR, п.1).

    common → видна любому активному участнику по потоку+тарифу (ARG-96, тариф —
    `_effective_plan_id`: в Междумирье, см. services/limbo.py, это прошлый тариф,
    не текущий дешёвый), КРОМЕ уже сданной/принятой самим юзером — та остаётся
    видна независимо от тарифа (GRADUATE_VISIBLE_STATUSES, тот же список что и у
    выпускника ниже); admin → всё; выпускник → свои сданные задачи плюс те, что
    можно доздать (GRADUATE_BACKFILLABLE_STATUSES, ARG-157), плюс обязательные
    для артефакта задания из его снимка required_task_ids (ARG-159), даже если
    он их вообще не открывал до выпуска — иначе гейт по артефакту указывает на
    задание, попасть в которое нельзя (см. ниже). Иначе:
    - individual → у юзера есть строка task_assignments (адресат), ИЛИ юзер — автор
      перекрёстной задачи (created_by, задачу партнёру выдаёт участник);
    - pair → юзер состоит в одной из пар этого задания (task_pair_members);
    - stream → юзер входит в сетку потока (task_stream_node_members).
    """
    if user.role == "admin":
        return
    if is_graduated(user):
        # Экспедиция пройдена: видны сданные задачи плюс те, что ещё можно доздать
        # (назначены/возвращены — ARG-157), независимо от типа.
        visible = await session.scalar(
            select(TaskAssignment.id).where(
                TaskAssignment.task_id == task.id,
                TaskAssignment.user_id == user.id,
                TaskAssignment.status.in_(
                    GRADUATE_VISIBLE_STATUSES + GRADUATE_BACKFILLABLE_STATUSES
                ),
            )
        )
        if visible is not None:
            return
        # Нет назначения вовсе — единственный оставшийся шанс: задание входит в
        # снимок required_task_ids (ARG-159, `artifact_gate_for`) на анкете
        # выпускника. Это ровно тот случай, из-за которого гейт вообще может
        # блокировать артефакт — задание, которое участник не успел открыть до
        # выпуска. Без этого исключения ссылка с гейта на карточку такого
        # задания вела бы в 403.
        if task.type == "common" and task.required_for_graduation:
            required_ids = await required_task_ids_snapshot(session, user)
            if task.id in required_ids:
                return
        raise HTTPException(status.HTTP_403_FORBIDDEN, "No access to this task")
    # Отложенная публикация (база заданий): запланированная задача не существует
    # для не-админа, пока не наступил publish_at — 404, а не 403, той же логикой,
    # что и остальные "скрытые до срока" сущности (не "нет прав", а "ещё нет").
    if not is_published(task):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Task not found")
    if task.type in ("common", "structure"):
        # Завершение сохраняет доступ после смены тарифа, но не после перевода
        # в другой поток: старые общие задачи не должны протаскиваться между когортами.
        if not intake_visible(task.intake_id, user):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "No access to this task")
        # Уже сдал/приняли, пока держал нужный тариф — доступ остаётся, даже если
        # тариф потом сменили (назначение сильнее тарифа — тот же принцип, что и
        # у individual/pair/stream, см. module docstring services/visibility.py).
        # Без этого понижение тарифа задним числом стирало бы уже сделанную
        # работу вместо того чтобы просто закрыть НОВЫЕ задачи.
        already_done = await session.scalar(
            select(TaskAssignment.id).where(
                TaskAssignment.task_id == task.id,
                TaskAssignment.user_id == user.id,
                TaskAssignment.status.in_(GRADUATE_VISIBLE_STATUSES),
            )
        )
        if already_done is not None:
            return
        # Тариф остаётся вторым гейтом для незавершённой задачи.
        if not await plan_visible(
            session, TaskPlan.plan_id, TaskPlan.task_id, task.id, _effective_plan_id(user)
        ):
            raise HTTPException(status.HTTP_403_FORBIDDEN, "No access to this task")
        return

    if task.type == "pair":
        if await _is_pair_task_member(session, task.id, user.id):
            return
        raise HTTPException(status.HTTP_403_FORBIDDEN, "No access to this task")

    if task.type == "stream":
        if await stream_service.is_stream_member(session, task.id, user.id):
            return
        raise HTTPException(status.HTTP_403_FORBIDDEN, "No access to this task")

    # individual (в т.ч. перекрёстная задача внутри пары).
    if task.created_by == user.id:
        return
    assignment = await session.scalar(
        select(TaskAssignment.id).where(
            TaskAssignment.task_id == task.id,
            TaskAssignment.user_id == user.id,
        )
    )
    if assignment is None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "No access to this task")


def assert_can_write_or_backfill(user: User, assignment: TaskAssignment | None) -> None:
    """Пишущее действие по своему назначению: обычный запрет градации, но с
    исключением (ARG-157) — выпускник может доздать задание, которое ещё не
    сдано/возвращено (`GRADUATE_BACKFILLABLE_STATUSES`). Как только оно уходит в
    'submitted', дальше запрет действует как обычно — это одноразовая дозадача,
    а не постоянно открытая запись."""
    if not is_graduated(user):
        return
    if assignment is not None and assignment.status in GRADUATE_BACKFILLABLE_STATUSES:
        return
    raise HTTPException(status.HTTP_403_FORBIDDEN, GRADUATED_MESSAGE)


# --- пары (взаимное обучение) -----------------------------------------------


async def _is_pair_task_member(
    session: AsyncSession, task_id: int, user_id: int
) -> bool:
    """Состоит ли юзер в какой-либо (неудалённой) паре этого парного задания."""
    row = await session.scalar(
        select(TaskPairMember.id)
        .join(TaskPair, TaskPair.id == TaskPairMember.pair_id)
        .where(
            TaskPairMember.task_id == task_id,
            TaskPairMember.user_id == user_id,
            TaskPair.deleted_at.is_(None),
        )
    )
    return row is not None


async def load_pair(session: AsyncSession, pair_id: int) -> TaskPair:
    """Пара существует и не удалена, иначе 404."""
    pair = await session.get(TaskPair, pair_id)
    if pair is None or pair.deleted_at is not None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Pair not found")
    return pair


async def pair_member_ids(session: AsyncSession, pair_id: int) -> list[int]:
    """user_id обоих участников пары."""
    rows = await session.execute(
        select(TaskPairMember.user_id).where(TaskPairMember.pair_id == pair_id)
    )
    return list(rows.scalars().all())


async def assert_pair_member(
    session: AsyncSession, pair: TaskPair, user: User
) -> None:
    """Юзер — участник этой пары ИЛИ админ, иначе 403."""
    if user.role == "admin":
        return
    if user.id not in await pair_member_ids(session, pair.id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not a member of this pair")


async def partner_id(
    session: AsyncSession, pair: TaskPair, user_id: int
) -> int | None:
    """Второй участник пары для данного user_id (None, если сам не в паре)."""
    ids = await pair_member_ids(session, pair.id)
    others = [uid for uid in ids if uid != user_id]
    return others[0] if others else None


async def cross_task_of(
    session: AsyncSession, pair_id: int, author_id: int
) -> Task | None:
    """Перекрёстная задача, выданная данным автором в этой паре (если уже создана)."""
    task: Task | None = await session.scalar(
        select(Task).where(
            Task.pair_id == pair_id,
            Task.created_by == author_id,
            Task.deleted_at.is_(None),
        )
    )
    return task


def pair_both_submitted() -> ColumnElement[bool]:
    """Both members of the selected TaskPair have handed in work at least once."""
    cross_task = aliased(Task)
    cross_assignment = aliased(TaskAssignment)
    submitted_members = (
        select(func.count(func.distinct(cross_assignment.user_id)))
        .select_from(cross_task)
        .join(cross_assignment, cross_assignment.task_id == cross_task.id)
        .join(
            TaskPairMember,
            and_(
                TaskPairMember.pair_id == cross_task.pair_id,
                TaskPairMember.user_id == cross_assignment.user_id,
            ),
        )
        .where(
            cross_task.pair_id == TaskPair.id,
            cross_task.deleted_at.is_(None),
            select(TaskSubmission.id)
            .where(TaskSubmission.assignment_id == cross_assignment.id)
            .exists(),
        )
        .correlate(TaskPair)
        .scalar_subquery()
    )
    return submitted_members == 2


async def recompute_pair_completion(session: AsyncSession, pair: TaskPair) -> None:
    """Пересчитать статус родительского парного задания для пары.

    Пара завершена, когда ОБЕ перекрёстные задачи (по одной от каждого участника)
    приняты (accepted). Тогда назначения родительского pair-задания у обоих
    участников переводим в 'accepted'; иначе — держим в 'assigned' (откат, если
    приёмку сняли возвратом). Достаточно одной приёмки на каждую перекрёстную —
    это отражено уже в статусе назначения перекрёстной задачи.
    """
    cross_tasks = list(
        (
            await session.execute(
                select(Task).where(
                    Task.pair_id == pair.id, Task.deleted_at.is_(None)
                )
            )
        )
        .scalars()
        .all()
    )
    members = await pair_member_ids(session, pair.id)
    # Обе перекрёстные должны существовать и обе быть accepted.
    accepted_cross = 0
    for ct in cross_tasks:
        st = await session.scalar(
            select(TaskAssignment.status).where(TaskAssignment.task_id == ct.id)
        )
        if st == "accepted":
            accepted_cross += 1
    complete = len(cross_tasks) == 2 and accepted_cross == 2

    new_status = "accepted" if complete else "assigned"
    parent_assignments = list(
        (
            await session.execute(
                select(TaskAssignment).where(
                    TaskAssignment.task_id == pair.task_id,
                    TaskAssignment.user_id.in_(members),
                )
            )
        )
        .scalars()
        .all()
    )
    for a in parent_assignments:
        if a.status != new_status:
            a.status = new_status
    await session.flush()


async def get_or_create_assignment(
    session: AsyncSession, task: Task, user: User
) -> TaskAssignment:
    """Назначение юзера на задачу.

    common → создаём лениво (как ленивое членство в канале, п.3). individual →
    должно уже существовать, иначе 403 (адресатов задаёт только автор).
    """
    assignment = await session.scalar(
        select(TaskAssignment).where(
            TaskAssignment.task_id == task.id,
            TaskAssignment.user_id == user.id,
        )
    )
    if assignment is not None:
        return assignment
    if task.type not in ("common", "structure"):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "No access to this task")

    assignment = TaskAssignment(task_id=task.id, user_id=user.id)
    session.add(assignment)
    try:
        await session.flush()
    except IntegrityError:
        # Гонка (blue/green или двойной запрос) — строка уже создана, перечитываем.
        await session.rollback()
        assignment = await session.scalar(
            select(TaskAssignment).where(
                TaskAssignment.task_id == task.id,
                TaskAssignment.user_id == user.id,
            )
        )
        assert assignment is not None
    return assignment


def task_status(
    task_type: str, deadline: datetime | None, status: str | None, now: datetime
) -> str | None:
    """A structure's stored submission becomes reviewable at its deadline."""
    if task_type == "structure" and deadline:
        if status == "submitted" and now < deadline:
            return "in_progress"
        if status is None and now >= deadline:
            return "missed"
    return status


def deadline_soon(deadline_at: datetime | None, now: datetime, days: int) -> bool:
    """«Горит» ли дедлайн: задан и наступает в пределах `days` (и ещё не прошёл)."""
    if deadline_at is None:
        return False
    return now <= deadline_at <= now + timedelta(days=days)


def effective_deadline(task: Task, assignment: TaskAssignment | None) -> datetime | None:
    """Дедлайн для конкретного назначения: персональный override
    (`task_assignments.deadline_at`, только у common — ARG-133), иначе дедлайн
    самой задачи как есть."""
    if assignment is not None and assignment.deadline_at is not None:
        return assignment.deadline_at
    return task.deadline_at


# --- синхронизация дедлайн-события календаря --------------------------------


async def _linked_event(session: AsyncSession, task_id: int) -> CalendarEvent | None:
    event: CalendarEvent | None = await session.scalar(
        select(CalendarEvent).where(CalendarEvent.task_id == task_id)
    )
    return event


async def sync_task_calendar_event(session: AsyncSession, task: Task) -> None:
    """Привести дедлайн-событие календаря в соответствие задаче.

    Дедлайн задан и задача жива → upsert события (адресность наследуется от задачи —
    видимость гейтит эндпоинт календаря по task_id). Дедлайн снят или задача удалена
    → удалить связанное событие.
    """
    event = await _linked_event(session, task.id)
    should_exist = task.deadline_at is not None and task.deleted_at is None

    if not should_exist:
        if event is not None:
            await session.execute(
                sa_delete(CalendarEventPlan).where(
                    CalendarEventPlan.calendar_event_id == event.id
                )
            )
            await session.delete(event)
            await session.flush()
        return

    assert task.deadline_at is not None
    title = f"Дедлайн: {task.title}"
    if event is None:
        event = CalendarEvent(
            title=title,
            starts_at=task.deadline_at,
            all_day=False,
            task_id=task.id,
            created_by=task.created_by,
        )
        session.add(event)
    else:
        event.title = title
        event.starts_at = task.deadline_at
    await session.flush()


# --- база заданий: переиздание (клон) ----------------------------------------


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


# --- фан-аут WS --------------------------------------------------------------


async def _admin_ids(session: AsyncSession) -> list[int]:
    rows = await session.execute(select(User.id).where(User.role == "admin"))
    return list(rows.scalars().all())


async def participant_count(
    session: AsyncSession, task: Task, plan_ids: Sequence[int] | None = None
) -> int:
    """Сколько участников реально видят эту common-задачу (знаменатель «сдали X из Y»).

    Общая задача адресована каждому участнику (role='participant'), но строки
    назначений создаются лениво — поэтому «из скольки» считаем по числу
    участников, а не по числу уже созданных назначений. Считаем только тех, кому
    задача видна: наблюдатели (`is_observer`) не имеют доступа к разделу «Задачи»
    вовсе (см. `require_participant`), а поток/тариф гейтятся тем же правилом
    ARG-96, что и `assert_task_visible`/`_visible_common_where` — иначе задача,
    выданная одному тарифу, показывала бы знаменателем всех участников платформы.

    `plan_ids` — опционально передать уже известные строки `task_plans` (список
    задач батчит их сам, чтобы не делать по запросу на задачу).
    """
    if plan_ids is None:
        plan_ids = (
            await session.scalars(
                select(TaskPlan.plan_id).where(TaskPlan.task_id == task.id)
            )
        ).all()
    filters: list[ColumnElement[bool]] = [
        User.role == "participant",
        User.is_observer.is_(False),
    ]
    if task.intake_id is not None:
        filters.append(User.intake_id == task.intake_id)
    if plan_ids:
        filters.append(task_participant_plan_clause(plan_ids))
    return (
        await session.scalar(
            select(func.count()).select_from(User).where(*filters)
        )
    ) or 0


async def task_recipients(session: AsyncSession, task: Task) -> list[int]:
    """Кому доставлять WS-события задачи.

    common → все юзеры платформы; individual → адресаты + автор (для перекрёстной
    задачи это выдавший участник, у него нет назначения) + админы; pair → оба
    участника всех пар задания + админы; stream → все участники сетки + админы.
    """
    if task.type == "structure":
        plans = select(TaskPlan.plan_id).where(TaskPlan.task_id == task.id)
        members = await session.scalars(
            select(User.id).where(
                User.intake_id == task.intake_id,
                User.role == "participant",
                User.is_observer.is_(False),
                or_(~plans.exists(), User.plan_id.in_(plans)),
            )
        )
        return list(set(members.all()) | set(await _admin_ids(session)))

    if task.type == "common":
        rows = await session.execute(select(User.id))
        return list(rows.scalars().all())

    if task.type == "stream":
        member_rows = await session.execute(
            select(TaskStreamNodeMember.user_id).where(
                TaskStreamNodeMember.task_id == task.id
            )
        )
        ids = set(member_rows.scalars().all())
        ids.update(await _admin_ids(session))
        return list(ids)

    if task.type == "pair":
        member_rows = await session.execute(
            select(TaskPairMember.user_id).where(TaskPairMember.task_id == task.id)
        )
        ids = set(member_rows.scalars().all())
        ids.update(await _admin_ids(session))
        return list(ids)

    assignee_rows = await session.execute(
        select(TaskAssignment.user_id).where(TaskAssignment.task_id == task.id)
    )
    ids = set(assignee_rows.scalars().all())
    ids.add(task.created_by)  # автор перекрёстной задачи (у него нет назначения)
    ids.update(await _admin_ids(session))
    return list(ids)


async def fan_out_task_event(
    session: AsyncSession, task: Task, event: dict[str, object]
) -> None:
    """Разослать событие всем получателям задачи по персональным каналам.

    publish_user_event сам глотает ошибки Redis — реалтайм не должен ронять REST.
    """
    for user_id in await task_recipients(session, task):
        await publish_user_event(user_id, event)


# --- прогресс и «требует внимания» ------------------------------------------


async def _graduate_progress(session: AsyncSession, user: User) -> tuple[int, int]:
    """(done, total) выпускника: знаменатель — сданные задачи, числитель — принятые."""
    rows = await session.execute(
        select(TaskAssignment.status)
        .join(Task, Task.id == TaskAssignment.task_id)
        .where(
            Task.deleted_at.is_(None),
            TaskAssignment.user_id == user.id,
            TaskAssignment.status.in_(GRADUATE_VISIBLE_STATUSES),
        )
    )
    statuses = [r[0] for r in rows.all()]
    return sum(1 for st in statuses if st == "accepted"), len(statuses)


async def compute_progress(session: AsyncSession, user: User) -> tuple[int, int]:
    """(done, total) прогресса юзера.

    total (Y) = число общих неудалённых задач + число персональных задач юзера
    (неудалённых): individual (в т.ч. перекрёстные внутри пар) + pair (родительское
    парное задание — у юзера есть назначение) + stream (поток, назначение на каждого
    участника сетки). done (X) = сколько из них зачтено
    (назначение в статусе 'accepted'). Для общих задача в total считается всегда, а в
    done — только если юзер её сдал и она принята.
    """
    if is_graduated(user):
        # У выпускника раздел схлопнут до сданных задач — прогресс считаем по ним же,
        # иначе знаменатель ссылался бы на задачи, которых он уже не видит.
        return await _graduate_progress(session, user)

    common_total = (
        await session.scalar(
            select(func.count())
            .select_from(Task)
            .where(*_visible_common_where(user), Task.deleted_at.is_(None))
        )
    ) or 0
    individual_total = (
        await session.scalar(
            select(func.count())
            .select_from(TaskAssignment)
            .join(Task, Task.id == TaskAssignment.task_id)
            .where(
                Task.type.in_(("individual", "pair", "stream")),
                Task.deleted_at.is_(None),
                TaskAssignment.user_id == user.id,
            )
        )
    ) or 0

    done = (
        await session.scalar(
            select(func.count())
            .select_from(TaskAssignment)
            .join(Task, Task.id == TaskAssignment.task_id)
            .where(
                Task.deleted_at.is_(None),
                TaskAssignment.user_id == user.id,
                TaskAssignment.status == "accepted",
            )
        )
    ) or 0

    return done, common_total + individual_total


async def attention_count(session: AsyncSession, user: User) -> int:
    """Сколько задач требуют внимания юзера (бейдж раздела «Задачи»).

    Считаем задачи, которые ещё ждут действия юзача и НЕ приняты:
      (1) назначения юзера (common и individual) в статусах, отличных от
          'accepted' — т.е. 'assigned' / 'submitted' / 'returned'. Приём задачи
          ('accepted') уменьшает счётчик; когда всё принято — 0. Выданное
          индивидуальное задание ('assigned') сразу учитывается;
      (2) непочатые общие задачи, у которых строки назначения ещё нет (ленивое
          создание при первой сдаче) — участнику всё равно есть что сдать.
    """
    if is_graduated(user):
        return 0  # экспедиция пройдена — сдавать больше нечего, бейдж пуст

    active_assignments = (
        await session.scalar(
            select(func.count())
            .select_from(TaskAssignment)
            .join(Task, Task.id == TaskAssignment.task_id)
            .where(
                Task.deleted_at.is_(None),
                TaskAssignment.user_id == user.id,
                TaskAssignment.status != "accepted",
            )
        )
    ) or 0

    interacted = select(TaskAssignment.task_id).where(
        TaskAssignment.user_id == user.id
    )
    new_common = (
        await session.scalar(
            select(func.count())
            .select_from(Task)
            .where(
                *_visible_common_where(user),
                Task.deleted_at.is_(None),
                Task.id.not_in(interacted),
            )
        )
    ) or 0

    return active_assignments + new_common


# --- дисциплина: просрочки задач (ARG-130/ARG-128) ---------------------------

# Дедлайны раньше этой даты не считаются просрочкой ни для кого — иначе выкат
# фичи разом подсветил бы всю историю задач с уже прошедшим сроком. Значение —
# дата выката; в отличие от `journal_program_start` (Динамика, per-intake) эта
# константа глобальна: просрочка задачи не привязана к дате старта набора.
OVERDUE_TASKS_SINCE = datetime(2026, 9, 11, tzinfo=UTC)

# Статусы назначения, которые всё ещё считаются просрочкой при прошедшем
# дедлайне — 'submitted'/'accepted' уже не просрочка (что-то сдано и рассмотрено
# независимо от исхода 'submitted'; принято — тем более).
_OVERDUE_ASSIGNMENT_STATUSES = ("assigned", "returned")


async def overdue_tasks_for(
    session: AsyncSession, user: User, now: datetime | None = None
) -> list[tuple[int, str, datetime]]:
    """Задачи юзера с прошедшим (эффективным) дедлайном, ещё не сданные/не принятые.

    common (через `_visible_common_where`, включая те, где строки назначения ещё
    нет вообще — implicit-доступ, не открыл к сроку тоже просрочка; учитывает
    персональный override `task_assignments.deadline_at`, ARG-133) +
    individual/pair/stream (через явное назначение, дедлайн только задачный —
    override для них не заводится). Дедлайны раньше `OVERDUE_TASKS_SINCE` не
    учитываются. Возвращает (task_id, title, effective_deadline_at),
    отсортировано по дедлайну (старые сначала).
    """
    now = now or datetime.now(UTC)
    if is_graduated(user):
        return []  # экспедиция пройдена — новых просрочек для выпускника не считаем

    common_task_rows = (
        await session.execute(
            select(Task)
            .where(
                *_visible_common_where(user),
                Task.deleted_at.is_(None),
                Task.deadline_at.is_not(None),
            )
        )
    ).scalars().all()
    common_assignments: dict[int, TaskAssignment] = {}
    if common_task_rows:
        rows = await session.execute(
            select(TaskAssignment).where(
                TaskAssignment.task_id.in_([t.id for t in common_task_rows]),
                TaskAssignment.user_id == user.id,
            )
        )
        common_assignments = {a.task_id: a for a in rows.scalars().all()}

    result: list[tuple[int, str, datetime]] = []
    for t in common_task_rows:
        a = common_assignments.get(t.id)
        if a is not None and a.status not in _OVERDUE_ASSIGNMENT_STATUSES:
            continue  # сдано/принято — не просрочка
        deadline = effective_deadline(t, a)
        if deadline is not None and OVERDUE_TASKS_SINCE <= deadline < now:
            result.append((t.id, t.title, deadline))

    submitted_pair = (
        select(TaskPair.id)
        .join(TaskPairMember, TaskPairMember.pair_id == TaskPair.id)
        .where(
            TaskPair.task_id == Task.id,
            TaskPair.deleted_at.is_(None),
            TaskPairMember.user_id == user.id,
            pair_both_submitted(),
        )
        .exists()
    )
    individual_rows = await session.execute(
        select(Task.id, Task.title, Task.deadline_at)
        .join(TaskAssignment, TaskAssignment.task_id == Task.id)
        .where(
            Task.type.in_(("individual", "pair", "stream")),
            Task.deleted_at.is_(None),
            Task.deadline_at.is_not(None),
            Task.deadline_at >= OVERDUE_TASKS_SINCE,
            Task.deadline_at < now,
            TaskAssignment.user_id == user.id,
            TaskAssignment.status.in_(_OVERDUE_ASSIGNMENT_STATUSES),
            or_(Task.type != "pair", ~submitted_pair),
        )
    )
    for task_id, title, deadline_at in individual_rows.all():
        # Отфильтровано в SQL (Task.deadline_at.is_not(None)) — сужаем тип для mypy.
        assert deadline_at is not None
        result.append((task_id, title, deadline_at))
    result.sort(key=lambda row: row[2])
    return result


async def late_submissions_count(session: AsyncSession, user: User) -> int:
    """Сколько раз юзер сдавал задачу после дедлайна (`task_assignments.late`),
    считая с `users.discipline_reset_at` (NULL — с начала). Считаем по времени
    ПЕРВОЙ сдачи трека (та, что и ставит `late=True` при создании — см.
    `create_submission`), а не по `task_assignments.created_at`: для
    individual/pair/stream строка назначения создаётся при выдаче задачи, а не
    в момент сдачи, и её `created_at` не совпадает с моментом просрочки.
    """
    first_submission_at = (
        select(func.min(TaskSubmission.created_at))
        .where(TaskSubmission.assignment_id == TaskAssignment.id)
        .correlate(TaskAssignment)
        .scalar_subquery()
    )
    filters: list[ColumnElement[bool]] = [
        TaskAssignment.user_id == user.id,
        TaskAssignment.late.is_(True),
    ]
    if user.discipline_reset_at is not None:
        filters.append(first_submission_at >= user.discipline_reset_at)
    return (
        await session.scalar(
            select(func.count()).select_from(TaskAssignment).where(*filters)
        )
    ) or 0


# --- Артефакт экспедиции: гейт по обязательным заданиям (ARG-159) --------


async def required_graduation_task_ids(session: AsyncSession, user: User) -> list[int]:
    """Общие задания, отмеченные админом обязательными для артефакта
    (`Task.required_for_graduation`), СРЕДИ ТЕХ, что участнику вообще видны по
    потоку+тарифу (`_visible_common_where`, ARG-96) — задача, ограниченная
    тарифом, которого у выпускника нет, не должна становиться вечным тупиком.
    Снимается снимком в `survey_responses.required_task_ids` в момент сдачи
    анкеты."""
    where = (
        *_visible_common_where(user),
        Task.deleted_at.is_(None),
        Task.required_for_graduation.is_(True),
    )
    return list((await session.execute(select(Task.id).where(*where))).scalars().all())


async def artifact_gate_for(session: AsyncSession, user: User) -> ArtifactGateOut | None:
    """Доступен ли артефакт экспедиции выпускнику прямо сейчас (ARG-159).

    None — не выпускник, гейта нет вовсе. Список обязательных заданий читаем из
    снимка на анкете (`SurveyResponse.required_task_ids`), а не пересчитываем по
    текущим меткам `Task.required_for_graduation` — правки админа после выпуска
    участника на него не влияют. Задание, отмеченное обязательным и затем
    удалённое, из списка выпадает и артефакт больше не блокирует — заблокировать
    выпускника навсегда несуществующей задачей было бы тупиком без выхода.
    """
    if not is_graduated(user):
        return None
    response = (
        await session.execute(
            select(SurveyResponse).where(SurveyResponse.user_id == user.id)
        )
    ).scalar_one_or_none()
    required_ids = response.required_task_ids if response else []
    if not required_ids:
        return ArtifactGateOut(available=True, pending_tasks=[])

    accepted_ids = set(
        (
            await session.execute(
                select(TaskAssignment.task_id).where(
                    TaskAssignment.user_id == user.id,
                    TaskAssignment.task_id.in_(required_ids),
                    TaskAssignment.status == "accepted",
                )
            )
        )
        .scalars()
        .all()
    )
    pending_ids = [tid for tid in required_ids if tid not in accepted_ids]
    if not pending_ids:
        return ArtifactGateOut(available=True, pending_tasks=[])

    titles = dict(
        (
            await session.execute(
                select(Task.id, Task.title).where(
                    Task.id.in_(pending_ids), Task.deleted_at.is_(None)
                )
            )
        ).all()
    )
    pending = [
        PendingGraduationTaskOut(id=tid, title=titles[tid])
        for tid in pending_ids
        if tid in titles
    ]
    return ArtifactGateOut(available=len(pending) == 0, pending_tasks=pending)
