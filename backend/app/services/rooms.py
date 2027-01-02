"""Доступ к комнатам — единая точка для сообщений, тредов и статусов прочтения.

Авторизация на КАЖДОМ действии (CLAUDE.md п.1, IDOR — угроза №1): «состоит ли юзер
в комнате» зависит от типа. Для dm/group — есть ли строка `room_members`. Для канала
(вариант А, п.3) — он участник платформы; строку членства НЕ плодим, она появляется
лениво только под `last_read_message_id`.
"""
from fastapi import HTTPException, status
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.room import Room, RoomMember, RoomPlan
from app.models.user import User
from app.services.chat_access import (
    ChatAccess,
    assert_room_scope,
    assert_scoped_room_access,
    chat_access,
    room_admin,
)
from app.services.chat_contacts import can_contact, expedition_contacts
from app.services.expedition_scope import room_in_expedition, selected_intake
from app.services.graduation import assert_not_graduated
from app.services.visibility import (
    can_message_admin,
    cohort_plan_ranks,
    contact_visible,
    diary_visible,
    intake_visible,
    is_cheap_tariff,
    is_intake_navigator,
    is_torch_hidden,
    plan_visible,
    user_rank,
)

NEWS_CHANNEL_NAME = "Новости"
TORCH_ROOM_NAME = "Грот аргонавтов"


async def load_room(session: AsyncSession, room_id: int) -> Room:
    """Комната существует, иначе 404."""
    stmt = select(Room).where(Room.id == room_id)
    intake = selected_intake(session)
    if intake is not None:
        scope = room_in_expedition(intake, session.info["expedition_viewer"])
        if "chat_access" in session.info:
            scope = ~Room.is_personal | scope
        stmt = stmt.where(scope)
    room = await session.scalar(stmt)
    if room is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Room not found")
    access = session.info.get("chat_access")
    if isinstance(access, ChatAccess):
        assert_room_scope(room, access)
    return room


async def assert_room_access(
    session: AsyncSession, room: Room, user: User
) -> RoomMember | None:
    """Проверить доступ юзера к комнате; вернуть строку членства, если она есть.

    dm/group: нет строки членства → 403. channel: доступ у любого участника
    платформы (вариант А) — вернуть существующую строку или None, НЕ создавая её.

    Исключение — клуб «Факел» (`room.is_torch`, ARG-54): пункт меню виден
    ЛЮБОМУ админу всегда (см. docs/TORCH.md), а не только тому, кто оказался
    членом комнаты (владелец — только первый найденный на момент создания,
    `ensure_torch_room`). Без этой ветки остальные админы получали бы 403 по
    прямому клику на пункт меню.

    Канал (включая новостной, ARG-104 — больше не singleton/кросс-поточный
    исключение) дополнительно гейтится двойным фильтром поток+тариф (ARG-96,
    docs/ROOMS.md): NULL/пусто — доступен всем, иначе только своему набору/
    перечисленным тарифам.

    Личный дневник — особый канал: виден не только владельцу («Все дневники»),
    поэтому чужой дневник дополнительно гейтится потоком владельца (`diary_visible`,
    ARG-112) — не через intake_id самой комнаты (та колонка у личных комнат
    намеренно всегда NULL), а прямым сравнением `intake_id` владельца и смотрящего.
    Тариф владельца по-прежнему НЕ учитывается для видимости по потоку (ARG-112) —
    кроме одного тарифа, у которого гейтится ОБЕ стороны отдельно: держатель самого
    дешёвого тарифа (`is_cheap_tariff`) как СМОТРЯЩИЙ не видит вообще ничьих дневников,
    кроме своего (ARG-114); как ВЛАДЕЛЕЦ его дневник не видит никто, кроме него самого
    и админов (ARG-117) — оба чека независимы друг от друга.
    """
    membership = await session.get(RoomMember, (room.id, user.id))
    access = await chat_access(session, user)
    if access is not None and not room.is_personal:
        await assert_scoped_room_access(session, room, membership, access)
        return membership
    if (
        room.type in {"dm", "group"}
        and not room.torch_scope
        and user.role != "admin"
        and room.intake_id is not None
        and room.intake_id != user.intake_id
    ):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not a member of this room")
    if room.type == "channel":
        if user.role != "admin" and room.is_personal and room.created_by != user.id:
            owner = await session.get(User, room.created_by)
            if (
                owner is None
                or not diary_visible(owner, user)
                or await is_cheap_tariff(session, user)
                or await is_cheap_tariff(session, owner)
            ):
                raise HTTPException(status.HTTP_403_FORBIDDEN, "Not a member of this room")
        elif user.role != "admin" and not room.is_personal:
            if not intake_visible(room.intake_id, user):
                raise HTTPException(status.HTTP_403_FORBIDDEN, "Not a member of this room")
            if not await plan_visible(
                session, RoomPlan.plan_id, RoomPlan.room_id, room.id, user.plan_id
            ):
                raise HTTPException(status.HTTP_403_FORBIDDEN, "Not a member of this room")
        return membership
    if membership is None:
        if user.role == "admin" and room.type == "group" and room.is_torch:
            return None
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Not a member of this room")
    return membership


