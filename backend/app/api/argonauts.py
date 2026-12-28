"""HTTP-эндпоинты раздела «Аргонавты»."""
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, status
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user, require_participant
from app.db.session import get_session
from app.models.user import User
from app.schemas.argonaut import ArgonautDetailOut, ArgonautsListOut
from app.services import argonauts
from app.services.visibility import is_cheap_tariff


async def _deny_cheap_tariff(
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> None:
    """Держатель самого дешёвого тарифа (`CHEAP_TARIFF_NAME`) не видит раздел
    целиком — не только исключён из ростера как объект (было раньше), но и не
    открывает его сам. Отдельная от `is_observer` проверка (та же асимметрия, что
    в `is_cheap_tariff`/`diary_visible`): наблюдатель и дешёвый тариф — две
    независимые группы с урезанным доступом."""
    if await is_cheap_tariff(session, current_user):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Argonauts roster is not available for your tariff",
        )


router = APIRouter(
    prefix="/api/argonauts",
    tags=["argonauts"],
    dependencies=[Depends(require_participant), Depends(_deny_cheap_tariff)],
)


@router.get("", response_model=ArgonautsListOut)
async def list_argonauts(
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    intake_id: Annotated[int | None, Query()] = None,
) -> JSONResponse:
    payload = await argonauts.list_argonauts(session, current_user, intake_id)
    # `torch` отсутствует в JSON целиком для не-члена клуба, не просто null —
    # см. docstring ArgonautsListOut.
    data = payload.model_dump(mode="json")
    if payload.torch is None:
        del data["torch"]
    return JSONResponse(data)


@router.get("/{user_id}", response_model=ArgonautDetailOut)
async def get_argonaut(
    user_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    intake_id: Annotated[int | None, Query()] = None,
) -> ArgonautDetailOut:
    profile = await argonauts.get_argonaut(session, current_user, user_id, intake_id)
    if profile is None:
        # 404 скрывает существование недоступного профиля.
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Argonaut not found")
    return profile
