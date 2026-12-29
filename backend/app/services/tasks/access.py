"""Видимость задач, публикация и доступ выпускников."""
from collections.abc import Sequence
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import ColumnElement, and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.survey import SurveyResponse
from app.models.task import Task, TaskAssignment, TaskPair, TaskPairMember, TaskPlan
from app.models.user import User
from app.services import stream as stream_service
from app.services.expedition_scope import selected_intake, task_in_expedition
from app.services.graduation import GRADUATED_MESSAGE, is_graduated
from app.services.visibility import intake_visible, plan_visibility_clause, plan_visible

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
    stmt = select(Task).where(Task.id == task_id)
    intake = selected_intake(session)
    if intake is not None:
        stmt = stmt.where(task_in_expedition(intake))
    task = await session.scalar(stmt)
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
        filters.append(User.plan_id.in_(plan_ids))
    return (
        await session.scalar(
            select(func.count()).select_from(User).where(*filters)
        )
    ) or 0