async def _dm_peer(session: AsyncSession, room: Room, user: User) -> User | None:
    """Второй участник dm-комнаты (не user). None, если состав странный (не dm)."""
    row = (
        await session.execute(
            select(RoomMember.user_id).where(
                RoomMember.room_id == room.id, RoomMember.user_id != user.id
            )
        )
    ).scalar_one_or_none()
    return await session.get(User, row) if row is not None else None


async def dm_write_allowed(session: AsyncSession, room: Room, user: User) -> bool:
    """Односторонний DM админ→игрок (ARG-110, часть B): в dm с НЕ-навигатор-админом
    писать может только участник с рангом тарифа в топ-2 потока (см. visibility.py
    `can_message_admin`) — иначе принять сообщение можно, ответить нельзя. Админ
    (в т.ч. навигатор) и любой dm без админа-собеседника не ограничены.

    `dm_unlocked_by_admin` снимает это ограничение навсегда, если сам админ уже
    написал сюда первым (см. `unlock_dm_by_admin_message`) — независимо от ранга.

    `torch_scope`-dm (заявка в «Факел», ARG-158) ранговым каскадом не гейтится
    вовсе: у выпускника он не имеет смысла (docs/TORCH.md), а вся точка заявки —
    дать написать назначенному админу."""
    if room.type != "dm" or room.torch_scope or room.dm_unlocked_by_admin:
        return True
    access = await chat_access(session, user)
    if access is not None:
        if access.can_administer:
            return True
        peer = await _dm_peer(session, room, user)
        if peer is None:
            return True
        contacts, scoped_ranks = await expedition_contacts(session, access.expedition_id)
        candidate = contacts.get(peer.id)
        if candidate is not None:
            if not candidate.is_admin or candidate.is_navigator:
                return True
        elif peer.role != "admin":
            return True
        rank = scoped_ranks.get(access.plan_id, 0) if access.plan_id is not None else 0
        return can_message_admin(rank, scoped_ranks)
    if user.role == "admin":
        return True
    peer = await _dm_peer(session, room, user)
    if peer is None or peer.role != "admin" or peer.is_navigator:
        return True
    ranks = await cohort_plan_ranks(session, user.intake_id)
    return can_message_admin(user_rank(user, ranks), ranks)


async def unlock_dm_by_admin_message(session: AsyncSession, room: Room, user: User) -> None:
    """Вызывать при отправке (и пересылке) сообщения — до `session.flush()`.

    Не-навигатор-админ, написавший в dm первым, снимает одностороннее
    ограничение для собеседника навсегда (пока не появится обратный механизм
    «заблокировать снова» — сейчас его нет). Идемпотентно: повторные вызовы на
    уже разблокированной комнате не делают лишнего UPDATE."""
    if room.type != "dm" or room.dm_unlocked_by_admin:
        return
    access = await chat_access(session, user)
    can_unlock = (
        user.role == "admin" and not user.is_navigator if access is None
        else access.can_administer and not access.capabilities.is_navigator
    )
    if can_unlock:
        room.dm_unlocked_by_admin = True


