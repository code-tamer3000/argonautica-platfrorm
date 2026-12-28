"""Загрузка и чтение медиа через MinIO (presigned URL).

Поток (SPEC §3.4, CLAUDE.md п.7): клиент запрашивает presigned-PUT, льёт файл НАПРЯМУЮ
в MinIO (минуя FastAPI), затем подтверждает — тогда создаётся строка `media_assets`.
Намерение загрузки между шагами живёт в Redis (эфемерное состояние). Реальный размер
берём из MinIO, клиенту не доверяем (§6.4). Чтение — presigned-GET после проверки прав.
"""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api import media_playlists
from app.api.deps import get_current_active_user
from app.db.session import get_session
from app.models.media import MediaAsset
from app.models.user import User
from app.schemas.media import (
    ConfirmRequest,
    MediaAssetOut,
    MediaUrlOut,
    UploadRequest,
    UploadTicket,
)
from app.services import media_uploads
from app.services.media import (
    PRESIGN_GET_EXPIRES,
    assert_media_access,
    attachment_download_name,
    presigned_get_url,
    serving_key,
)

asset_router = APIRouter(prefix="/api/media")


@asset_router.post("/uploads", response_model=UploadTicket)
async def request_upload(
    body: UploadRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
) -> UploadTicket:
    """Выдать presigned-PUT после проверки типа/размера; запомнить намерение в Redis."""
    return await media_uploads.request_upload(user_id=current_user.id, request=body)


@asset_router.post("/assets", response_model=MediaAssetOut, status_code=201)
async def confirm_upload(
    body: ConfirmRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> MediaAsset:
    """Подтвердить загрузку: проверить факт/размер в MinIO и создать media_assets."""
    return await media_uploads.confirm_upload(session, user_id=current_user.id, request=body)


@asset_router.get("/{asset_id}", response_model=MediaUrlOut)
async def get_media_url(
    asset_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> MediaUrlOut:
    """Выдать presigned-GET после проверки прав (авторизация на каждом запросе, п.1)."""
    asset = await session.get(MediaAsset, asset_id)
    if asset is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Media asset not found")
    await assert_media_access(session, asset, current_user)

    # Видео с готовым транскодом отдаём вариантом (H.264 720p faststart), иначе оригинал.
    url = presigned_get_url(
        asset.bucket, serving_key(asset), download_name=attachment_download_name(asset)
    )
    thumb_url = (
        presigned_get_url(asset.bucket, asset.thumb_key) if asset.thumb_key else None
    )
    preview_url = (
        presigned_get_url(asset.bucket, asset.preview_key) if asset.preview_key else None
    )
    return MediaUrlOut(
        url=url,
        expires_in=PRESIGN_GET_EXPIRES,
        kind=asset.kind,
        duration=asset.duration,
        width=asset.width,
        height=asset.height,
        thumb_url=thumb_url,
        preview_url=preview_url,
        transcode_status=asset.transcode_status,
    )


# Полный префикс каждого роутера нужен middleware метрик. Плейлисты
# регистрируем первыми, чтобы GET /playlists не перехватил /{asset_id}.
router = APIRouter(tags=["media"])
router.include_router(media_playlists.router)
router.include_router(asset_router)
