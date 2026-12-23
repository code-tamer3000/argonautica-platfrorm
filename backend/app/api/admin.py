"""Админские эндпоинты. Платформа закрытая — пользователей заводит только админ."""
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from sqlalchemy import ColumnElement, and_, case, delete, exists, func, or_, select, union, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import CompoundSelect

from app.api.deps import get_current_active_user, require_admin
from app.api.dynamics import (
    create_program,
    credit_day,
    delete_program,
    get_admin_user_days,
    get_all_dynamics,
    list_programs,
    uncredit_day,
    update_program,
)
from app.core.security import generate_one_time_password, hash_password
from app.db.session import get_session
from app.models.calendar import CalendarEvent
from app.models.expedition import ELEMENTS, STAGE_KINDS, ExpeditionLock, IntakeStage
from app.models.feedback import Feedback
from app.models.intake import Intake
from app.models.kb import KbItem, KbItemMedia
from app.models.media import MediaAsset
from app.models.message import Message, MessageAttachment, PinnedMessage
from app.models.plan import Plan
from app.models.push import PushSubscription
from app.models.room import Room, RoomMember
from app.models.sticker import Sticker, Stickerpack
from app.models.survey import SurveyResponse
from app.models.task import (
    Task,
    TaskAssignment,
    TaskComment,
    TaskPlan,
    TaskSubmission,
    TaskSubmissionMedia,
)
from app.models.user import User
from app.schemas.expedition import (
    AdminExpeditionLockOut,
    Element,
    PendingGraduationTaskOut,
    StageOut,
    StagesUpdate,
)
from app.schemas.feedback import (
    FeedbackListOut,
    FeedbackOut,
    FeedbackResolveRequest,
)
from app.schemas.intake import (
    IntakeCreateRequest,
    IntakeOut,
    IntakeTorchRequest,
    IntakeUpdateRequest,
)
from app.schemas.journal import (
    AdminCreditRequest,
    AdminDynamicsOut,
    JournalProgramIn,
    JournalProgramOut,
    JournalProgramUpdate,
    RecentDay,
)
from app.schemas.plan import PlanCreateRequest, PlanOut, PlanUpdateRequest
from app.schemas.push import (
    AdminBroadcastRequest,
    NotifPrefsOverviewOut,
    UserNotifPrefsOut,
)
from app.schemas.survey import (
    SurveyGiftRequest,
    SurveyInviteRequest,
    SurveyOverviewOut,
    SurveyRowOut,
)
from app.schemas.task import (
    RepublishRequest,
    ReviewQueueItemOut,
    TaskLibraryItemOut,
    TaskLibraryListOut,
    TaskOut,
)
from app.schemas.torch import (
    TorchAdminCandidateOut,
    TorchAdminUpdateRequest,
    TorchGrantRequest,
    TorchOverviewOut,
    TorchRowOut,
    TorchStubUpdateRequest,
)
from app.schemas.user import (
    AdminCreateUserRequest,
    AdminCreateUserResponse,
    AdminUpdateUserRequest,
    AdminUserOut,
    UserOut,
)
from app.services.limbo import apply_plan_change
from app.services.media import presign_asset_urls, resolve_playlists, resolve_task_attachments
from app.services.notifications import broadcast_admin, notify_cabin_granted
from app.services.notify_prefs import resolved_prefs
from app.services.rooms import resync_dm_memberships_after_plan_change
from app.services.survey_form import question_form
from app.services.tasks import (
    clone_task,
    family_published_intake_ids,
    fan_out_task_event,
    is_published,
    load_task,
    participant_count,
    published_where,
    sync_task_calendar_event,
)
from app.services.torch import (
    get_or_create_torch_settings,
    grant_torch_access,
    revoke_torch_access,
)
from app.services.users import avatar_url
from app.services.visibility import CHEAP_TARIFF_NAME
from app.ws import schemas as ws_schemas

# Поля, которые админу разрешено править через PATCH. Расширяется добавлением имени
# сюда и поля в AdminUpdateUserRequest (напр. будущие role/is_banned).
_PATCHABLE_FIELDS = {
    "can_create_groups",
    "can_access_cabin",
    "can_view_cabin_entries",
    "is_observer",
    "is_navigator",
    "diary_public",
    "role",
    "intake_id",
    "plan_id",
}

# Весь роутер под require_admin — каждый запрос проверяет роль на сервере (п.1).
router = APIRouter(
    prefix="/api/admin",
    tags=["admin"],
    dependencies=[Depends(require_admin)],
)


def _intake_out(intake: Intake, user_count: int) -> IntakeOut:
    return IntakeOut(
        id=intake.id,
        starts_on=intake.starts_on,
        ends_on=intake.ends_on,
        created_at=intake.created_at,
        user_count=user_count,
        graduation_popup_text=intake.graduation_popup_text,
        torch_stub_text=intake.torch_stub_text,
        torch_kb_intake_id=intake.torch_kb_intake_id,
        torch_hidden=intake.torch_hidden,
    )


