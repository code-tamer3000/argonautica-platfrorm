"""Выборки комнат и загрузка данных для списка и детали."""

from fastapi import HTTPException, status
from sqlalchemy import and_, exists, false, func, or_, select, true
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only
from sqlalchemy.sql.elements import ColumnElement

from app.models.message import Message
from app.models.plan import Plan
from app.models.room import Room, RoomMember, RoomPlan
from app.models.task import TaskStreamNode
from app.models.user import User
from app.services.expedition_scope import room_in_expedition, selected_intake
from app.services.media import presign_asset_urls
from app.services.room_output import RoomReadData
from app.services.rooms import assert_room_access, dm_write_allowed, load_room
from app.services.visibility import (
    CHEAP_TARIFF_NAME,
    can_message_admin,
    cohort_plan_ranks,
    is_cheap_tariff,
    plan_visibility_clause,
    user_rank,
)

_ADMIN_OWNER_PLAN_ID = -1  # заведомо не существующий id тарифа — см. _owner_plan_label


async def load_room_plan_ids(session: AsyncSession, room_id: int) -> list[int]:
    rows = await session.execute(
        select(RoomPlan.plan_id).where(RoomPlan.room_id == room_id).order_by(RoomPlan.plan_id)
    )
    return list(rows.scalars().all())


async def presign_room_avatars(
    session: AsyncSession, rooms: list[Room]
) -> dict[int, str]:
    """`{room.id: presigned-GET}` для комнат с `avatar_media_id` (обложка личного
    дневника). Аналог `_avatar()` в `api/users.py`: подпись батчем через
    `presign_asset_urls` (без `assert_media_access` — комната уже прошла свою
    собственную проверку доступа)."""
    media_ids = {room.avatar_media_id for room in rooms if room.avatar_media_id is not None}
    if not media_ids:
        return {}
    signed = await presign_asset_urls(session, media_ids)
    return {
        room.id: signed[room.avatar_media_id]
        for room in rooms
        if room.avatar_media_id is not None and room.avatar_media_id in signed
    }


def _owner_plan_label(
    plan_id: int | None, plan_name: str | None, role: str
) -> tuple[int | None, str | None]:
    """Ярлык владельца личного дневника для «Все дневники» (RoomOut.owner_plan_*),
    группируется на клиенте через `groupDiariesByPlan`/`groupByPlan`
    (`frontend/src/features/chat/util.ts`, `lib/planGroups.ts`).

    admin-владелец подписывается «Админ» вместо пустого/тарифного ярлыка — НЕ
    настоящий plan_id (у него обычно его и нет), sentinel-id нужен, чтобы
    `groupByPlan` завела для него отдельную секцию по `id`, а не свалила в
    «Без тарифа» (та группировка ключуется по id, а не по name)."""
    if role == "admin":
        return _ADMIN_OWNER_PLAN_ID, "Админ"
    return plan_id, plan_name


async def _load_owner_plans(
    session: AsyncSession, rooms: list[Room]
) -> dict[int, tuple[int | None, str | None]]:
    """Тариф владельца дневника для группировки «Все дневники»."""
    owner_ids = {room.created_by for room in rooms if room.is_personal}
    if not owner_ids:
        return {}
    owner_rows = await session.execute(
        select(User.id, User.plan_id, Plan.name, User.role)
        .outerjoin(Plan, Plan.id == User.plan_id)
        .where(User.id.in_(owner_ids))
    )
    return {
        user_id: _owner_plan_label(plan_id, plan_name, role)
        for user_id, plan_id, plan_name, role in owner_rows.all()
    }


