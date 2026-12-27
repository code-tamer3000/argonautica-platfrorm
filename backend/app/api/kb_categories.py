"""Плоские категории базы знаний."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user, require_admin
from app.db.session import get_session
from app.models.kb import KbCategory, KbItem
from app.models.user import User
from app.schemas.kb import KbCategoryCreate, KbCategoryOut, KbCategoryUpdate

router = APIRouter(prefix="/api/kb")


@router.get("/categories", response_model=list[KbCategoryOut])
async def list_categories(
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[KbCategory]:
    """Список категорий для группировки. Виден любому участнику."""
    rows = await session.execute(
        select(KbCategory).order_by(KbCategory.sort_order, KbCategory.id)
    )
    return list(rows.scalars().all())


@router.post("/categories", response_model=KbCategoryOut, status_code=201)
async def create_category(
    body: KbCategoryCreate,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> KbCategory:
    """Создать категорию (admin)."""
    category = KbCategory(title=body.title, sort_order=body.sort_order)
    session.add(category)
    await session.flush()
    await session.refresh(category)
    return category


@router.patch("/categories/{category_id}", response_model=KbCategoryOut)
async def update_category(
    category_id: int,
    body: KbCategoryUpdate,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> KbCategory:
    """Частичное обновление категории (admin)."""
    category = await session.get(KbCategory, category_id)
    if category is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "KB category not found")
    for field, value in body.model_dump(exclude_unset=True).items():
        setattr(category, field, value)
    await session.flush()
    return category


@router.delete("/categories/{category_id}", status_code=204)
async def delete_category(
    category_id: int,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Удалить категорию (admin). Материалы не удаляются — их `category_id` → NULL."""
    category = await session.get(KbCategory, category_id)
    if category is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "KB category not found")
    # Отвязываем материалы, иначе FK не даст удалить категорию.
    await session.execute(
        update(KbItem)
        .where(KbItem.category_id == category_id)
        .values(category_id=None)
    )
    await session.delete(category)
    await session.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