async def resync_dm_memberships_after_plan_change(session: AsyncSession, user: User) -> None:
    """При любой смене тарифа синхронизировать dm-членства участника с текущим
    видимым кругом (`contact_visible`, ARG-110) — в обе стороны:

    - Убрать членство в dm с собеседником, который больше не виден по новому
      рангу (понижение) — иначе старый dm остаётся доступен в обход рангового
      каскада (тот же класс проблемы, что и протухшие `room_members` у
      каналов/дневников; для dm/group `assert_room_access` не подчищает это
      само, т.к. смотрит только на факт членства).
    - Вернуть членство, если видимость снова появилась (тариф вернули как
      было) — без этого dm пропадал бы из списка комнат до первого повторного
      сообщения через `POST /api/rooms` (там та же починка есть в `_create_dm`,
      на случай если membership потерялась не через эту функцию — но ждать
      явного клика «новый чат», чтобы просто увидеть уже существующий чат
      обратно в списке, не нужно).

    Проходим по `dm_key` (а не по существующим строкам `room_members`) —
    иначе комнаты, где своя строка уже удалена прошлым понижением, не нашлись
    бы для восстановления. Правим ТОЛЬКО строку САМОГО user, вторая сторона
    своего членства/истории не теряет и не получает лишнего. Дешёвый тариф —
    типичный вызывающий (`update_user`), но правило общее: применяется на
    любую смену `plan_id`, не только на понижение.
    """
    rooms = (
        await session.execute(
            select(Room).where(
                Room.type == "dm",
                or_(Room.dm_key.like(f"{user.id}:%"), Room.dm_key.like(f"%:{user.id}")),
            )
        )
    ).scalars().all()
    if not rooms:
        return
    ranks = await cohort_plan_ranks(session, user.intake_id)
    for room in rooms:
        if room.dm_key is None:
            continue
        lo, hi = room.dm_key.split(":")
        peer_id = int(hi) if int(lo) == user.id else int(lo)
        peer = await session.get(User, peer_id)
        if peer is None:
            continue
        visible = contact_visible(user, peer, ranks)
        membership = await session.get(RoomMember, (room.id, user.id))
        if visible and membership is None:
            session.add(RoomMember(room_id=room.id, user_id=user.id, role_in_room="member"))
        elif not visible and membership is not None:
            await session.delete(membership)
    await session.flush()


async def assert_can_write(
    session: AsyncSession, room: Room, user: User, *, reaction: bool = False
) -> None:
    """Выпускник сохраняет запись в личке с навигатором своего потока и в Гроте,
    если Грот доступен его потоку. Остальная история доступна для чтения.

    Односторонний dm с админом (ARG-110, часть B) — та же 403-граница, не только
    фронтовая маскировка композера (см. dm_write_allowed).

    Отдельное исключение — реакции (`reaction=True`) в новостном канале
    (`room.is_news`): выпускник по-прежнему не может постить/отвечать/редактировать,
    но ставить/снимать реакцию на пост админа может — это не новый контент, только
    отклик на уже видимый. Вызывающая сторона обязана передавать `reaction=True`
    ТОЛЬКО из ручек реакций (`add_reaction`/`remove_reaction`), не из отправки
    сообщений."""
    access = await chat_access(session, user)
    graduated_at = user.graduated_at if access is None or room.is_personal else access.graduated_at
    graduation_applies = access is None or room.is_personal or not access.can_administer
    if graduation_applies and graduated_at is not None and not (reaction and room.is_news):
        torch_available = room.torch_scope and not await is_torch_hidden(session, user)
        if not torch_available:
            peer = await _dm_peer(session, room, user) if room.type == "dm" else None
            if access is None or room.is_personal:
                if peer is None or not is_intake_navigator(user, peer):
                    assert_not_graduated(user)
            else:
                contacts, _ = await expedition_contacts(session, access.expedition_id)
                contact = contacts.get(peer.id) if peer else None
                if contact is None or not contact.is_navigator:
                    raise HTTPException(403, "Graduated participants cannot write here")
    if not await dm_write_allowed(session, room, user):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Cannot write to this admin — no reply permission for your tariff",
        )


def assert_torch_peer_visible(peer: User) -> None:
    """Круг видимости внутри «Факела» (ARG-54, часть 2): любой член клуба
    (`torch_unlocked`) ИЛИ любой админ — без рангового каскада тарифов, тот
    вообще не имеет смысла после выпуска (см. docs/TORCH.md). Не путать с
    `contact_visible`/`cohort_plan_ranks` — это намеренно параллельное,
    более широкое правило, не сужение общего."""
    if not (peer.role == "admin" or peer.torch_unlocked):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "User is outside the club's visible circle"
        )


async def assert_peer_visible(
    session: AsyncSession, current_user: User, peer: User, *, torch: bool = False
) -> None:
    """Точечная проверка на POST /api/rooms (dm/group-invite, ARG-110, часть A):
    peer/приглашаемый должен входить в видимый для current_user круг — та же
    функция, что и GET /api/users/contacts (не дублируем правило). Admin
    неограничен (полный оверсайт, как везде в сервисе).

    `torch=True` — создание/пополнение внутри раздела «Факел» (ARG-54): совсем
    другое правило видимости (см. `assert_torch_peer_visible`), не сужение
    обычного рангового каскада."""
    if torch:
        assert_torch_peer_visible(peer)
        return
    access = await chat_access(session, current_user)
    if access is not None:
        contacts, ranks = await expedition_contacts(session, access.expedition_id)
        candidate = contacts.get(peer.id)
        if candidate is None or not can_contact(access, candidate, ranks):
            raise HTTPException(403, "User is outside your visible circle")
        return
    if current_user.role == "admin":
        return
    ranks = await cohort_plan_ranks(session, current_user.intake_id)
    if not contact_visible(current_user, peer, ranks):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "User is outside your visible circle"
        )


