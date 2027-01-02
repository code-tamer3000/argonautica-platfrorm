"""Директория пользователей (§4.2): список, контакты для «начать чат», профиль.

Платформа закрытая — `GET /api/users` отдаёт ВСЕХ (имена/аватары/тарифы), это
lookup-таблица для рендера уже видимых сообщений/задач/КБ, не ростер (используется
в 15+ местах фронта — сужать её нельзя, сломает рендер чужих отправителей). Ростер
кандидатов для DM/группы — отдельный, каскадно фильтрованный `GET /api/users/contacts`
(ARG-110). Свой профиль редактируется в `api/auth.py` (`/api/auth/me`). Аватар —
подписанный media-URL (если задан) или legacy `avatar_url`.
"""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.core.redis import redis_client
from app.db.session import get_session
from app.models.plan import Plan
from app.models.user import User
from app.schemas.user import PublicUserOut
from app.services.chat_access import chat_access
from app.services.chat_contacts import can_contact, expedition_contacts
from app.services.media import presign_asset_urls
from app.services.users import avatar_url as _avatar
from app.services.users import plan_names as _plan_names
from app.services.visibility import (
    CHEAP_TARIFF_NAME,
    cohort_plan_ranks,
    contact_visible,
    is_intake_navigator,
    user_rank,
)

router = APIRouter(prefix="/api/users", tags=["users"])


def _public_out(
    user: User, avatar_url: str | None, plan_names: dict[int, str]
) -> PublicUserOut:
    return PublicUserOut(
        id=user.id,
        username=user.username,
        display_name=user.display_name,
        avatar_url=avatar_url,
        bio=user.bio,
        role=user.role,
        plan_id=user.plan_id,
        plan_name=plan_names.get(user.plan_id) if user.plan_id is not None else None,
    )


@router.get("", response_model=list[PublicUserOut])
async def list_users(
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[PublicUserOut]:
    """Все пользователи платформы — lookup для рендера (см. модуль). НЕ ростер
    «начать чат»: тот эндпоинт — `GET /api/users/contacts`."""
    users = list(
        (await session.execute(select(User).order_by(User.display_name)))
        .scalars()
        .all()
    )
    media_ids = {u.avatar_media_id for u in users if u.avatar_media_id is not None}
    signed = await presign_asset_urls(session, media_ids)
    plan_names = await _plan_names(session, users)
    return [_public_out(u, _avatar(u, signed), plan_names) for u in users]


@router.get("/contacts", response_model=list[PublicUserOut])
async def list_contacts(
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    intake_id: Annotated[int | None, Query()] = None,
    navigators_only: Annotated[bool, Query()] = False,
) -> list[PublicUserOut]:
    """Ростер кандидатов для «начать чат»/группу (ARG-110) — каскадная видимость
    по рангу тарифа внутри потока, не плоский список всей платформы.

    Участник: свой intake_id (клиентский `intake_id` игнорируется — не доверяем
    id с клиента, п.1 CLAUDE.md), видит участников своего потока с рангом тарифа
    <= своему, плюс навигаторов/топ-2-доступных админов. Admin: полный список
    выбранного `intake_id` (сессионный фильтр `adminCurrentIntakeId` фронта, не
    новое ограничение — админ как и раньше имеет полный доступ); без параметра —
    вся платформа. Отдаём отсортированными по рангу тарифа (по возрастанию), но
    держатели самого дешёвого тарифа (наблюдатели) — отдельным блоком перед
    админами, а не по рангу — фронт группирует секции по соседним элементам,
    не пересчитывая порядок сам.
    """
    access = await chat_access(session, current_user)
    if access is not None:
        if intake_id is not None and intake_id != access.expedition_id:
            raise HTTPException(403, "Expedition unavailable.")
        contacts, scoped_ranks = await expedition_contacts(session, access.expedition_id)
        visible = [
            contact for user_id, contact in contacts.items()
            if user_id != current_user.id and can_contact(access, contact, scoped_ranks)
            and (
                (not navigators_only and access.graduated_at is None) or contact.is_navigator
            )
        ]
        visible.sort(key=lambda c: (
            c.sort_group, scoped_ranks.get(c.plan_id, 0) if c.plan_id is not None else 0,
            c.user.display_name,
        ))
        signed = await presign_asset_urls(
            session,
            {c.user.avatar_media_id for c in visible if c.user.avatar_media_id is not None},
        )
        return [
            _public_out(c.user, _avatar(c.user, signed), {}).model_copy(update={
                "role": "admin" if c.is_admin else "participant",
                "plan_id": c.plan_id,
                "plan_name": c.plan_name,
            })
            for c in visible
        ]

    if current_user.role == "admin":
        stmt = select(User).where(User.id != current_user.id)
        if intake_id is not None:
            stmt = stmt.where(User.intake_id == intake_id)
        candidates = list((await session.execute(stmt)).scalars().all())
        ranks = await cohort_plan_ranks(session, intake_id) if intake_id is not None else {}
    else:
        candidates_all = list(
            (
                await session.execute(
                    select(User).where(User.intake_id == current_user.intake_id)
                )
            )
            .scalars()
            .all()
        )
        ranks = await cohort_plan_ranks(session, current_user.intake_id)
        candidates = [
            u for u in candidates_all if contact_visible(current_user, u, ranks)
        ]

    if navigators_only:
        candidates = [u for u in candidates if is_intake_navigator(current_user, u)]

    # Админы — отдельным хвостовым блоком (роль, не ранг тарифа), иначе безтарифный
    # админ и безтарифный участник (оба ранга 0) перемешались бы по алфавиту.
    # Держатели самого дешёвого тарифа (наблюдатели) — отдельным блоком перед
    # админами, тем же приёмом, что и ростер Argonauts (`_roster`).
    cheap_plan_ids = set(
        (
            await session.execute(select(Plan.id).where(Plan.name == CHEAP_TARIFF_NAME))
        )
        .scalars()
        .all()
    )
    candidates.sort(
        key=lambda u: (
            2 if u.role == "admin" else (1 if u.plan_id in cheap_plan_ids else 0),
            user_rank(u, ranks),
            u.display_name,
        )
    )
    media_ids = {u.avatar_media_id for u in candidates if u.avatar_media_id is not None}
    signed = await presign_asset_urls(session, media_ids)
    plan_names = await _plan_names(session, candidates)
    return [_public_out(u, _avatar(u, signed), plan_names) for u in candidates]


@router.get("/presence", response_model=list[int])
async def get_online_users(
    current_user: Annotated[User, Depends(get_current_active_user)],
) -> list[int]:
    """Текущий снепшот онлайн-пользователей из Redis (для первичной загрузки)."""
    members = await redis_client.smembers("presence:online")
    return [int(m) for m in members]


@router.get("/{user_id}", response_model=PublicUserOut)
async def get_user(
    user_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> PublicUserOut:
    """Публичный профиль пользователя."""
    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    media_ids = {user.avatar_media_id} if user.avatar_media_id is not None else set()
    signed = await presign_asset_urls(session, media_ids)
    plan_names = await _plan_names(session, [user])
    return _public_out(user, _avatar(user, signed), plan_names)
