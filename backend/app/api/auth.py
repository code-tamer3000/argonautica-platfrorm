"""Эндпоинты аутентификации: login / refresh / logout / change-password / me."""
from datetime import UTC, datetime
from typing import Annotated

import jwt
from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import (
    get_authenticated_user,
    get_current_active_user,
    get_current_user,
    require_active_account,
)
from app.core.config import settings
from app.core.security import (
    REFRESH_TOKEN_TYPE,
    decode_token,
    hash_password,
    needs_rehash,
    verify_password,
)
from app.db.session import get_session
from app.models.intake import Intake
from app.models.media import MediaAsset
from app.models.user import User
from app.schemas.auth import (
    AvailableParticipationOut,
    ChangePasswordRequest,
    CommunicationsContextOut,
    LoginRequest,
    LogoutRequest,
    MeOut,
    ParticipationContextOut,
    ParticipationListOut,
    ParticipationSelection,
    ParticipationsOut,
    RecoveryLinkOut,
    RefreshRequest,
    TokenPair,
)
from app.schemas.user import ProfileUpdateRequest, UserOut
from app.services.auth import issue_token_pair, refresh_is_valid, revoke_refresh
from app.services.chat_access import load_chat_access
from app.services.expedition_access import list_accessible_expeditions
from app.services.limbo import resolve_limbo
from app.services.media import presign_asset_urls
from app.services.participation_session import (
    get_participation_context,
    switch_participation,
    sync_legacy_participation,
)
from app.services.ratelimit import client_ip, enforce_rate_limit
from app.services.visibility import is_cheap_tariff

router = APIRouter(prefix="/api/auth", tags=["auth"])

_INVALID_CREDENTIALS = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Invalid username or password",
)
_INVALID_REFRESH = HTTPException(
    status_code=status.HTTP_401_UNAUTHORIZED,
    detail="Invalid or expired refresh token",
)


@router.get("/recovery-link", response_model=RecoveryLinkOut)
async def recovery_link() -> RecoveryLinkOut:
    """Ссылка «Забыли пароль?» на экране логина → чат с intake-ботом (ARG-167).

    Публичный (экран логина без токена); отдаёт только username бота из конфигурации —
    не секрет. Пусто → фронт прячет ссылку.

    `?start=forgot_password`: с параметром Telegram сам шлёт боту `/start …` при открытии
    чата, и человек сразу видит сервисный режим, а не пустой чат. Бот ловит любой
    `/start …` как обычный `/start` — отдельной логики под параметр нет.
    """
    username = settings.telegram_intake_bot_username.strip().lstrip("@")
    if not username:
        return RecoveryLinkOut(url=None)
    return RecoveryLinkOut(url=f"https://t.me/{username}?start=forgot_password")


@router.post("/login", response_model=TokenPair)
async def login(
    body: LoginRequest,
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
) -> TokenPair:
    # Анти-брутфорс/DoS: лимит попыток входа с одного IP (§6.6).
    await enforce_rate_limit(
        f"rl:login:{client_ip(request)}", settings.rate_limit_login_per_minute
    )
    user = (
        await session.execute(select(User).where(User.username == body.username))
    ).scalar_one_or_none()
    # Один и тот же ответ для «нет юзера» и «неверный пароль» — без энумерации.
    if user is None or not verify_password(user.password_hash, body.password):
        raise _INVALID_CREDENTIALS
    # Параметры argon2 устарели — прозрачно перехешируем при успешном входе.
    if needs_rehash(user.password_hash):
        user.password_hash = hash_password(body.password)
    return await issue_token_pair(user.id)


@router.post("/refresh", response_model=TokenPair)
async def refresh(body: RefreshRequest) -> TokenPair:
    try:
        payload = decode_token(body.refresh_token)
    except jwt.PyJWTError as exc:
        raise _INVALID_REFRESH from exc
    if payload.get("type") != REFRESH_TOKEN_TYPE:
        raise _INVALID_REFRESH
    jti, sub = payload.get("jti"), payload.get("sub")
    if not jti or sub is None or not await refresh_is_valid(jti):
        raise _INVALID_REFRESH
    # Ротация: гасим предъявленный refresh и выдаём новую пару.
    await revoke_refresh(jti)
    return await issue_token_pair(int(sub), payload.get("sid") or jti)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(body: LogoutRequest) -> Response:
    # Не валим запрос на битом токене — logout идемпотентен.
    try:
        payload = decode_token(body.refresh_token)
        jti = payload.get("jti")
    except jwt.PyJWTError:
        jti = None
    if jti:
        await revoke_refresh(jti)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/change-password", status_code=status.HTTP_204_NO_CONTENT)
async def change_password(
    body: ChangePasswordRequest,
    # Намеренно get_current_user (не active): доступно при must_change_password.
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    if not verify_password(user.password_hash, body.current_password):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Current password is incorrect",
        )
    user.password_hash = hash_password(body.new_password)
    user.must_change_password = False
    await session.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _participation_sid(request: Request) -> str:
    sid = request.state.expedition_sid
    if not isinstance(sid, str) or not sid:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "A session ID is required.")
    return sid