async def assert_can_pin(
    session: AsyncSession, room: Room, user: User, membership: RoomMember | None,
) -> None:
    """Право закрепления (SPEC §4.7): owner комнаты / admin, с учётом типа комнаты.

    Вызывать ПОСЛЕ `assert_room_access` (членство уже проверено). platform-admin —
    всегда; group — только owner; dm — любой из двух участников (owner-роли нет, оба
    равны); канал и прочее для не-admin — 403.
    """
    if await room_admin(session, room, user):
        return
    if room.type == "group" and membership is not None and membership.role_in_room == "owner":
        return
    if room.type == "dm" and membership is not None:
        return
    raise HTTPException(status.HTTP_403_FORBIDDEN, "Not allowed to pin in this room")


async def ensure_news_channel(session: AsyncSession, intake_id: int) -> Room | None:
    """Гарантировать существование новостного канала данного потока (ARG-104).

    Один новостной канал на intake, не на всю платформу (было singleton до
    ARG-104, см. docs/DECISIONS.md). Создаётся лениво: нужен `created_by` =
    первый admin. Если админов ещё нет (совсем свежая БД) — пропускаем, создастся
    при следующем вызове после сидирования. Частичный уникальный индекс
    (uq_rooms_news_per_intake, `WHERE is_news` по `intake_id`) страхует от гонки
    blue/green — параллельный INSERT упадёт с IntegrityError, ловим.
    """
    existing = (
        await session.execute(
            select(Room).where(Room.is_news.is_(True), Room.intake_id == intake_id)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    admin_id = (
        await session.execute(
            select(User.id).where(User.role == "admin").order_by(User.id).limit(1)
        )
    ).scalar_one_or_none()
    if admin_id is None:
        return None  # некому владеть — создадим на следующем старте

    room = Room(
        type="channel",
        name=NEWS_CHANNEL_NAME,
        is_news=True,
        intake_id=intake_id,
        created_by=admin_id,
    )
    session.add(room)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        return (
            await session.execute(
                select(Room).where(Room.is_news.is_(True), Room.intake_id == intake_id)
            )
        ).scalar_one_or_none()
    return room


def dm_key_for(a: int, b: int) -> str:
    """Канонический ключ пары для дедупа личных чатов: 'minId:maxId'."""
    lo, hi = sorted((a, b))
    return f"{lo}:{hi}"


async def get_or_create_dm(
    session: AsyncSession, current: User, peer_id: int | None, *, torch: bool = False
) -> tuple[Room, bool]:
    """Создать личный чат или вернуть существующий по `dm_key` (ARG-110/ARG-158).

    Общая логика для `POST /api/rooms` (обычный self-service DM/`torch=true`
    изнутри раздела «Факел») и `POST /api/torch/apply` (заявка с гейта, до
    тумблера — см. app/api/torch.py, там свой контроль доступа вместо
    self-service проверки на торч, которую этот путь намеренно обходит).
    Возвращает `(room, created)` — вызывающая сторона решает код ответа.
    """
    if peer_id is None or peer_id == current.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Valid peer_id required for dm")
    peer = await session.get(User, peer_id)
    if peer is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Peer user not found")
    access = await chat_access(session, current)
    dm_key = dm_key_for(current.id, peer_id)
    existing = (
        await session.execute(select(Room).where(Room.dm_key == dm_key))
    ).scalar_one_or_none()
    if access is not None and existing is not None and not torch:
        if await session.get(RoomMember, (existing.id, current.id)) is not None:
            return existing, False

    await assert_peer_visible(session, current, peer, torch=torch)
    graduate_navigator_dm = current.graduated_at is not None and is_intake_navigator(current, peer)
    if access is not None and not torch:
        contacts, _ = await expedition_contacts(session, access.expedition_id)
        candidate = contacts.get(peer.id)
        if access.graduated_at is not None and not (candidate and candidate.is_navigator):
            raise HTTPException(403, "Graduated participants can only contact their navigator")
    elif not torch and current.role != "admin" and not graduate_navigator_dm:
        assert_not_graduated(current)

    if existing is not None:
        # dm_key переживает смену тарифа: понижение подчищает членство одной из
        # сторон (resync_dm_memberships_after_plan_change, см. ROOMS.md "Tariff
        # change cleanup"), а комнату — нет. Без восстановления здесь возврат
        # тарифа не возвращал бы старую переписку: dm_key находил бы ту же
        # комнату и просто отдавал её «как есть», без строки членства — тот же
        # 403 на чтение и невозможность написать, что и до отката. Membership
        # чинится симметрично для обеих сторон — так же, как при первом
        # создании ниже, `assert_peer_visible` уже проверил видимость current.
        for uid in (current.id, peer_id):
            if await session.get(RoomMember, (existing.id, uid)) is None:
                session.add(RoomMember(room_id=existing.id, user_id=uid, role_in_room="member"))
        # dm_key уникален по паре — второй отдельной комнаты для того же пира
        # внутри «Факела» завести нельзя (см. docs/TORCH.md): редкий случай, когда
        # два выпускника уже переписывались до выпуска и решили открыть тот же
        # диалог из «Факела» — существующая переписка переезжает в раздел «Факел»
        # целиком (только повышаем, никогда не понижаем обратно), а не дублируется
        # второй комнатой. С этого момента она пропадает из списка Рубки (клиент
        # фильтрует по torch_scope) — история не теряется, просто меняет раздел.
        if torch and not existing.torch_scope:
            existing.torch_scope = True
            existing.intake_id = None
        elif access is None and graduate_navigator_dm and not existing.torch_scope:
            existing.intake_id = current.intake_id
        await session.flush()
        return existing, False

    room_intake_id = None
    if not torch and access is None:
        if current.role == "admin":
            if peer.role != "admin":
                room_intake_id = peer.intake_id
        else:
            room_intake_id = current.intake_id
    room = Room(
        type="dm",
        dm_key=dm_key,
        created_by=current.id,
        intake_id=room_intake_id,
        torch_scope=torch,
    )
    try:
        async with session.begin_nested():
            session.add(room)
            await session.flush()
    except IntegrityError:
        existing = await session.scalar(select(Room).where(Room.dm_key == dm_key))
        if existing is None:
            raise
        if access is not None:
            await assert_room_access(session, existing, current)
        return existing, False

    session.add_all(
        [
            RoomMember(room_id=room.id, user_id=current.id, role_in_room="member"),
            RoomMember(room_id=room.id, user_id=peer_id, role_in_room="member"),
        ]
    )
    await session.flush()
    return room, True


async def ensure_torch_room(session: AsyncSession) -> Room | None:
    """Гарантировать существование group-комнаты клуба «Факел» (ARG-54).

    В отличие от `ensure_news_channel`, это ОДНА комната на всю платформу, не
    на intake — клуб кросс-поточный по конструкции (выпускники разных потоков
    оказываются в одном сообществе). Тот же приём: ленивое создание,
    `created_by` = первый admin, гонка при создании ловится через частичный
    уникальный индекс `uq_rooms_torch_singleton` (`WHERE is_torch`, без
    партиционирования по intake_id — сравни с новостным каналом).
    """
    existing = (
        await session.execute(select(Room).where(Room.is_torch.is_(True)))
    ).scalar_one_or_none()
    if existing is not None:
        return existing

    admin_id = (
        await session.execute(
            select(User.id).where(User.role == "admin").order_by(User.id).limit(1)
        )
    ).scalar_one_or_none()
    if admin_id is None:
        return None  # некому владеть — создадим при следующем вызове

    room = Room(
        type="group",
        name=TORCH_ROOM_NAME,
        is_torch=True,
        torch_scope=True,
        created_by=admin_id,
    )
    session.add(room)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        return (
            await session.execute(select(Room).where(Room.is_torch.is_(True)))
        ).scalar_one_or_none()
    session.add(RoomMember(room_id=room.id, user_id=admin_id, role_in_room="owner"))
    await session.flush()
    return room


async def get_or_create_channel_membership(
    session: AsyncSession, room: Room, user: User
) -> RoomMember:
    """Ленивое членство в канале — только ради хранения last_read_message_id (п.3)."""
    membership = await session.get(RoomMember, (room.id, user.id))
    if membership is None:
        membership = RoomMember(
            room_id=room.id, user_id=user.id, role_in_room="member"
        )
        session.add(membership)
        await session.flush()
    return membership
