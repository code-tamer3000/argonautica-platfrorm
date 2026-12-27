"""Личная позиция просмотра видео в базе знаний."""
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user
from app.db.session import get_session
from app.models.kb import KbItemMedia, KbVideoProgress
from app.models.media import MediaAsset
from app.models.user import User
from app.schemas.kb import KbVideoProgressOut, KbVideoProgressUpdate
from app.services.kb import assert_kb_item_visible, load_kb_item

router = APIRouter(prefix="/api/kb")


async def _assert_video_attached(
    session: AsyncSession, item_id: int, asset_id: int
) -> None:
    """Файл должен быть привязан к материалу и быть видео, иначе 404."""
    if await session.get(KbItemMedia, (item_id, asset_id)) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Media not attached to this item")
    asset = await session.get(MediaAsset, asset_id)
    if asset is None or asset.kind != "video":
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Not a video attachment")


@router.get(
    "/items/{item_id}/media/{asset_id}/progress", response_model=KbVideoProgressOut
)
async def get_video_progress(
    item_id: int,
    asset_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> KbVideoProgressOut:
    """Сохранённая позиция просмотра текущего пользователя. Нет записи — null."""
    item = await load_kb_item(session, item_id)
    await assert_kb_item_visible(session, item, current_user)
    await _assert_video_attached(session, item_id, asset_id)

    row = await session.get(KbVideoProgress, (item_id, asset_id, current_user.id))
    return KbVideoProgressOut(position_seconds=row.position_seconds if row else None)


@router.put(
    "/items/{item_id}/media/{asset_id}/progress", response_model=KbVideoProgressOut
)
async def set_video_progress(
    item_id: int,
    asset_id: int,
    body: KbVideoProgressUpdate,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> KbVideoProgressOut:
    """Сохранить позицию просмотра (создаёт запись или обновляет существующую)."""
    item = await load_kb_item(session, item_id)
    await assert_kb_item_visible(session, item, current_user)
    await _assert_video_attached(session, item_id, asset_id)

    row = await session.get(KbVideoProgress, (item_id, asset_id, current_user.id))
    if row is None:
        row = KbVideoProgress(
            kb_item_id=item_id,
            media_asset_id=asset_id,
            user_id=current_user.id,
            position_seconds=body.position_seconds,
        )
        session.add(row)
    else:
        row.position_seconds = body.position_seconds
        row.updated_at = datetime.now(UTC)
    await session.flush()
    return KbVideoProgressOut(position_seconds=row.position_seconds)


@router.delete("/items/{item_id}/media/{asset_id}/progress", status_code=204)
async def reset_video_progress(
    item_id: int,
    asset_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Сбросить позицию (видео досмотрено до конца — следующий раз с начала)."""
    item = await load_kb_item(session, item_id)
    await assert_kb_item_visible(session, item, current_user)
    await _assert_video_attached(session, item_id, asset_id)

    row = await session.get(KbVideoProgress, (item_id, asset_id, current_user.id))
    if row is not None:
        await session.delete(row)
        await session.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
