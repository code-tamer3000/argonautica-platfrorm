"""HTTP-маршруты комнат."""

from typing import Annotated

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_active_user, require_admin
from app.db.session import get_session
from app.models.room import Room, RoomMember
from app.models.user import User
from app.schemas.room import (
    AddMemberRequest,
    CreateRoomRequest,
    MemberOut,
    RoomOut,
    UpdateChannelRequest,
    UpdateGroupNameRequest,
    UpdateGroupReadonlyRequest,
    UpdateRoomAvatarRequest,
)
from app.services import room_management, room_queries
from app.services.room_output import build_room_out

router = APIRouter(prefix="/api/rooms", tags=["rooms"])


@router.post("", response_model=RoomOut)
async def create_room(
    body: CreateRoomRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    response: Response,
) -> Room | RoomOut:
    """Создать комнату. Правила доступа зависят от типа (см. модуль)."""
    room, created = await room_management.create_room(session, current_user, body)
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return room


@router.get("/personal", response_model=RoomOut)
async def get_personal_channel(
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RoomOut:
    """Вернуть личный канал текущего пользователя."""
    room, data = await room_queries.load_personal_channel(session, current_user)
    return build_room_out(room, data=data)


@router.get("", response_model=list[RoomOut])
async def list_rooms(
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[RoomOut]:
    """Комнаты юзера: его dm/группы (по членству) + все каналы (видны всем, вариант А).

    На каждую комнату — счётчик непрочитанных: живые чужие сообщения с
    id > last_read_message_id (статусы прочтения, CLAUDE.md п.4).
    """
    rooms = await room_queries.load_room_list(session, current_user)
    return [build_room_out(room, data=data, viewer=current_user) for room, data in rooms]


@router.get("/{room_id}", response_model=RoomOut)
async def get_room(
    room_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RoomOut:
    """Одна комната по id — для случаев, когда её нет в списке `GET /rooms`.

    Нужна админу для оверсайт-входа в комнату подгруппы потока: членства у него нет,
    поэтому комната не приходит в общий список, но `assert_room_access` его туда
    пускает (см. services/rooms), а клиенту нужны метаданные (название, stream-виджет).
    Доступ — та же единая проверка, что и на чтение ленты; строку членства не заводим.
    """
    room, data = await room_queries.load_room_detail(session, room_id, current_user)
    return build_room_out(room, data=data, viewer=current_user)


@router.patch("/{room_id}", response_model=RoomOut)
async def update_channel(
    room_id: int,
    body: UpdateChannelRequest,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RoomOut:
    """Править канал: название, привязка к потоку/тарифам (ARG-96). Только channel."""
    return await room_management.update_channel(session, room_id, body)


@router.patch("/{room_id}/avatar", response_model=RoomOut)
async def update_room_avatar(
    room_id: int,
    body: UpdateRoomAvatarRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RoomOut:
    """Обложка/аватарка комнаты. Личный дневник — только владелец (см. docs/ROOMS.md
    «Personal diary rooms»). Группа — владелец группы или platform-admin (см. «Group
    avatar»). Другие типы — 403.

    Группа проверяется как в add_member/remove_member ниже — БЕЗ assert_room_access:
    platform-admin управляет группой, даже не будучи её участником (нет строки
    членства), а assert_room_access 403-ит группу без членства безусловно (нет
    admin-обхода, в отличие от channel) — тот же admin-без-членства сценарий, что и
    у управления составом."""
    return await room_management.update_room_avatar(
        session, room_id, current_user, body.avatar_media_id
    )


@router.patch("/{room_id}/name", response_model=RoomOut)
async def update_group_name(
    room_id: int,
    body: UpdateGroupNameRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RoomOut:
    """Переименовать группу (ARG-162) — владелец группы или platform-admin, та же
    проверка прав, что у обложки (`update_room_avatar`) и управления составом
    (`add_member`/`remove_member`): без `assert_room_access`, т.к. admin может
    управлять группой, не будучи её участником."""
    return await room_management.update_group_name(session, room_id, current_user, body.name)


@router.patch("/{room_id}/readonly", response_model=RoomOut)
async def update_group_readonly(
    room_id: int,
    body: UpdateGroupReadonlyRequest,
    current_admin: Annotated[User, Depends(require_admin)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> RoomOut:
    """Включить/выключить режим «только чтение» для группы (ARG-142). Только
    platform admin — владелец группы этим управлять не может."""
    return await room_management.update_group_readonly(session, room_id, body.is_readonly)


@router.get("/{room_id}/members", response_model=list[MemberOut])
async def list_members(
    room_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> list[RoomMember]:
    """Список участников группы. Доступ — только своим участникам/admin (п.1)."""
    return await room_management.list_members(session, room_id, current_user)


@router.post("/{room_id}/members", response_model=MemberOut)
async def add_member(
    room_id: int,
    body: AddMemberRequest,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
    response: Response,
) -> RoomMember:
    """Добавить участника. Можно owner группы или platform-admin. Идемпотентно."""
    membership, created = await room_management.add_member(
        session, room_id, current_user, body.user_id
    )
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return membership


@router.delete("/{room_id}/members/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
async def remove_member(
    room_id: int,
    user_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Удалить участника (owner/admin) или выйти самому (любой участник)."""
    await room_management.remove_member(session, room_id, current_user, user_id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.delete("/{room_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_room(
    room_id: int,
    current_user: Annotated[User, Depends(get_current_active_user)],
    session: Annotated[AsyncSession, Depends(get_session)],
) -> Response:
    """Удалить группу целиком (owner или platform-admin). Каскадно, в одной транзакции.

    Только для type == 'group' — dm и каналы этим путём не удаляются.
    """
    await room_management.delete_room(session, room_id, current_user)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