async def _select_visible_rooms(session: AsyncSession, current_user: User) -> list[Room]:
    member_rooms = select(RoomMember.room_id).where(
        RoomMember.user_id == current_user.id
    )
    # Каналы: admin видит все; участник — с двойным фильтром поток+тариф (ARG-96),
    # новостной канал больше не исключение (ARG-104) — гейтится тем же правилом,
    # что обычный канал. Личный дневник — особый случай («Все дневники» показывает
    # и чужие): свой виден всегда, чужой — по потоку владельца, без учёта тарифа
    # владельца ЗА ИСКЛЮЧЕНИЕМ дешёвого тарифа (ARG-117, см. ниже) — сравниваем
    # пользователей напрямую, не intake_id самой комнаты (та колонка у личных
    # комнат намеренно всегда NULL, см. diary_visible/ARG-112).
    if current_user.role == "admin":
        # Админ видит все каналы и «Факел». Обычные dm/group проходят ниже
        # только через member_rooms, как и для остальных пользователей.
        channel_clause: ColumnElement[bool] = or_(Room.type == "channel", Room.is_torch)
    else:
        Owner = aliased(User)
        own_personal = and_(
            Room.is_personal.is_(True), Room.created_by == current_user.id
        )
        # Держатель самого дешёвого тарифа (ARG-114) не видит «Все дневники» —
        # только свой (own_personal выше), поэтому чужая ветка тут всегда ложна.
        # Симметрично (ARG-117): дневник ВЛАДЕЛЬЦА того же тарифа не видит никто из
        # НЕ-админов (эта ветка и так только для current_user.role != "admin") —
        # исключаем таких владельцев коррелированным EXISTS на Plan по id владельца
        # (не сравнение с одним заранее резолвленным id тарифа: на `plans.name` нет
        # уникальности, при дубле имени сравнение с «каким-то одним id» било бы мимо).
        owner_is_cheap_tariff = exists().where(
            Plan.id == Owner.plan_id, Plan.name == CHEAP_TARIFF_NAME
        )
        # Личный дневник admin-владельца исключён по умолчанию (Динамика не для
        # админов) — кроме `diary_public` (см. app/models/user.py): ручной разовый
        # флаг конкретному админу, показывающий его дневник участникам ЕГО потока.
        owner_visible_role = or_(
            Owner.role != "admin",
            and_(Owner.role == "admin", Owner.diary_public),
        )
        others_personal_visible = (
            false()
            if await is_cheap_tariff(session, current_user)
            else and_(
                Room.is_personal.is_(True),
                Room.created_by != current_user.id,
                exists().where(
                    Owner.id == Room.created_by,
                    owner_visible_role,
                    Owner.intake_id.is_not_distinct_from(current_user.intake_id),
                    ~owner_is_cheap_tariff,
                ),
            )
        )
        regular_channel_visible = and_(
            Room.is_personal.is_(False),
            or_(
                Room.intake_id.is_(None),
                Room.intake_id == current_user.intake_id,
            ),
            plan_visibility_clause(
                RoomPlan.plan_id, RoomPlan.room_id, Room.id, current_user.plan_id
            ),
        )
        channel_clause = and_(
            Room.type == "channel",
            or_(
                own_personal,
                others_personal_visible,
                regular_channel_visible,
            ),
        )
    # member_rooms — только для dm/group: у channel-типа (обычные каналы и личные
    # дневники) членство лениво заводится под last_read_message_id и НЕ снимается
    # при смене потока/тарифа/понижении, поэтому пускать channel через эту ветку
    # в обход channel_clause протаскивает протухшие строки (комната в списке, но
    # 403 на assert_room_access — та же проверка для channel членство не смотрит).
    #
    # Порядок — по свежести переписки (новое сообщение поднимает комнату наверх),
    # не по дате создания комнаты. Раньше подъём делал только клиент (`bumpRoom` в
    # useRealtime.ts) прямо в кэше react-query — переживал WS-событие, но терялся
    # на любом refetch (remount при перезаходе в раздел, фокус окна): сервер снова
    # отдавал `created_at`, и список визуально "откатывался". Теперь порядок задаёт
    # сервер, `bumpRoom` остаётся как мгновенный optimistic-шаг до следующего
    # запроса, который его же и подтвердит. Комнате без сообщений (свежесозданная
    # dm/группа) — фолбэк на `Room.created_at`, чтобы не проваливалась в конец
    # списка раньше своего первого сообщения.
    last_message_sq = (
        select(Message.room_id, func.max(Message.created_at).label("last_at"))
        .where(Message.deleted_at.is_(None))
        .group_by(Message.room_id)
        .subquery()
    )
    room_scope_clause: ColumnElement[bool] = true()
    if current_user.role != "admin":
        room_scope_clause = or_(
            Room.torch_scope.is_(True),
            Room.intake_id.is_(None),
            Room.intake_id == current_user.intake_id,
        )
    intake = selected_intake(session)
    expedition_clause = (
        room_in_expedition(intake, current_user.id) if intake is not None else true()
    )
    result = await session.execute(
        select(Room)
        .outerjoin(last_message_sq, last_message_sq.c.room_id == Room.id)
        .where(expedition_clause)
        .where(
            or_(
                channel_clause,
                and_(
                    Room.type.in_(("dm", "group")),
                    Room.id.in_(member_rooms),
                    room_scope_clause,
                ),
            )
        )
        .order_by(func.coalesce(last_message_sq.c.last_at, Room.created_at).desc())
    )
    return list(result.scalars().all())


