"""Создание и административное обновление пользователей."""
from datetime import UTC, datetime

from fastapi import HTTPException, status
from sqlalchemy import exists, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import generate_one_time_password, hash_password
from app.models.domain_catalog import ExpeditionPlan
from app.models.intake import Intake
from app.models.membership import Membership, Participant
from app.models.plan import Plan
from app.models.room import Room
from app.models.user import User
from app.schemas.user import AdminCreateUserRequest, AdminUpdateUserRequest
from app.services.limbo import apply_plan_change
from app.services.notifications import notify_cabin_granted
from app.services.rooms import resync_dm_memberships_after_plan_change
from app.services.visibility import CHEAP_TARIFF_NAME

_PATCHABLE_FIELDS = {
    "can_create_groups",
    "can_access_cabin",
    "can_view_cabin_entries",
    "is_navigator",
    "diary_public",
    "role",
    "intake_id",
    "plan_id",
}


async def provision_user(
    session: AsyncSession, body: AdminCreateUserRequest, *, create_personal_channel: bool = True
) -> tuple[User, str]:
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
    if create_personal_channel:
        personal_channel = Room(
            type="channel",
            name=user.display_name,
            is_personal=True,
            created_by=user.id,
        )
        session.add(personal_channel)
        await session.flush()

    return user, one_time_password


async def enroll_participant(
    session: AsyncSession,
    *,
    user_id: int,
    expedition_id: int,
    plan_id: int,
    allow_inactive_plan: bool = False,
) -> tuple[Participant, ExpeditionPlan]:
    """Add participation in the caller's transaction, serialized per account."""
    user = await session.get(User, user_id, with_for_update=True)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Аккаунт не найден")

    plan = await session.scalar(
        select(ExpeditionPlan)
        .where(ExpeditionPlan.id == plan_id, ExpeditionPlan.expedition_id == expedition_id)
        .with_for_update(read=True)
    )
    if plan is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Тариф не принадлежит экспедиции")

    membership = await session.scalar(
        select(Membership).where(
            Membership.user_id == user_id, Membership.expedition_id == expedition_id
        ).with_for_update()
    )
    if membership is not None and not membership.is_active:
        raise HTTPException(status.HTTP_409_CONFLICT, "Членство отключено")
    participant = await session.get(Participant, membership.id) if membership else None
    if participant is not None and participant.plan_id is not None:
        if participant.plan_id != plan_id:
            raise HTTPException(status.HTTP_409_CONFLICT, "Участие уже оформлено с другим тарифом")
        return participant, plan
    if not plan.is_active and not allow_inactive_plan:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Тариф неактивен")
    if membership is None:
        membership = Membership(user_id=user_id, expedition_id=expedition_id, is_active=True)
        session.add(membership)
        await session.flush()
    if participant is None:
        participant = Participant(membership_id=membership.id, enrolled_at=datetime.now(UTC))
        session.add(participant)
    participant.expedition_id = expedition_id
    participant.plan_id = plan.id
    await session.flush()
    return participant, plan


async def update_user(
    session: AsyncSession, user_id: int, body: AdminUpdateUserRequest, current_admin: User
) -> User:
    """Частичное обновление юзера: применяем только переданные whitelisted-поля."""
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")

    changes = body.model_dump(exclude_unset=True)
    # Переход «доступ к Каюте закрыт → открыт» — повод уведомить участника (после flush).
    grant_cabin = changes.get("can_access_cabin") is True and not user.can_access_cabin
    # Перевод в другой набор двигает окно Динамики — набор обязан существовать.
    # Отвязать участника от набора через PATCH нельзя: набор обязателен (см. provision_user).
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
        await _apply_user_plan_change(session, current_admin, user, old_plan_id)
    return user


async def send_to_limbo(
    session: AsyncSession, user_id: int, current_admin: User
) -> User:
    """Вручную понизить тариф участника и запустить новый цикл Междумирья."""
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
    await _apply_user_plan_change(session, current_admin, user, old_plan_id)
    # Новый цикл штрафов «до Междумирья» отсчитывается заново (см.
    # late_submissions_count в services/tasks/progress.py) — прошлые поздние сдачи не
    # должны тянуться в следующий заход на восстановленном тарифе.
    user.discipline_reset_at = datetime.now(UTC)
    return user


async def _apply_user_plan_change(
    session: AsyncSession, admin: User, user: User, old_plan_id: int | None
) -> None:
    await resync_dm_memberships_after_plan_change(session, user)
    await apply_plan_change(session, admin, user, old_plan_id)