async def _participations(session: AsyncSession, user: User, sid: str) -> ParticipationsOut:
    context = await get_participation_context(session, user=user, sid=sid)
    available = await list_accessible_expeditions(session, user_id=user.id)
    return ParticipationsOut(
        available_participations=[
            AvailableParticipationOut.model_validate(row) for row in available
        ],
        participation=ParticipationContextOut.model_validate(context),
    )


@router.get("/participations")
async def read_participations(
    request: Request,
    user: Annotated[User, Depends(get_authenticated_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> ParticipationListOut:
    require_active_account(user)
    sid = _participation_sid(request)
    data = await _participations(session, user, sid)
    legacy_revision = await sync_legacy_participation(
        session, user=user, sid=sid, expedition_id=data.participation.capabilities.expedition_id
    )
    communications = None
    if settings.expedition_communications_enabled:
        context = await get_participation_context(session, user=user, sid=sid)
        access = await load_chat_access(session, user, context.capabilities)
        communications = CommunicationsContextOut(
            can_create_groups=access.can_create_groups, graduated_at=access.graduated_at,
        )
    return ParticipationListOut(
        available_participations=data.available_participations,
        participation=data.participation,
        legacy_revision=legacy_revision,
        communications=communications,
    )


@router.put(
    "/participation",
    responses={
        403: {"description": "Participation unavailable"},
        409: {"description": "Reload participation context"},
    },
)
async def change_participation(
    body: ParticipationSelection,
    request: Request,
    user: Annotated[User, Depends(get_authenticated_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    revision: Annotated[str | None, Header(alias="X-Expedition-Revision")] = None,
) -> ParticipationContextOut:
    require_active_account(user)
    context = await switch_participation(
        session,
        user=user,
        sid=_participation_sid(request),
        expected_revision=revision,
        expedition_id=body.expedition_id,
    )
    return ParticipationContextOut.model_validate(context)


async def _me_out(session: AsyncSession, user: User) -> MeOut:
    """Свой профиль: avatar_url — подписанный media-URL (если задан), иначе legacy."""
    out = MeOut.model_validate(user)
    out.is_cheap_tariff = await is_cheap_tariff(session, user)
    if user.avatar_media_id is not None:
        urls = await presign_asset_urls(session, {user.avatar_media_id})
        out.avatar_url = urls.get(user.avatar_media_id)
    if user.intake_id is not None:
        intake = (
            await session.execute(
                select(
                    Intake.starts_on,
                    Intake.welcome_message,
                    Intake.graduation_popup_text,
                    Intake.torch_hidden,
                    Intake.torch_kb_intake_id,
                ).where(Intake.id == user.intake_id)
            )
        ).one_or_none()
        if intake is not None:
            (
                out.intake_starts_on,
                out.intake_welcome_message,
                out.intake_graduation_popup_text,
                torch_hidden,
                bridge_id,
            ) = intake
            out.intake_torch_hidden = torch_hidden and user.role != "admin"
            if bridge_id is not None and user.torch_unlocked:
                out.kb_bridge_intake_id = bridge_id
                out.kb_bridge_starts_on = await session.scalar(
                    select(Intake.starts_on).where(Intake.id == bridge_id)
                )
    return out


@router.get("/me")
async def me(
    request: Request,
    # Намеренно get_current_user (не active): свой профиль читаем всегда, в т.ч.
    # при must_change_password — иначе фронт не сможет показать экран смены пароля.
    user: Annotated[User, Depends(get_current_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> MeOut:
    sid = request.state.expedition_sid
    participations = await _participations(session, user, sid) if sid else None
    # /me не идёт через get_current_active_user, значит сам resolve_limbo не
    # вызывается — а фронт гейтит LimboPopup именно по `limbo_deadline_at` из /me,
    # так что без этого Междумирье, выполненное/истёкшее с прошлого запроса,
    # висело бы в ответе до любого другого вызова (docs/LIMBO.md «Resolving it»).
    await resolve_limbo(session, user)
    out = await _me_out(session, user)
    if participations is not None:
        out.available_participations = participations.available_participations
        out.participation = participations.participation
    return out


@router.patch("/me", response_model=UserOut)
async def update_me(
    body: ProfileUpdateRequest,
    user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> UserOut:
    """Редактировать свой профиль. Аватар — свой image-ассет (media flow), иначе 403/404."""
    changes = body.model_dump(exclude_unset=True)
    if "avatar_media_id" in changes:
        media_id = changes["avatar_media_id"]
        if media_id is not None:
            asset = await session.get(MediaAsset, media_id)
            if asset is None or asset.kind != "image":
                raise HTTPException(status.HTTP_404_NOT_FOUND, "Image asset not found")
            if asset.created_by != user.id:
                raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your asset")
        user.avatar_media_id = media_id
    if changes.get("display_name") is not None:
        user.display_name = changes["display_name"]
    if "bio" in changes:
        user.bio = changes["bio"]
    if changes.get("settings") is not None:
        user.settings = changes["settings"]
    user.updated_at = datetime.now(UTC)
    await session.flush()
    return await _me_out(session, user)
