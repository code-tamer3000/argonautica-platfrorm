"""Чтение материалов базы знаний и авторские операции с материалами и медиа."""
from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user, require_admin
from app.db.session import get_session
from app.models.user import User
from app.schemas.kb import AttachMediaRequest, KbItemCreate, KbItemOut, KbItemUpdate
from app.services.kb import (
    assert_kb_item_visible,
    attach_kb_media,
    create_kb_item,
    delete_kb_item,
    detach_kb_media,
    list_visible_kb_items,
    load_kb_item,
    update_kb_item,
)
from app.services.kb_output import load_kb_item_output, load_kb_item_outputs

router = APIRouter(prefix="/api/kb")


@router.post("/items", response_model=KbItemOut, status_code=201)
async def create_item(
    body: KbItemCreate,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> KbItemOut:
    """Создать материал (по умолчанию черновик). Опционально привязать медиа."""
    item = await create_kb_item(session, body, current_admin)
    return await load_kb_item_output(session, item, plan_ids=body.plan_ids)


@router.patch("/items/{item_id}", response_model=KbItemOut)
async def update_item(
    item_id: int,
    body: KbItemUpdate,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> KbItemOut:
    """Частичное обновление: применяем только переданные whitelisted-поля."""
    item = await update_kb_item(session, item_id, body, current_admin)
    return await load_kb_item_output(session, item)


@router.delete("/items/{item_id}", status_code=204)
async def delete_item(
    item_id: int,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Удалить материал и его связи с медиа (физически — у kb_items нет deleted_at)."""
    await delete_kb_item(session, item_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post("/items/{item_id}/media", response_model=KbItemOut)
async def attach_media(
    item_id: int,
    body: AttachMediaRequest,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> KbItemOut:
    """Привязать медиа к материалу (идемпотентно). 404, если ассета нет."""
    item = await attach_kb_media(session, item_id, body.media_asset_ids)
    return await load_kb_item_output(session, item)


@router.delete("/items/{item_id}/media/{media_asset_id}", status_code=204)
async def detach_media(
    item_id: int,
    media_asset_id: int,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Отвязать медиа от материала. 404, если связи нет."""
    await detach_kb_media(session, item_id, media_asset_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.get("/items", response_model=list[KbItemOut])
async def list_items(
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[KbItemOut]:
    """Список материалов: участник — только опубликованные своего потока/тарифа; admin — все."""
    items = await list_visible_kb_items(session, current_user)
    return await load_kb_item_outputs(session, items)


@router.get("/items/{item_id}", response_model=KbItemOut)
async def get_item(
    item_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> KbItemOut:
    """Один материал. Черновик виден только admin (иначе 404)."""
    item = await load_kb_item(session, item_id)
    await assert_kb_item_visible(session, item, current_user)

    return await load_kb_item_output(session, item)