@router.get("/intakes", response_model=list[IntakeOut])
async def list_intakes(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[IntakeOut]:
    """Наборы по убыванию starts_on. Первый — целевой набор intake-бота;
    платформа выбирает последний уже начавшийся поток по дате МСК.

    `user_count` считаем здесь, чтобы админка показывала и пустые наборы (только что
    созданный набор ещё никого не содержит, но выбрать его при заведении юзера надо).
    """
    counts = (
        select(User.intake_id.label("intake_id"), func.count().label("cnt"))
        .where(User.intake_id.is_not(None))
        .group_by(User.intake_id)
        .subquery()
    )
    rows = await session.execute(
        select(Intake, func.coalesce(counts.c.cnt, 0))
        .outerjoin(counts, counts.c.intake_id == Intake.id)
        .order_by(Intake.starts_on.desc())
    )
    return [_intake_out(intake, user_count) for intake, user_count in rows.all()]


@router.post("/intakes", response_model=IntakeOut, status_code=status.HTTP_201_CREATED)
async def create_intake(
    body: IntakeCreateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> IntakeOut:
    """Создать набор. Дата старта уникальна — два набора в один день бессмысленны."""
    intake = Intake(starts_on=body.starts_on, ends_on=body.ends_on)
    session.add(intake)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Набор с такой датой старта уже существует",
        ) from exc
    await session.refresh(intake)  # created_at приходит из server_default
    return _intake_out(intake, 0)


@router.patch("/intakes/{intake_id}", response_model=IntakeOut)
async def update_intake(
    intake_id: int,
    body: IntakeUpdateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> IntakeOut:
    """Подвинуть дату закрытия набора (`starts_on` без API — см. ARG-89)."""
    intake = await session.get(Intake, intake_id)
    if intake is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Набор не найден")
    if body.ends_on <= intake.starts_on:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Дата закрытия должна быть позже даты старта"
        )
    intake.ends_on = body.ends_on
    await session.flush()
    user_count = (
        await session.scalar(
            select(func.count()).select_from(User).where(User.intake_id == intake.id)
        )
    ) or 0
    return _intake_out(intake, user_count)


@router.patch("/intakes/{intake_id}/torch", response_model=IntakeOut)
async def update_intake_torch(
    intake_id: int,
    body: IntakeTorchRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> IntakeOut:
    """Видимость Грота, тексты и мост к базе знаний для потока."""
    intake = await session.get(Intake, intake_id)
    if intake is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Набор не найден")
    changes = body.model_dump(exclude_unset=True)
    for field in ("graduation_popup_text", "torch_stub_text"):
        if field in changes:
            setattr(intake, field, (changes[field] or "").strip() or None)
    if "torch_kb_intake_id" in changes:
        kb_id = changes["torch_kb_intake_id"]
        if kb_id is not None:
            if kb_id == intake.id:
                raise HTTPException(
                    status.HTTP_400_BAD_REQUEST, "Поток не может ссылаться сам на себя"
                )
            if await session.get(Intake, kb_id) is None:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "Набор не найден")
        intake.torch_kb_intake_id = kb_id
    if "torch_hidden" in changes:
        intake.torch_hidden = body.torch_hidden
    await session.flush()
    user_count = (
        await session.scalar(
            select(func.count()).select_from(User).where(User.intake_id == intake.id)
        )
    ) or 0
    return _intake_out(intake, user_count)


@router.get("/intakes/{intake_id}/stages", response_model=list[StageOut])
async def get_intake_stages(
    intake_id: int,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[IntakeStage]:
    """Расписание Круга Экспедиции потока. Пустой список — не заведено: фронт/агрегат
    дашборда падает на равные четверти (см. app/services/expedition.fallback_stages)."""
    if await session.get(Intake, intake_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Набор не найден")
    rows = await session.execute(
        select(IntakeStage).where(IntakeStage.intake_id == intake_id)
    )
    by_kind = {s.kind: s for s in rows.scalars().all()}
    return [by_kind[k] for k in STAGE_KINDS if k in by_kind]


@router.put("/intakes/{intake_id}/stages", response_model=list[StageOut])
async def set_intake_stages(
    intake_id: int,
    body: StagesUpdate,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[IntakeStage]:
    """Заменяет расписание целиком — фиксированные шесть этапов, частичный PATCH
    только плодил бы несогласованные графики (пропущенный этап посреди круга)."""
    if await session.get(Intake, intake_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Набор не найден")

    kinds = [s.kind for s in body.stages]
    if set(kinds) != set(STAGE_KINDS):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Нужны все шесть этапов, каждый ровно один раз"
        )
    order_index = {k: i for i, k in enumerate(STAGE_KINDS)}
    ordered = sorted(body.stages, key=lambda s: order_index[s.kind])
    for prev, nxt in zip(ordered, ordered[1:], strict=False):
        if nxt.air_date <= prev.air_date:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                f"Эфир «{nxt.kind}» должен быть позже эфира «{prev.kind}»",
            )

    await session.execute(delete(IntakeStage).where(IntakeStage.intake_id == intake_id))
    rows = [
        IntakeStage(
            intake_id=intake_id,
            kind=s.kind,
            air_date=s.air_date,
            air_time=s.air_time,
            task_id=s.task_id,
        )
        for s in ordered
    ]
    session.add_all(rows)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Одно из заданий не существует"
        ) from exc
    return rows


@router.get("/expedition/locks/{element}", response_model=list[AdminExpeditionLockOut])
async def list_expedition_locks(
    element: Element,
    session: Annotated[AsyncSession, Depends(get_session)],
    intake_id: Annotated[int | None, Query()] = None,
) -> list[AdminExpeditionLockOut]:
    """Кто уже ввёл гейт данной стихии — просмотр для `LockDialog` на дашборде
    админа. `intake_id` фильтрует по набору, как и GET /api/admin/users; тариф
    отдаём тем же приёмом (денормализован рядом), чтобы список группировался на
    клиенте без второго запроса."""
    if element not in ELEMENTS:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Unknown element")
    stmt = (
        select(
            ExpeditionLock,
            User.display_name,
            User.intake_id,
            Intake.starts_on,
            Plan.name,
        )
        .join(User, User.id == ExpeditionLock.user_id)
        .outerjoin(Intake, Intake.id == User.intake_id)
        .outerjoin(Plan, Plan.id == User.plan_id)
        .where(ExpeditionLock.element == element)
        .order_by(User.display_name)
    )
    if intake_id is not None:
        stmt = stmt.where(User.intake_id == intake_id)
    rows = await session.execute(stmt)
    return [
        AdminExpeditionLockOut(
            user_id=lock.user_id,
            display_name=display_name,
            intake_id=user_intake_id,
            intake_starts_on=intake_starts_on,
            plan_name=plan_name,
            key_number=lock.key_number,
            hexagram=lock.hexagram,
            created_at=lock.created_at,
        )
        for lock, display_name, user_intake_id, intake_starts_on, plan_name in rows.all()
    ]


@router.get("/plans", response_model=list[PlanOut])
async def list_plans(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[PlanOut]:
    """Все тарифы (включая неактивные — админ должен видеть их, чтобы включить обратно)."""
    stmt = select(Plan).order_by(Plan.price)
    plans = list((await session.execute(stmt)).scalars().all())
    return [
        PlanOut.model_validate(plan).model_copy(
            update={"is_cheap": plan.name == CHEAP_TARIFF_NAME}
        )
        for plan in plans
    ]


@router.post("/plans", response_model=PlanOut, status_code=status.HTTP_201_CREATED)
async def create_plan(
    body: PlanCreateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Plan:
    """Создать тариф. Бот-воронка (ARG-92) читает активные тарифы напрямую из БД."""
    plan = Plan(
        name=body.name,
        price=body.price,
        description=body.description,
        is_active=body.is_active,
        discipline_tracked=body.discipline_tracked,
    )
    session.add(plan)
    await session.flush()
    await session.refresh(plan)
    return plan


@router.patch("/plans/{plan_id}", response_model=PlanOut)
async def update_plan(
    plan_id: int,
    body: PlanUpdateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Plan:
    """Частичное обновление тарифа — цена/название меняются без редеплоя бота."""
    plan = await session.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Тариф не найден")
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(plan, field, value)
    await session.flush()
    await session.refresh(plan)
    return plan


@router.delete("/plans/{plan_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_plan(
    plan_id: int,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Удалить тариф. 409, если на него ещё ссылаются участники/заявки.

    В этом случае деактивируй тариф вместо удаления.
    """
    plan = await session.get(Plan, plan_id)
    if plan is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Тариф не найден")
    await session.delete(plan)
    try:
        await session.flush()
    except IntegrityError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Тариф уже выбран участником — деактивируй вместо удаления",
        ) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/users", response_model=list[AdminUserOut])
async def list_users(
    session: Annotated[AsyncSession, Depends(get_session)],
    intake_id: Annotated[int | None, Query()] = None,
) -> list[AdminUserOut]:
    """Список пользователей с admin-полями. `intake_id` фильтрует по набору.

    Дату старта набора и имя тарифа отдаём рядом с юзером, чтобы админка
    группировала/подписывала список, не сопоставляя его со вторым запросом на
    клиенте (тот же приём, что и с intake_starts_on).
    """
    stmt = (
        select(User, Intake.starts_on, Plan.name)
        .outerjoin(Intake, Intake.id == User.intake_id)
        .outerjoin(Plan, Plan.id == User.plan_id)
        .order_by(User.display_name)
    )
    if intake_id is not None:
        stmt = stmt.where(User.intake_id == intake_id)
    rows = await session.execute(stmt)
    return [
        AdminUserOut.model_validate(user).model_copy(
            update={"intake_starts_on": starts_on, "plan_name": plan_name}
        )
        for user, starts_on, plan_name in rows.all()
    ]


@router.post(
    "/users",
    response_model=AdminCreateUserResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_user(
    body: AdminCreateUserRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AdminCreateUserResponse:
    """Создать юзера. Сервер генерит одноразовый пароль и отдаёт его ОДИН раз.

    Набор обязателен: от его `starts_on` считается окно Динамики участника.
    """
    if await session.get(Intake, body.intake_id) is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Набор не найден")
    if body.plan_id is not None and await session.get(Plan, body.plan_id) is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Тариф не найден")
    one_time_password = generate_one_time_password()
    user = User(
        username=body.username,
        display_name=body.display_name,
        email=body.email,
        role=body.role,
        intake_id=body.intake_id,
        plan_id=body.plan_id,
        password_hash=hash_password(one_time_password),
        must_change_password=True,
    )
    session.add(user)
    try:
        await session.flush()  # получаем id и ловим конфликт уникальности
    except IntegrityError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Username or email already exists",
        ) from exc
    # Auto-create personal channel for new user.
    personal_channel = Room(
        type="channel",
        name=user.display_name,
        is_personal=True,
        created_by=user.id,
    )
    session.add(personal_channel)
    await session.flush()

    return AdminCreateUserResponse(
        id=user.id,
        username=user.username,
        one_time_password=one_time_password,
    )


@router.patch("/users/{user_id}", response_model=UserOut)
async def update_user(
    user_id: int,
    body: AdminUpdateUserRequest,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> User:
    """Частичное обновление юзера: применяем только переданные whitelisted-поля."""
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")

    changes = body.model_dump(exclude_unset=True)
    # Переход «доступ к Каюте закрыт → открыт» — повод уведомить участника (после flush).
    grant_cabin = changes.get("can_access_cabin") is True and not user.can_access_cabin
    # Наблюдатель и админ взаимоисключаемы: у админа полный доступ, наблюдатель —
    # пассивный. Итоговое (с учётом переданных полей) состояние не должно быть «и то, и то».
    # Перевод в другой набор двигает окно Динамики — набор обязан существовать.
    # Отвязать участника от набора через PATCH нельзя: набор обязателен (см. create_user).
    if "intake_id" in changes:
        new_intake_id = changes["intake_id"]
        if new_intake_id is None:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST, "Участника нельзя оставить без набора"
            )
        if await session.get(Intake, new_intake_id) is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Набор не найден")
    # Смена тарифа задним числом (напр. понижение/восстановление существующего
    # аккаунта) — после применения синхронизируем dm-членства с новым рангом в
    # обе стороны (см. resync_dm_memberships_after_plan_change). Дневники/
    # контакты/задачи/КБ по тарифу ничего чинить не требуют — они пересчитываются
    # живьём, кроме уже сданных common-задач, которые остаются видны владельцу и
    # админу независимо от тарифа (assert_task_visible/_completed_common_where).
    plan_changed = "plan_id" in changes and changes["plan_id"] != user.plan_id
    old_plan_id = user.plan_id
    if plan_changed and changes["plan_id"] is not None:
        if await session.get(Plan, changes["plan_id"]) is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "Тариф не найден")
    final_role = changes.get("role", user.role)
    final_observer = changes.get("is_observer", user.is_observer)
    if final_role == "admin" and final_observer:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Админ не может быть наблюдателем — это взаимоисключающие режимы",
        )
    # Навигатор (ARG-110) имеет смысл только у admin — по образцу is_observer выше.
    final_navigator = changes.get("is_navigator", user.is_navigator)
    if final_role != "admin" and final_navigator:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Навигатором может быть только админ",
        )
    # Публичность дневника (см. diary_public на User) имеет смысл только у admin —
    # по тому же образцу.
    final_diary_public = changes.get("diary_public", user.diary_public)
    if final_role != "admin" and final_diary_public:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Публичный дневник может быть только у админа",
        )
    for field, value in changes.items():
        if field in _PATCHABLE_FIELDS:
            setattr(user, field, value)
    if changes:
        user.updated_at = datetime.now(UTC)
    await session.flush()
    if grant_cabin:
        await notify_cabin_granted(session, user.id)
    if plan_changed:
        await resync_dm_memberships_after_plan_change(session, user)
        # Понижение с платного тарифа на самый дешёвый — Междумирье (5 дней на
        # отработку прошлых задач + допзадание, см. docs/LIMBO.md); если юзер уже
        # был в Междумирье, эта же смена его снимает (админ решил вручную).
        await apply_plan_change(session, current_admin, user, old_plan_id)
    return user


@router.post("/users/{user_id}/limbo", response_model=UserOut)
async def send_to_limbo(
    user_id: int,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> User:
    """Явный ручной вход в Междумирье (ARG-132) — из кнопки в AdminDynamics, а
    не как побочный эффект смены тарифа через PATCH /users/{id}. Переиспользует
    тот же `apply_plan_change`, что и PATCH: только источник события другой
    (кнопка «Отправить в Междумирье», а не форма редактирования тарифа).

    Требует, чтобы участник реально понижался (платный тариф → «Наблюдатель») —
    та же логика, что решает `apply_plan_change`; иначе отказ 400, чтобы админ
    не думал, что что-то произошло, когда на самом деле ничего не изменилось.
    """
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")

    old_plan_id = user.plan_id
    cheap_plan_id = await session.scalar(
        select(Plan.id).where(Plan.name == CHEAP_TARIFF_NAME).limit(1)
    )
    if cheap_plan_id is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Самый дешёвый тариф не заведён"
        )
    already_cheap = old_plan_id is not None and await session.scalar(
        select(exists().where(Plan.id == old_plan_id, Plan.name == CHEAP_TARIFF_NAME))
    )
    if old_plan_id is None or already_cheap:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Участник уже на самом дешёвом тарифе или без тарифа — понижать некуда",
        )

    user.plan_id = cheap_plan_id
    user.updated_at = datetime.now(UTC)
    await session.flush()
    await resync_dm_memberships_after_plan_change(session, user)
    await apply_plan_change(session, current_admin, user, old_plan_id)
    # Новый цикл штрафов «до Междумирья» отсчитывается заново (см.
    # late_submissions_count в services/tasks.py) — прошлые поздние сдачи не
    # должны тянуться в следующий заход на восстановленном тарифе.
    user.discipline_reset_at = datetime.now(UTC)
    return user


@router.delete("/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_user(
    user_id: int,
    admin: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Полностью удалить пользователя и его личный след.

    Отказываемся удалять, если юзер владеет ДОЛГОИГРАЮЩИМ/ОБЩИМ контентом (статьи БЗ,
    стикерпаки, события календаря, группы/каналы) — такое нельзя молча стереть, оно
    видно другим. Личный след (членства, состояние прочтения, закрепы, свои сообщения,
    личный канал, DM с любым собеседником) удаляем каскадно в одной транзакции — DM
    двусторонний и без одного из двух участников теряет смысл, поэтому блокером не
    считается.

    Рассчитано на удаление служебных/тестовых учёток. Роутер уже под require_admin.
    """
    if user_id == admin.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Нельзя удалить самого себя")

    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")

    # Долгоиграющий контент блокирует удаление — иначе он «повиснет» или исчезнет у всех.
    blockers: list[str] = []
    if await session.scalar(select(exists().where(KbItem.created_by == user_id))):
        blockers.append("статьи базы знаний")
    if await session.scalar(select(exists().where(Stickerpack.created_by == user_id))):
        blockers.append("стикерпаки")
    if await session.scalar(select(exists().where(CalendarEvent.created_by == user_id))):
        blockers.append("события календаря")
    # Группы/каналы, созданные юзером (не личный канал и не dm — те удалим вместе с ним).
    shared_rooms = await session.scalar(
        select(
            exists().where(
                Room.created_by == user_id,
                Room.is_personal.is_(False),
                Room.type != "dm",
            )
        )
    )
    if shared_rooms:
        blockers.append("группы/каналы")
    if blockers:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Нельзя удалить: пользователь владеет контентом ({', '.join(blockers)}). "
            "Сначала переназначьте или удалите его.",
        )

    # Личный канал юзера (is_personal) удаляем вместе с ним; собираем его id.
    personal_room_ids = list(
        (
            await session.execute(
                select(Room.id).where(
                    Room.created_by == user_id, Room.is_personal.is_(True)
                )
            )
        )
        .scalars()
        .all()
    )
    # DM юзера — по членству, а не created_by (собеседник мог быть создателем).
    dm_room_ids = list(
        (
            await session.execute(
                select(Room.id)
                .join(RoomMember, RoomMember.room_id == Room.id)
                .where(Room.type == "dm", RoomMember.user_id == user_id)
            )
        )
        .scalars()
        .all()
    )
    room_ids_to_drop = personal_room_ids + dm_room_ids

    # id сообщений юзера — нужны, чтобы снять ссылки на них перед удалением.
    msg_ids = list(
        (await session.execute(select(Message.id).where(Message.sender_id == user_id)))
        .scalars()
        .all()
    )

    # Снять FK-ссылки на сообщения удаляемого юзера (закрепы, last_read, вложения, треды).
    if msg_ids:
        await session.execute(
            delete(PinnedMessage).where(PinnedMessage.message_id.in_(msg_ids))
        )
        await session.execute(
            delete(MessageAttachment).where(MessageAttachment.message_id.in_(msg_ids))
        )
        await session.execute(
            update(RoomMember)
            .where(RoomMember.last_read_message_id.in_(msg_ids))
            .values(last_read_message_id=None)
        )
        # Ответы в тредах на корни этого юзера — «отвязываем» (правило плоскости тредов).
        await session.execute(
            update(Message)
            .where(Message.thread_root_id.in_(msg_ids))
            .values(thread_root_id=None)
        )
        await session.execute(delete(Message).where(Message.sender_id == user_id))

    # Закрепы, сделанные юзером, и его членства/состояние чтения.
    await session.execute(delete(PinnedMessage).where(PinnedMessage.pinned_by == user_id))
    await session.execute(delete(RoomMember).where(RoomMember.user_id == user_id))

    # Личный канал и dm юзера: их сообщения, закрепы, членства и сами комнаты.
    if room_ids_to_drop:
        room_msg_ids = list(
            (
                await session.execute(
                    select(Message.id).where(Message.room_id.in_(room_ids_to_drop))
                )
            )
            .scalars()
            .all()
        )
        if room_msg_ids:
            await session.execute(
                delete(MessageAttachment).where(
                    MessageAttachment.message_id.in_(room_msg_ids)
                )
            )
            await session.execute(
                delete(PinnedMessage).where(PinnedMessage.message_id.in_(room_msg_ids))
            )
        await session.execute(
            delete(PinnedMessage).where(PinnedMessage.room_id.in_(room_ids_to_drop))
        )
        await session.execute(
            delete(RoomMember).where(RoomMember.room_id.in_(room_ids_to_drop))
        )
        await session.execute(
            delete(Message).where(Message.room_id.in_(room_ids_to_drop))
        )
        await session.execute(delete(Room).where(Room.id.in_(room_ids_to_drop)))

    # Задачи: свои назначения/сдачи — личный след, как и сообщения выше (не блокер:
    # ARG-92 intake-бот теперь назначает individual-задания автоматически при
    # регистрации, поэтому у любого свежесозданного юзера уже есть task_assignments
    # к моменту, когда /reset может его удалить — без этой чистки FK на
    # task_assignments/task_submissions роняет транзакцию). Комментарии под сдачей
    # могли оставить и другие (ревью админа) — снимаем их тоже, иначе повиснет FK
    # на уже удаляемую сдачу; свои комментарии под ЧУЖИМИ сдачами удаляем отдельно.
    own_assignment_ids = list(
        (
            await session.execute(
                select(TaskAssignment.id).where(TaskAssignment.user_id == user_id)
            )
        )
        .scalars()
        .all()
    )
    own_submission_ids = (
        list(
            (
                await session.execute(
                    select(TaskSubmission.id).where(
                        TaskSubmission.assignment_id.in_(own_assignment_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        if own_assignment_ids
        else []
    )
    await session.execute(
        delete(TaskComment).where(
            or_(
                TaskComment.author_id == user_id,
                TaskComment.submission_id.in_(own_submission_ids),
            )
        )
    )
    if own_submission_ids:
        await session.execute(
            delete(TaskSubmissionMedia).where(
                TaskSubmissionMedia.submission_id.in_(own_submission_ids)
            )
        )
        await session.execute(
            delete(TaskSubmission).where(TaskSubmission.id.in_(own_submission_ids))
        )
    await session.execute(delete(TaskAssignment).where(TaskAssignment.user_id == user_id))

    # Медиа, загруженные юзером. Снимаем его аватар (media_assets.created_by NOT NULL,
    # обнулить нельзя — только удалить актив). Удаляем лишь те активы, что больше
    # НИКЕМ не используются: оставшиеся FK-ссылки (чужие сообщения/БЗ/стикеры) —
    # защитная сеть, которая корректно откатит транзакцию, если что-то ещё висит.
    user.avatar_media_id = None
    await session.flush()
    referenced: CompoundSelect[tuple[Any]] = union(
        select(MessageAttachment.media_asset_id),
        select(KbItemMedia.media_asset_id),
        select(Sticker.image_media_id).where(Sticker.image_media_id.isnot(None)),
        select(User.avatar_media_id).where(User.avatar_media_id.isnot(None)),
    )
    await session.execute(
        delete(MediaAsset).where(
            MediaAsset.created_by == user_id,
            MediaAsset.id.notin_(referenced.scalar_subquery()),
        )
    )

    await session.delete(user)
    await session.flush()


@router.get("/dynamics", response_model=AdminDynamicsOut)
async def admin_dynamics(
    session: Annotated[AsyncSession, Depends(get_session)],
    intake_id: Annotated[list[int] | None, Query()] = None,
    plan_id: Annotated[list[int] | None, Query()] = None,
) -> AdminDynamicsOut:
    """Сводка + динамика ДЗ участников. `intake_id`/`plan_id` (можно несколько
    каждый) режут по набору(ам)/тарифу(ам).

    Без параметра — все наборы/тарифы сразу. Сводные счётчики считаются по той же
    выборке, что и список: фильтр меняет и её.
    """
    return await get_all_dynamics(session, intake_id, plan_id)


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
        created_by=current_admin.id,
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
    attachments = (await resolve_task_attachments(session, [clone.id])).get(clone.id, [])
    plan_ids = list(
        (
            await session.scalars(
                select(TaskPlan.plan_id)
                .where(TaskPlan.task_id == clone.id)
                .order_by(TaskPlan.plan_id)
            )
        ).all()
    )
    return TaskOut(
        id=clone.id,
        type=clone.type,
        title=clone.title,
        body=clone.body,
        kb_item_id=clone.kb_item_id,
        pair_id=clone.pair_id,
        deadline_at=clone.deadline_at,
        publish_at=clone.publish_at,
        is_draft=clone.is_draft,
        created_by=clone.created_by,
        created_at=clone.created_at,
        attachments=attachments,
        playlist=(
            (await resolve_playlists(session, [clone.playlist_id])).get(clone.playlist_id)
            if clone.playlist_id is not None
            else None
        ),
        intake_id=clone.intake_id,
        plan_ids=plan_ids,
        source_task_id=clone.source_task_id,
    )


@router.get("/dynamics/{user_id}/days", response_model=list[RecentDay])
async def admin_dynamics_user_days(
    user_id: int,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[RecentDay]:
    """Полный период экспедиции одного участника — раскрытие карточки по клику
    (список `/dynamics` отдаёт только ±окно вокруг сегодня)."""
    return await get_admin_user_days(session, user_id)


@router.post("/dynamics/credit", response_model=AdminDynamicsOut)
async def admin_credit_day(
    body: AdminCreditRequest,
    admin: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> AdminDynamicsOut:
    """Вручную зачесть (или снять зачёт) день пользователю. Возвращает свежую динамику."""
    if body.credited:
        await credit_day(session, body.user_id, body.date, granted_by=admin.id)
    else:
        await uncredit_day(session, body.user_id, body.date)
    return await get_all_dynamics(session)


# ─── Структура дневника (задания) ───────────────────────────────────────────

@router.get("/journal/programs", response_model=list[JournalProgramOut])
async def admin_list_programs(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[JournalProgramOut]:
    """Все задания дневника с разделами (по возрастанию даты старта)."""
    return await list_programs(session)


@router.post("/journal/programs", response_model=JournalProgramOut, status_code=201)
async def admin_create_program(
    body: JournalProgramIn,
    admin: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> JournalProgramOut:
    """Создать новое задание (версию структуры), действующее с `starts_on`."""
    return await create_program(session, body, created_by=admin.id)


@router.patch("/journal/programs/{program_id}", response_model=JournalProgramOut)
async def admin_update_program(
    program_id: int,
    body: JournalProgramUpdate,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> JournalProgramOut:
    """Изменить задание. Замена набора разделов у прошлого/активного задания
    пересчитает те дни — фронтенд предупреждает об этом."""
    return await update_program(session, program_id, body)


@router.delete("/journal/programs/{program_id}", status_code=204)
async def admin_delete_program(
    program_id: int,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Удалить задание (кроме самого раннего)."""
    await delete_program(session, program_id)


@router.get("/feedback", response_model=FeedbackListOut)
async def list_feedback(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> FeedbackListOut:
    """Все обращения из раздела «Поддержка»: сначала новые. + счётчик неразобранных."""
    rows = (
        await session.execute(
            select(Feedback, User.display_name)
            .outerjoin(User, User.id == Feedback.user_id)
            .order_by(Feedback.id.desc())
        )
    ).all()
    items = [
        FeedbackOut(
            id=f.id,
            kind=f.kind,
            body=f.body,
            user_id=f.user_id,
            user_name=user_name,
            created_at=f.created_at,
            resolved_at=f.resolved_at,
        )
        for f, user_name in rows
    ]
    unresolved = (
        await session.execute(
            select(func.count())
            .select_from(Feedback)
            .where(Feedback.resolved_at.is_(None))
        )
    ).scalar_one()
    return FeedbackListOut(items=items, unresolved_count=unresolved)


@router.patch("/feedback/{feedback_id}", status_code=status.HTTP_204_NO_CONTENT)
async def resolve_feedback(
    feedback_id: int,
    body: FeedbackResolveRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Отметить обращение разобранным (resolved=True) или вернуть в работу."""
    fb = await session.get(Feedback, feedback_id)
    if fb is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Feedback not found"
        )
    fb.resolved_at = datetime.now(UTC) if body.resolved else None
    await session.flush()


@router.post(
    "/notifications/broadcast", status_code=status.HTTP_202_ACCEPTED
)
async def broadcast_notification(
    body: AdminBroadcastRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> dict[str, int]:
    """Разослать уведомление всем пользователям (in-app лента + native push).

    Push уходит только тем, у кого включён тумблер `admin`; in-app-строку в ленте
    получают все. Возвращает число адресатов.
    """
    recipients = await broadcast_admin(session, body.title.strip(), body.body.strip())
    return {"recipients": recipients}


@router.get("/notifications/prefs", response_model=NotifPrefsOverviewOut)
async def notification_prefs_overview(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> NotifPrefsOverviewOut:
    """Обзор «у кого включены уведомления»: настройки + число устройств на юзера."""
    users = (
        await session.execute(
            select(User.id, User.display_name, User.settings).order_by(
                User.display_name
            )
        )
    ).tuples().all()

    # Число активных push-подписок на пользователя (одним запросом).
    device_rows = (
        await session.execute(
            select(PushSubscription.user_id, func.count())
            .select_from(PushSubscription)
            .group_by(PushSubscription.user_id)
        )
    ).all()
    devices_by_uid = {uid: cnt for uid, cnt in device_rows}

    items = []
    for uid, display_name, user_settings in users:
        prefs = resolved_prefs(user_settings)
        items.append(
            UserNotifPrefsOut(
                user_id=uid,
                display_name=display_name,
                push_enabled=prefs["push_enabled"],
                dm=prefs["dm"],
                reply=prefs["reply"],
                news=prefs["news"],
                mention=prefs["mention"],
                admin=prefs["admin"],
                devices=devices_by_uid.get(uid, 0),
            )
        )
    return NotifPrefsOverviewOut(items=items)


# --- выпускная анкета экспедиции ---------------------------------------


@router.get("/survey", response_model=SurveyOverviewOut)
async def survey_overview(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> SurveyOverviewOut:
    """Кому показана анкета, кто её сдал и что ответил — одной таблицей.

    Форму отдаём вместе со строками: админка подписывает ответы по канону, а не
    по своей копии вопросов. Тариф/поток денормализуем сюда же (тот же приём,
    что и `list_users`) — админка фильтрует и группирует без второго запроса.
    """
    rows = (
        await session.execute(
            select(User, SurveyResponse, Intake.starts_on, Plan.name)
            .outerjoin(SurveyResponse, SurveyResponse.user_id == User.id)
            .outerjoin(Intake, Intake.id == User.intake_id)
            .outerjoin(Plan, Plan.id == User.plan_id)
            .where(User.role != "admin")
            .order_by(User.display_name)
        )
    ).all()

    # Гейт артефакта (ARG-159/ARG-162): сколько из обязательных заданий, зафикси-
    # рованных снимком на момент сдачи анкеты, уже принято — считаем одним батчем
    # на все строки, а не запросом на человека (пачка может быть в сотню людей).
    required_by_user: dict[int, list[int]] = {
        user.id: response.required_task_ids
        for user, response, _, _ in rows
        if response is not None and response.required_task_ids
    }
    all_required_ids = {tid for ids in required_by_user.values() for tid in ids}
    titles_by_task: dict[int, str] = {}
    accepted_by_user: dict[int, set[int]] = {}
    if all_required_ids:
        titles_by_task = dict(
            (
                await session.execute(
                    select(Task.id, Task.title).where(
                        Task.id.in_(all_required_ids), Task.deleted_at.is_(None)
                    )
                )
            ).all()
        )
        accepted_rows = await session.execute(
            select(TaskAssignment.user_id, TaskAssignment.task_id).where(
                TaskAssignment.user_id.in_(required_by_user.keys()),
                TaskAssignment.task_id.in_(all_required_ids),
                TaskAssignment.status == "accepted",
            )
        )
        for uid, tid in accepted_rows.all():
            accepted_by_user.setdefault(uid, set()).add(tid)

    items = []
    for user, response, starts_on, plan_name in rows:
        required_ids = required_by_user.get(user.id, [])
        accepted_ids = accepted_by_user.get(user.id, set())
        pending = [
            PendingGraduationTaskOut(id=tid, title=titles_by_task[tid])
            for tid in required_ids
            if tid not in accepted_ids and tid in titles_by_task
        ]
        items.append(
            SurveyRowOut(
                user_id=user.id,
                username=user.username,
                display_name=user.display_name,
                invited=user.survey_required or response is not None,
                completed_at=response.created_at if response else None,
                publish_consent=bool(response and response.publish_consent),
                has_gift=user.survey_gift_asset_id is not None,
                gift_asset_id=user.survey_gift_asset_id,
                answers=response.answers if response else None,
                version=response.version if response else None,
                plan_id=user.plan_id,
                plan_name=plan_name,
                intake_id=user.intake_id,
                intake_starts_on=starts_on,
                mandatory_total=(
                    len(required_ids) if response is not None and required_ids else None
                ),
                mandatory_pending=pending,
            )
        )
    return SurveyOverviewOut(
        form=question_form(),
        rows=items,
        invited_count=sum(1 for i in items if i.invited),
        completed_count=sum(1 for i in items if i.completed_at is not None),
    )


@router.post("/survey/invite", status_code=status.HTTP_204_NO_CONTENT)
async def invite_to_survey(
    body: SurveyInviteRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Показать анкету перечисленным участникам — платформа для них закрывается.

    Тем, кто анкету уже сдал, флаг не поднимаем: сдавать её можно один раз, иначе
    человек упрётся в 409 и останется заперт.
    """
    already_done = (
        (
            await session.execute(
                select(SurveyResponse.user_id).where(
                    SurveyResponse.user_id.in_(body.user_ids)
                )
            )
        )
        .scalars()
        .all()
    )
    targets = set(body.user_ids) - set(already_done)
    if not targets:
        return
    await session.execute(
        update(User)
        .where(User.id.in_(targets), User.role != "admin")
        .values(survey_required=True)
    )
    await session.flush()


@router.delete("/survey/invite/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def cancel_survey_invite(
    user_id: int,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Снять блокировку с человека, не дожидаясь анкеты."""
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    user.survey_required = False
    await session.flush()


@router.patch("/survey/gift/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def set_survey_gift(
    user_id: int,
    body: SurveyGiftRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Привязать участнику его личную книгу (media_asset_id) или отвязать (null)."""
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    if body.media_asset_id is not None:
        asset = await session.get(MediaAsset, body.media_asset_id)
        if asset is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Media asset not found")
    user.survey_gift_asset_id = body.media_asset_id
    await session.flush()


# --- клуб «Факел» (ARG-54) ----------------------------------------------


@router.get("/torch", response_model=TorchOverviewOut)
async def torch_overview(
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TorchOverviewOut:
    """Выпускники потоков с доступным Гротом и текущий текст заглушки."""
    users = (
        await session.execute(
            select(User)
            .outerjoin(Intake, Intake.id == User.intake_id)
            .where(
                User.role != "admin",
                User.graduated_at.is_not(None),
                Intake.torch_hidden.is_not(True),
            )
            .order_by(User.display_name)
        )
    ).scalars().all()
    admins = (
        await session.execute(
            select(User).where(User.role == "admin").order_by(User.display_name)
        )
    ).scalars().all()
    settings = await get_or_create_torch_settings(session)
    return TorchOverviewOut(
        rows=[
            TorchRowOut(
                user_id=user.id,
                username=user.username,
                display_name=user.display_name,
                torch_unlocked=user.torch_unlocked,
                torch_applied_at=user.torch_applied_at,
            )
            for user in users
        ],
        stub_text=settings.stub_text,
        admin_user_id=settings.admin_user_id,
        admin_candidates=[
            TorchAdminCandidateOut(user_id=a.id, display_name=a.display_name) for a in admins
        ],
    )


@router.post("/torch/grant", status_code=status.HTTP_204_NO_CONTENT)
async def grant_torch(
    body: TorchGrantRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Открыть клуб перечисленным выпускникам: тумблер + членство в общей комнате."""
    users = (
        await session.execute(
            select(User).outerjoin(Intake, Intake.id == User.intake_id).where(
                User.id.in_(body.user_ids),
                User.role != "admin",
                User.graduated_at.is_not(None),
                Intake.torch_hidden.is_not(True),
            )
        )
    ).scalars().all()
    for user in users:
        await grant_torch_access(session, user)


@router.delete("/torch/grant/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def revoke_torch(
    user_id: int,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Закрыть клуб: снять тумблер и убрать из комнаты (историю не трогаем)."""
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    await revoke_torch_access(session, user)


@router.patch("/torch/stub", status_code=status.HTTP_204_NO_CONTENT)
async def update_torch_stub(
    body: TorchStubUpdateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Обновить общий текст заглушки (один на всех закрытых)."""
    settings = await get_or_create_torch_settings(session)
    settings.stub_text = body.stub_text
    await session.flush()


@router.patch("/torch/admin", status_code=status.HTTP_204_NO_CONTENT)
async def update_torch_admin(
    body: TorchAdminUpdateRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Назначить администратора Факела (ARG-158) — с кем сводит кнопка «Подать
    заявку» на гейте. `admin_user_id: null` снимает назначение (кнопка на гейте
    пропадает)."""
    if body.admin_user_id is not None:
        admin = await session.get(User, body.admin_user_id)
        if admin is None or admin.role != "admin":
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Admin user not found")
    settings = await get_or_create_torch_settings(session)
    settings.admin_user_id = body.admin_user_id
    await session.flush()
