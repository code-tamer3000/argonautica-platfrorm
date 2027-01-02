"""Создание комнат, настройки, управление составом и удаление."""

from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import delete, func, select, union, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import CompoundSelect

from app.db.session import after_commit
from app.models.intake import Intake
from app.models.kb import KbItemMedia
from app.models.media import MediaAsset
from app.models.message import Message, MessageAttachment, PinnedMessage
from app.models.plan import Plan
from app.models.room import Room, RoomMember, RoomPlan
from app.models.sticker import Sticker
from app.models.user import User
from app.schemas.room import CreateRoomRequest, RoomOut, UpdateChannelRequest
from app.services.chat_access import (
    assert_room_scope,
    chat_access,
    replace_scoped_room_tariffs,
)
from app.services.graduation import assert_not_graduated
from app.services.room_output import RoomReadData, build_room_out
from app.services.room_queries import load_room_plan_ids, presign_room_avatars
from app.services.rooms import assert_peer_visible, assert_room_access, get_or_create_dm, load_room
from app.services.visibility import is_torch_hidden
from app.ws import schemas as ws_schemas
from app.ws.pubsub import publish_room_event


async def _assert_intake_exists(session: AsyncSession, intake_id: int | None) -> None:
    if intake_id is None:
        return
    if await session.get(Intake, intake_id) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Intake not found")


async def _assert_plans_exist(session: AsyncSession, plan_ids: list[int]) -> None:
    if not plan_ids:
        return
    found = await session.execute(select(Plan.id).where(Plan.id.in_(plan_ids)))
    if set(found.scalars().all()) != set(plan_ids):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Plan not found")


async def _set_room_plans(session: AsyncSession, room_id: int, plan_ids: list[int]) -> None:
    """Полностью заменить набор тарифов канала."""
    await session.execute(delete(RoomPlan).where(RoomPlan.room_id == room_id))
    for plan_id in dict.fromkeys(plan_ids):
        session.add(RoomPlan(room_id=room_id, plan_id=plan_id))


ROOM_NAME_MAX_LENGTH = 100


def _validate_room_name(name: str | None) -> str:
    """Общая проверка имени group/channel: непустое после strip, с разумным лимитом
    длины (ARG-162). Используется и при создании (`POST /api/rooms`), и при
    переименовании группы — раньше `POST /api/rooms` проверял только `if not
    body.name`, пропуская строку из одних пробелов и не ограничивая длину."""
    stripped = (name or "").strip()
    if not stripped:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "name is required")
    if len(stripped) > ROOM_NAME_MAX_LENGTH:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"name must be at most {ROOM_NAME_MAX_LENGTH} characters",
        )
    return stripped


async def _load_group(session: AsyncSession, room_id: int) -> Room:
    """Комната существует и это группа, иначе 404/400 (так же режем канал/dm)."""
    room = await load_room(session, room_id)
    if room.type != "group":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "Member management is only available for groups",
        )
    return room


async def _is_room_owner(session: AsyncSession, room_id: int, user_id: int) -> bool:
    membership = await session.get(RoomMember, (room_id, user_id))
    return membership is not None and membership.role_in_room == "owner"


async def _count_owners(session: AsyncSession, room_id: int) -> int:
    result = await session.execute(
        select(func.count())
        .select_from(RoomMember)
        .where(RoomMember.room_id == room_id, RoomMember.role_in_room == "owner")
    )
    return result.scalar_one()


async def room_admin(session: AsyncSession, room: Room, user: User) -> bool:
    access = await chat_access(session, user)
    if access is None or room.is_personal:
        return user.role == "admin"
    assert_room_scope(room, access)
    if room.intake_id is None and not room.torch_scope:
        return access.capabilities.is_platform_admin
    return access.can_administer


async def _require_group_owner_or_admin(
    session: AsyncSession, room_id: int, current_user: User
) -> None:
    """Админ может управлять группой без членства."""
    room = await load_room(session, room_id)
    is_admin = await room_admin(session, room, current_user)
    if not is_admin and not await _is_room_owner(session, room_id, current_user.id):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Owner or admin required")