async def _load_unread_counts(
    session: AsyncSession, room_ids: list[int], current_user: User
) -> dict[int, int]:
    # Непрочитанные по всем комнатам одним запросом (без N+1). LEFT JOIN на членство
    # текущего юзера: для каналов без строки last_read = NULL → считается от 0.
    unread_rows = await session.execute(
        select(Message.room_id, func.count())
        .select_from(Message)
        .outerjoin(
            RoomMember,
            (RoomMember.room_id == Message.room_id)
            & (RoomMember.user_id == current_user.id),
        )
        .where(
            Message.room_id.in_(room_ids),
            Message.deleted_at.is_(None),
            Message.sender_id != current_user.id,
            Message.id > func.coalesce(RoomMember.last_read_message_id, 0),
        )
        .group_by(Message.room_id)
    )
    return {room_id: count for room_id, count in unread_rows.all()}


async def _load_dm_peers(
    session: AsyncSession, rooms: list[Room], current_user: User
) -> tuple[dict[int, int], dict[int, User]]:
    # peer_id для dm-комнат — одним батч-запросом вместо N+1.
    dm_room_ids = [r.id for r in rooms if r.type == "dm"]
    dm_peer_map: dict[int, int] = {}
    if dm_room_ids:
        peer_rows = await session.execute(
            select(RoomMember.room_id, RoomMember.user_id).where(
                RoomMember.room_id.in_(dm_room_ids),
                RoomMember.user_id != current_user.id,
            )
        )
        dm_peer_map = {rid: uid for rid, uid in peer_rows.all()}

    peers: dict[int, User] = {}
    if dm_peer_map:
        peer_users = await session.scalars(
            select(User)
            .options(load_only(User.id, User.intake_id, User.role, User.is_navigator))
            .where(User.id.in_(set(dm_peer_map.values())))
        )
        peers = {peer.id: peer for peer in peer_users}
    return dm_peer_map, peers


async def _load_stream_nodes(
    session: AsyncSession, room_ids: list[int]
) -> dict[int, tuple[int, int]]:
    # Комнаты подгрупп потока — тоже батчем: клиент вешает на них виджет голосования.
    node_rows = await session.execute(
        select(
            TaskStreamNode.room_id, TaskStreamNode.id, TaskStreamNode.task_id
        ).where(
            TaskStreamNode.room_id.in_(room_ids),
            TaskStreamNode.deleted_at.is_(None),
        )
    )
    return {
        room_id: (node_id, task_id)
        for room_id, node_id, task_id in node_rows.all()
        if room_id is not None
    }


async def _load_room_list_data(
    session: AsyncSession, rooms: list[Room], current_user: User, ranks: dict[int, int]
) -> list[tuple[Room, RoomReadData]]:
    room_ids = [room.id for room in rooms]
    unread = await _load_unread_counts(session, room_ids, current_user)
    dm_peer_map, peers = await _load_dm_peers(session, rooms, current_user)

    # Одностороннее ограничение записи в dm с админом (ARG-110, часть B): пир —
    # НЕ-навигатор-админ и у смотрящего нет рангового права ему писать. Админ
    # сам никогда не блокируется (dm_peer_map тут ни при чём для него). Снимается
    # навсегда, если этот админ уже написал сюда первым (`dm_unlocked_by_admin`,
    # см. services/rooms.py `unlock_dm_by_admin_message`).
    tariff_without_reply = current_user.role != "admin" and not can_message_admin(
        user_rank(current_user, ranks), ranks,
    )

    stream_map = await _load_stream_nodes(session, room_ids)
    owner_plans = await _load_owner_plans(session, rooms)
    avatars = await presign_room_avatars(
        session, [room for room in rooms if room.is_personal or room.type == "group"]
    )
    result: list[tuple[Room, RoomReadData]] = []
    for room in rooms:
        peer_id = dm_peer_map.get(room.id)
        peer = peers.get(peer_id) if peer_id is not None else None
        dm_write_locked = (
            tariff_without_reply
            and peer is not None
            and peer.role == "admin"
            and not peer.is_navigator
            and not room.dm_unlocked_by_admin
            and not room.torch_scope
        )
        # Список сохраняет пустой plan_ids, даже для каналов.
        data = RoomReadData(
            unread_count=unread.get(room.id, 0),
            owner_plan=owner_plans.get(room.created_by),
            avatar_url=avatars.get(room.id),
            peer_id=peer_id,
            peer=peer,
            dm_write_locked=dm_write_locked,
            stream_node=stream_map.get(room.id),
        )
        result.append((room, data))
    return result


