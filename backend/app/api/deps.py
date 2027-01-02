"""Зависимости авторизации.

Авторизация проверяется на КАЖДОМ запросе на сервере (CLAUDE.md п.1). Цепочка:
get_current_user (валидный access + существующий юзер)
  -> get_current_active_user (+ временный пароль уже сменён)
    -> require_admin (+ роль admin).
"""
from typing import Annotated

import jwt
from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.context import set_current_user_id
from app.core.security import ACCESS_TOKEN_TYPE, decode_token
from app.db.session import get_session
from app.models.intake import ExpeditionSession
from app.models.user import User
from app.services.chat_access import chat_access
from app.services.graduation import assert_not_graduated
from app.services.limbo import resolve_limbo

bearer = HTTPBearer()

_CREDENTIALS_ERROR = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Invalid or expired token",
    headers={"WWW-Authenticate": "Bearer"},
)


async def get_authenticated_user(
    request: Request,
    creds: Annotated[HTTPAuthorizationCredentials, Depends(bearer)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> User:
    """Декодирует access-токен и загружает пользователя. Любая ошибка -> 401."""
    try:
        payload = decode_token(creds.credentials)
    except jwt.PyJWTError as exc:
        raise _CREDENTIALS_ERROR from exc

    if payload.get("type") != ACCESS_TOKEN_TYPE:
        raise _CREDENTIALS_ERROR
    sub = payload.get("sub")
    if sub is None:
        raise _CREDENTIALS_ERROR

    user = await session.get(User, int(sub))
    if user is None:
        raise _CREDENTIALS_ERROR
    # С этого момента запрос опознан — лог наблюдаемости сможет назвать пользователя.
    sid = payload.get("sid")
    request.state.expedition_sid = sid if isinstance(sid, str) else None
    set_current_user_id(user.id)
    return user


async def get_current_user(
    request: Request,
    user: Annotated[User, Depends(get_authenticated_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> User:
    sid = request.state.expedition_sid
    if settings.expedition_communications_enabled:
        path = request.url.path
        chat_paths = ("/api/rooms", "/api/media", "/api/torch", "/api/users/contacts")
        if path.startswith(chat_paths):
            revision = request.headers.get("X-Participation-Revision")
            session.info["chat_credentials"] = (sid, revision)
            # Match the participation -> legacy lock order used when switching.
            await chat_access(session, user)
    if user.role == "admin" and sid:
        # Hold a shared lock through commit. A switch takes an exclusive lock and
        # therefore cannot overtake an already accepted mutation.
        switching = request.url.path == "/api/admin/expedition-context"
        stmt = select(ExpeditionSession).where(
            ExpeditionSession.sid == sid, ExpeditionSession.user_id == user.id,
        )
        write = request.method not in {"GET", "HEAD", "OPTIONS"}
        if write:
            stmt = stmt.with_for_update(read=not switching)
        context = await session.scalar(stmt)
        if context:
            session.info.update(expedition_intake_id=context.intake_id, expedition_viewer=user.id)
            revision = request.headers.get("X-Expedition-Revision")
            if write and revision != context.revision:
                raise HTTPException(409, "Экспедиция изменилась. Откройте раздел заново.")
    return user


def require_active_account(user: User) -> None:
    if user.must_change_password:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Password change required")
    if user.survey_required:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Survey required")


async def get_current_active_user(
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> User:
    """Юзер обязан сменить временный пароль перед работой с платформой.

    Здесь же второй барьер — выпускная анкета: пока админ ждёт её от человека
    (`survey_required`), платформа закрыта целиком. Эндпоинты самой анкеты и
    `/api/auth/me` сидят на `get_current_user`, поэтому остаются доступны.

    Заодно — ленивая проверка Междумирья (`resolve_limbo`, см. services/limbo.py):
    в проекте нет ни одного планировщика, все дедлайны считаются по факту
    следующего запроса (тот же приём, что и у 28-дневного окна Динамики). Дешёво
    для всех, у кого `limbo_deadline_at IS NULL` — один сравнение колонки.
    """
    require_active_account(user)
    await resolve_limbo(session, user)
    return user


async def require_admin(
    user: Annotated[User, Depends(get_current_active_user)],
) -> User:
    if user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin role required",
        )
    return user


async def require_not_graduated(
    user: Annotated[User, Depends(get_current_active_user)],
) -> User:
    """Доступ к Динамике до выпуска.

    Выпускник (`graduated_at`, ставится отправкой выпускной анкеты) закончил
    экспедицию — Динамика для него исчезает целиком. У админа она остаётся: обзор
    в панели обращается к сервису Динамики напрямую.
    """
    assert_not_graduated(user)
    return user


async def require_cabin_access(
    user: Annotated[User, Depends(get_current_active_user)],
) -> User:
    """Доступ к личному разделу «Каюта». По умолчанию закрыт — админ выдаёт флаг
    can_access_cabin. Админ имеет доступ всегда."""
    if not user.can_access_cabin and user.role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Cabin access not granted",
        )
    return user


async def require_cabin_review(
    user: Annotated[User, Depends(get_current_active_user)],
) -> User:
    """Read-only cabin review; participant scope is enforced in SQL."""
    if user.role != "admin" and (
        not user.can_view_cabin_entries or user.intake_id is None
    ):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Cabin review access not granted")
    return user