async def create_room(
    session: AsyncSession,
    current_user: User,
    body: CreateRoomRequest,
) -> tuple[Room | RoomOut, bool]:
    """Создать комнату и вернуть признак создания для HTTP-статуса."""
    access = await chat_access(session, current_user)
    if body.torch and (
        not (current_user.role == "admin" or current_user.torch_unlocked)
        or await is_torch_hidden(session, current_user)
    ):
        # Раздел «Факел» — своё право на создание (dm И группа), не
        # can_create_groups (та настройка про обычные группы Рубки, админ может
        # её отнять независимо от клуба) и не видимость пира — сам инициатор
        # обязан быть внутри раздела, иначе замкнутый (`torch_unlocked=false`)
        # выпускник мог бы завести чат клуба раньше, чем ему его открыли.
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Torch club is not open for you")

    if body.type == "dm":
        return await get_or_create_dm(session, current_user, body.peer_id, torch=body.torch)

    # group/channel требуют имя: непустое после strip, с лимитом длины.
    name = _validate_room_name(body.name)

    if access is not None and (not body.torch or body.type == "channel") and (
        access.expedition_id is None
        or (body.intake_id is not None and body.intake_id != access.expedition_id)
    ):
        raise HTTPException(403, "Expedition unavailable.")

    if body.type == "group":
        if not body.torch:
            if access is None and current_user.role != "admin":
                assert_not_graduated(current_user)
            elif access is not None and access.graduated_at is not None and not access.can_administer:
                raise HTTPException(403, "Graduated participants cannot create groups")
        can_create_group = current_user.can_create_groups if access is None else (
            access.can_administer or (access.capabilities.is_participant and current_user.can_create_groups)
        )
        if not body.torch and not can_create_group:
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, "Not allowed to create groups"
            )
        room_intake_id = (
            access.expedition_id if access is not None else
            body.intake_id if current_user.role == "admin" else current_user.intake_id
        )
        await _assert_intake_exists(session, room_intake_id)
        room = Room(
            type="group",
            name=name,
            created_by=current_user.id,
            intake_id=None if body.torch else room_intake_id,
            torch_scope=body.torch,
        )
        session.add(room)
        await session.flush()
        # Создатель группы — owner.
        session.add(
            RoomMember(room_id=room.id, user_id=current_user.id, role_in_room="owner")
        )
        await session.flush()
        return room, True

    # channel — только admin; членских строк не создаём (вариант А).
    is_admin = current_user.role == "admin" if access is None else access.can_administer
    if not is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Admin role required")
    intake_id = body.intake_id if access is None else access.expedition_id
    await _assert_intake_exists(session, intake_id)
    room = Room(type="channel", name=name, created_by=current_user.id, intake_id=intake_id)
    session.add(room)
    await session.flush()
    if access is None:
        await _assert_plans_exist(session, body.plan_ids)
        await _set_room_plans(session, room.id, body.plan_ids)
    else:
        await replace_scoped_room_tariffs(session, room, body.plan_ids)
    await session.flush()
    plan_ids = await load_room_plan_ids(session, room.id)
    return build_room_out(room, data=RoomReadData(plan_ids=plan_ids)), True


async def update_channel(
    session: AsyncSession,
    room_id: int,
    body: UpdateChannelRequest,
    current_user: User,
) -> RoomOut:
    """Править канал: название, привязка к потоку/тарифам (ARG-96). Только channel."""
    room = await load_room(session, room_id)
    if room.type != "channel" or room.is_personal or room.is_news:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Only regular channels can be edited this way"
        )

    if not await room_admin(session, room, current_user):
        raise HTTPException(403, "Admin role required")
    access = await chat_access(session, current_user)
    changes = body.model_dump(exclude_unset=True)
    if access is not None and "intake_id" in changes and changes["intake_id"] != room.intake_id:
        raise HTTPException(403, "Cannot change the room expedition")
    if "name" in changes and changes["name"]:
        room.name = changes["name"]
    if "intake_id" in changes:
        await _assert_intake_exists(session, changes["intake_id"])
        room.intake_id = changes["intake_id"]
    if "plan_ids" in changes and changes["plan_ids"] is not None:
        if access is None:
            await _assert_plans_exist(session, changes["plan_ids"])
            await _set_room_plans(session, room.id, changes["plan_ids"])
        else:
            await replace_scoped_room_tariffs(session, room, changes["plan_ids"])
    await session.flush()

    plan_ids = await load_room_plan_ids(session, room.id)
    return build_room_out(room, data=RoomReadData(plan_ids=plan_ids))