async def load_room_list(
    session: AsyncSession, current_user: User
) -> list[tuple[Room, RoomReadData]]:
    """Видимые комнаты по последнему сообщению и данные для ответа."""
    if current_user.is_observer:
        return []
    ranks: dict[int, int] = {}
    if current_user.role != "admin":
        ranks = await cohort_plan_ranks(session, current_user.intake_id)
    rooms = await _select_visible_rooms(session, current_user)
    return await _load_room_list_data(session, rooms, current_user, ranks) if rooms else []


async def load_personal_channel(
    session: AsyncSession, current_user: User
) -> tuple[Room, RoomReadData]:
    """Личный канал без счётчика, тарифа владельца и прочего обогащения."""
    # Наблюдателю чат недоступен целиком (в т.ч. свой личный канал/Динамика).
    if current_user.is_observer:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Observer mode: chat is not available for you"
        )
    room = (
        await session.execute(
            select(Room).where(
                Room.is_personal.is_(True),
                Room.created_by == current_user.id,
            )
        )
    ).scalar_one_or_none()
    if room is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Personal channel not found")
    avatars = await presign_room_avatars(session, [room])
    return room, RoomReadData(avatar_url=avatars.get(room.id))


async def load_room_detail(
    session: AsyncSession, room_id: int, current_user: User
) -> tuple[Room, RoomReadData]:
    """Деталь проверяет доступ напрямую, включая оверсайт комнат подгрупп."""
    room = await load_room(session, room_id)
    membership = await assert_room_access(session, room, current_user)

    plan_ids = await load_room_plan_ids(session, room.id) if room.type == "channel" else []
    owner_plans = await _load_owner_plans(session, [room])
    avatar_url = None
    if room.is_personal or room.type == "group":
        avatars = await presign_room_avatars(session, [room])
        avatar_url = avatars.get(room.id)

    last_read = (membership.last_read_message_id or 0) if membership else 0
    unread_result = await session.execute(
        select(func.count())
        .select_from(Message)
        .where(
            Message.room_id == room.id,
            Message.deleted_at.is_(None),
            Message.sender_id != current_user.id,
            Message.id > last_read,
        )
    )
    unread_count = unread_result.scalar_one()

    # Сохраняем строгую выборку одного peer и проверку записи через dm_write_allowed.
    peer_id = None
    peer = None
    dm_write_locked = False
    if room.type == "dm":
        peer_row = await session.execute(
            select(RoomMember.user_id).where(
                RoomMember.room_id == room.id,
                RoomMember.user_id != current_user.id,
            )
        )
        peer_id = peer_row.scalar_one_or_none()
        dm_write_locked = not await dm_write_allowed(session, room, current_user)
        if peer_id is not None:
            peer = await session.get(User, peer_id)

    node_row = await session.execute(
        select(TaskStreamNode.id, TaskStreamNode.task_id).where(
            TaskStreamNode.room_id == room.id,
            TaskStreamNode.deleted_at.is_(None),
        )
    )
    node = node_row.first()
    return room, RoomReadData(
        unread_count=unread_count,
        plan_ids=plan_ids,
        owner_plan=owner_plans.get(room.created_by),
        avatar_url=avatar_url,
        peer_id=peer_id,
        peer=peer,
        dm_write_locked=dm_write_locked,
        stream_node=(node.id, node.task_id) if node is not None else None,
    )