async def update_room_avatar(
    session: AsyncSession,
    room_id: int,
    current_user: User,
    avatar_media_id: int | None,
) -> RoomOut:
    """Обложка/аватарка комнаты. Личный дневник — только владелец (см. docs/ROOMS.md
    «Personal diary rooms»). Группа — владелец группы или platform-admin (см. «Group
    avatar»). Другие типы — 403.

    Группа проверяется как в add_member/remove_member ниже — БЕЗ assert_room_access:
    platform-admin управляет группой, даже не будучи её участником (нет строки
    членства), а assert_room_access 403-ит группу без членства безусловно (нет
    admin-обхода, в отличие от channel) — тот же admin-без-членства сценарий, что и
    у управления составом."""
    room = await load_room(session, room_id)
    if room.is_personal:
        await assert_room_access(session, room, current_user)
        if room.created_by != current_user.id:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your diary")
    elif room.type == "group":
        await _require_group_owner_or_admin(session, room_id, current_user)
    else:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your diary")

    if avatar_media_id is not None:
        asset = await session.get(MediaAsset, avatar_media_id)
        if asset is None or asset.kind != "image":
            raise HTTPException(status.HTTP_404_NOT_FOUND, "Image asset not found")
        if asset.created_by != current_user.id:
            raise HTTPException(status.HTTP_403_FORBIDDEN, "Not your asset")
    room.avatar_media_id = avatar_media_id
    await session.flush()

    avatars = await presign_room_avatars(session, [room])
    return build_room_out(room, data=RoomReadData(avatar_url=avatars.get(room.id)))


async def update_group_name(
    session: AsyncSession,
    room_id: int,
    current_user: User,
    name: str,
) -> RoomOut:
    """Переименовать группу (ARG-162) — владелец группы или platform-admin, та же
    проверка прав, что у обложки (`update_room_avatar`) и управления составом
    (`add_member`/`remove_member`): без `assert_room_access`, т.к. admin может
    управлять группой, не будучи её участником."""
    room = await _load_group(session, room_id)

    await _require_group_owner_or_admin(session, room_id, current_user)

    room.name = _validate_room_name(name)
    await session.flush()

    # Открытые у других участников окна чата подхватывают новое имя сразу, без
    # ручного рефреша (в отличие от смены аватарки, где пуша нет — см.
    # update_room_avatar). after_commit — чтобы откат транзакции не разослал
    # событие о переименовании, которого не случилось.
    event = ws_schemas.room_renamed_event(room.id, room.name)
    after_commit(session, lambda: publish_room_event(room.id, event))

    return build_room_out(room)


async def update_group_readonly(
    session: AsyncSession,
    room_id: int,
    is_readonly: bool,
    current_user: User,
) -> RoomOut:
    """Включить/выключить режим «только чтение» для группы (ARG-142). Только
    platform admin — владелец группы этим управлять не может."""
    room = await _load_group(session, room_id)
    if not await room_admin(session, room, current_user):
        raise HTTPException(403, "Admin role required")
    room.is_readonly = is_readonly
    await session.flush()
    return build_room_out(room)


async def list_members(
    session: AsyncSession,
    room_id: int,
    current_user: User,
) -> list[RoomMember]:
    """Список участников группы. Доступ — только своим участникам/admin (п.1)."""
    room = await _load_group(session, room_id)
    is_admin = await room_admin(session, room, current_user)
    is_member = await session.get(RoomMember, (room_id, current_user.id)) is not None
    if not is_member and not is_admin:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not a member of this room")

    result = await session.execute(
        select(RoomMember)
        .where(RoomMember.room_id == room_id)
        .order_by(RoomMember.joined_at)
    )
    return list(result.scalars().all())


async def add_member(
    session: AsyncSession,
    room_id: int,
    current_user: User,
    user_id: int,
) -> tuple[RoomMember, bool]:
    """Добавить участника. Можно owner группы или platform-admin. Идемпотентно."""
    room = await _load_group(session, room_id)

    await _require_group_owner_or_admin(session, room_id, current_user)

    target = await session.get(User, user_id)
    if target is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    # Круг видимости зависит от того, чья это группа — Рубки или «Факела»
    # (см. assert_peer_visible/assert_torch_peer_visible).
    await assert_peer_visible(session, current_user, target, torch=room.torch_scope)

    existing = await session.get(RoomMember, (room_id, user_id))
    if existing is not None:
        return existing, False

    membership = RoomMember(
        room_id=room_id, user_id=user_id, role_in_room="member"
    )
    session.add(membership)
    await session.flush()
    await session.refresh(membership)
    return membership, True


async def remove_member(
    session: AsyncSession,
    room_id: int,
    current_user: User,
    user_id: int,
) -> None:
    """Удалить участника (owner/admin) или выйти самому (любой участник)."""
    room = await _load_group(session, room_id)
    access = await chat_access(session, current_user)
    if access is not None:
        assert_room_scope(room, access)

    is_self = user_id == current_user.id
    if not is_self:
        await _require_group_owner_or_admin(session, room_id, current_user)

    membership = await session.get(RoomMember, (room_id, user_id))
    if membership is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User is not a member")

    # Нельзя удалить единственного owner'а — иначе группа осиротеет.
    # Передача владения — отдельной фичей позже.
    if (
        membership.role_in_room == "owner"
        and await _count_owners(session, room_id) == 1
    ):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "Cannot remove the sole owner; transfer ownership first",
        )

    await session.delete(membership)
    await session.flush()


async def delete_room(
    session: AsyncSession,
    room_id: int,
    current_user: User,
) -> None:
    """Удалить группу целиком (owner или platform-admin). Каскадно, в одной транзакции.

    Только для type == 'group' — dm и каналы этим путём не удаляются.
    """
    await _load_group(session, room_id)

    await _require_group_owner_or_admin(session, room_id, current_user)

    msg_ids = list(
        (
            await session.execute(select(Message.id).where(Message.room_id == room_id))
        )
        .scalars()
        .all()
    )

    media_ids: list[int] = []
    if msg_ids:
        media_ids = list(
            (
                await session.execute(
                    select(MessageAttachment.media_asset_id).where(
                        MessageAttachment.message_id.in_(msg_ids)
                    )
                )
            )
            .scalars()
            .all()
        )
        await session.execute(
            delete(MessageAttachment).where(MessageAttachment.message_id.in_(msg_ids))
        )
        await session.execute(
            delete(PinnedMessage).where(PinnedMessage.message_id.in_(msg_ids))
        )
        # Ответы в тредах на корни этой комнаты — «отвязываем» (правило плоскости тредов).
        await session.execute(
            update(Message)
            .where(Message.thread_root_id.in_(msg_ids))
            .values(thread_root_id=None)
        )

    await session.execute(delete(PinnedMessage).where(PinnedMessage.room_id == room_id))
    await session.execute(delete(RoomMember).where(RoomMember.room_id == room_id))
    await session.execute(delete(Message).where(Message.room_id == room_id))
    await session.execute(delete(Room).where(Room.id == room_id))

    # Медиа, привязанные к сообщениям комнаты, но больше никем не используемые.
    if media_ids:
        referenced: CompoundSelect[tuple[Any]] = union(
            select(MessageAttachment.media_asset_id),
            select(KbItemMedia.media_asset_id),
            select(Sticker.image_media_id).where(Sticker.image_media_id.isnot(None)),
            select(User.avatar_media_id).where(User.avatar_media_id.isnot(None)),
        )
        await session.execute(
            delete(MediaAsset).where(
                MediaAsset.id.in_(media_ids),
                MediaAsset.id.notin_(referenced.scalar_subquery()),
            )
        )

    await session.flush()
