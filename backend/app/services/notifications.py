"""Лента уведомлений и генерация уведомлений при новом сообщении.

Вызывается из эндпоинтов отправки (messages.py) в той же транзакции. Правила
получателей (см. CLAUDE.md — треды плоские, п.2):
- ответ в тред → автору КОРНЯ треда (это и есть «ответили на твоё сообщение»);
- личка (верхний уровень в dm) → второму участнику;
- пост в новостях (верхний уровень в is_news канале) → участникам потока канала, кроме автора.
Себе уведомление не создаём. Доставка в реальном времени — персональный канал
`user:{id}` в Redis pub/sub (publish_user_event).
"""
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta

from sqlalchemy import ColumnElement, and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import after_commit
from app.models.message import Message
from app.models.notification import Notification
from app.models.room import Room, RoomMember
from app.models.user import User
from app.schemas.notification import NotificationListOut, NotificationOut
from app.services import push as push_service
from app.services.notify_prefs import push_allowed
from app.services.redaction import redact_zoom_links
from app.services.text_marks import preview_text
from app.services.visibility import cheap_tariff_user_ids, is_cheap_tariff, is_torch_hidden
from app.ws import schemas as ws_schemas
from app.ws.pubsub import publish_user_event

logger = logging.getLogger(__name__)

_PREVIEW_LEN = 120


def _preview(content: str | None) -> str | None:
    return preview_text(content, _PREVIEW_LEN)


# Сколько держим прочитанное в ленте после прочтения, прежде чем убрать из выдачи
# (не из БД — строка остаётся, просто перестаёт попадать в этот запрос).
READ_FEED_RETENTION = timedelta(hours=48)


def _redacted_preview(kind: str, body: str | None, viewer_is_cheap_tariff: bool) -> str | None:
    """ARG-116: та же Zoom-маскировка, что и в самой Рубке (ARG-115) — только для
    уведомлений о новости (`kind == "news"`), только для дешёвого тарифа."""
    preview = _preview(body)
    if preview is not None and kind == "news" and viewer_is_cheap_tariff:
        preview = redact_zoom_links(preview)
    return preview


def notification_visibility(
    viewer: User, torch_hidden: bool, intake_id: int | None,
) -> ColumnElement[bool]:
    is_admin = viewer.role == "admin"
    scope = intake_id if is_admin else viewer.intake_id
    foreign_news: ColumnElement[bool] = Room.is_news.is_(True)
    if not is_admin and scope is not None:
        foreign_news = and_(foreign_news, Room.intake_id.is_distinct_from(scope))

    excluded_room: ColumnElement[bool] = foreign_news
    if scope is not None or not is_admin:
        owner_other_intake = select(User.id).correlate(Room).where(
            User.id == Room.created_by,
            User.id != viewer.id,
            User.intake_id.is_distinct_from(scope),
        )
        if is_admin:
            # У админа дневники владельцев без потока видны как общие.
            owner_other_intake = owner_other_intake.where(User.intake_id.is_not(None))

        excluded_room = or_(
            excluded_room,
            and_(Room.is_personal.is_(True), owner_other_intake.exists()),
            and_(
                Room.is_personal.is_(False),
                Room.torch_scope.is_(False),
                Room.intake_id.is_not(None),
                Room.intake_id.is_distinct_from(scope),
            ),
        )

    hidden_room = select(Room.id).where(Room.id == Notification.room_id, excluded_room).exists()
    visible = and_(Notification.user_id == viewer.id, ~hidden_room)
    if torch_hidden:
        visible = and_(visible, Notification.kind != "torch_granted")
    return visible


async def count_unread_notifications(
    session: AsyncSession, viewer: User, torch_hidden: bool, intake_id: int | None,
) -> int:
    stmt = (
        select(func.count())
        .select_from(Notification)
        .where(
            notification_visibility(viewer, torch_hidden, intake_id),
            Notification.read_at.is_(None),
        )
    )
    return (await session.execute(stmt)).scalar_one()


async def mark_message_notifications_read(
    session: AsyncSession, user_id: int, target: Message
) -> None:
    """Отметить уведомления до прочитанного сообщения в той же ленте или ветке."""
    read_messages = select(Message.id).where(
        Message.room_id == target.room_id,
        Message.id <= target.id,
        Message.thread_root_id == target.thread_root_id,
    )
    await _mark_notifications_for_messages(session, user_id, target.room_id,
                                           Notification.message_id.in_(read_messages))


async def mark_visible_notifications_read(
    session: AsyncSession, user_id: int, room_id: int, ids: list[int]
) -> None:
    await _mark_notifications_for_messages(session, user_id, room_id,
                                           Notification.message_id.in_(ids))


async def _mark_notifications_for_messages(
    session: AsyncSession, user_id: int, room_id: int, matches: ColumnElement[bool]
) -> None:
    changed_id = await session.scalar(
        update(Notification)
        .where(
            Notification.user_id == user_id,
            Notification.room_id == room_id,
            Notification.read_at.is_(None),
            matches,
        )
        .values(read_at=func.now())
        .returning(Notification.id)
    )
    if changed_id is not None:
        after_commit(session, _notif_hook(user_id, {"type": "notification.read"}))


async def get_notification_feed(
    session: AsyncSession,
    viewer: User,
    *,
    before: int | None = None,
    limit: int,
    intake_id: int | None = None,
) -> NotificationListOut:
    """Непрочитанные + прочитанные не старше READ_FEED_RETENTION (курсор по id)
    + счётчик непрочитанных. Старое прочитанное не удаляется — просто не попадает
    в эту выдачу (см. docs/NOTIFICATIONS.md)."""
    read_cutoff = datetime.now(UTC) - READ_FEED_RETENTION
    torch_hidden = await is_torch_hidden(session, viewer)
    # outer join: у системных уведомлений (cabin_granted/admin) actor_id/message_id пусты.
    stmt = (
        select(Notification, User.display_name, Message.content)
        .outerjoin(User, User.id == Notification.actor_id)
        .outerjoin(Message, Message.id == Notification.message_id)
        .where(
            notification_visibility(viewer, torch_hidden, intake_id),
            or_(Notification.read_at.is_(None), Notification.read_at >= read_cutoff),
        )
        .order_by(Notification.id.desc())
        .limit(limit)
    )
    if before is not None:
        stmt = stmt.where(Notification.id < before)
    rows = (await session.execute(stmt)).all()
    # ARG-116: Zoom-ссылка в тексте новости скрыта в самой Рубке (ARG-115) — та же
    # маскировка нужна и здесь, иначе колокольчик её всё равно покажет.
    cheap_tariff = await is_cheap_tariff(session, viewer)
    items = [
        NotificationOut(
            id=n.id,
            kind=n.kind,
            room_id=n.room_id,
            message_id=n.message_id,
            actor_id=n.actor_id,
            actor_name=actor_name,
            preview=_redacted_preview(
                n.kind, n.body if n.kind == "admin" else content, cheap_tariff
            ),
            ref_date=n.ref_date,
            title=n.title,
            task_id=n.task_id,
            group_count=n.group_count,
            created_at=n.created_at,
            read_at=n.read_at,
        )
        for n, actor_name, content in rows
    ]
    return NotificationListOut(
        items=items,
        unread_count=await count_unread_notifications(session, viewer, torch_hidden, intake_id),
    )


async def _reply_recipient(session: AsyncSession, message: Message) -> int | None:
    """Автор корня треда (кому ответили)."""
    root = await session.get(Message, message.thread_root_id)
    if root is None or root.sender_id == message.sender_id:
        return None
    return root.sender_id


async def _quote_recipient(session: AsyncSession, message: Message) -> int | None:
    """Автор процитированного сообщения (кому «ответили цитатой»). Ортогонально
    _reply_recipient — цитата не трогает thread_root_id, поэтому это отдельная,
    более низкоприоритетная ветка (см. on_new_message: setdefault)."""
    if message.quoted_message_id is None:
        return None
    quoted = await session.get(Message, message.quoted_message_id)
    if quoted is None or quoted.sender_id == message.sender_id:
        return None
    return quoted.sender_id


async def _dm_recipient(session: AsyncSession, message: Message) -> int | None:
    """Второй участник личного чата."""
    recipient: int | None = await session.scalar(
        select(RoomMember.user_id).where(
            RoomMember.room_id == message.room_id,
            RoomMember.user_id != message.sender_id,
        )
    )
    return recipient


def _news_recipient_filter(intake_id: int | None) -> ColumnElement[bool]:
    return and_(
        User.intake_id.is_not(None),
        User.intake_id == intake_id,
        User.role == "participant",
        User.is_observer.is_(False),
    )


async def _news_recipients(
    session: AsyncSession, sender_id: int, intake_id: int | None
) -> list[int]:
    recipients = await session.scalars(
        select(User.id).where(User.id != sender_id, _news_recipient_filter(intake_id))
    )
    return list(recipients)


# @упоминание: `@username` — латиница/цифры/подчёркивание (как в Telegram-нике).
# Границу слева держим на неслове, чтобы не ловить e-mail (foo@bar) и т.п.
_MENTION_RE = re.compile(r"(?<![\w@])@([A-Za-z0-9_]{1,32})")


def _mentioned_usernames(content: str | None) -> set[str]:
    """Уникальные @ники из текста, в нижнем регистре (сравнение регистронезависимо)."""
    if not content:
        return set()
    return {m.lower() for m in _MENTION_RE.findall(content)}


async def _room_user_ids(session: AsyncSession, room: Room) -> set[int] | None:
    """Кто имеет доступ к комнате (для проверки права на упоминание).

    channel — доступ у всех участников платформы (вариант А), возвращаем None как
    «все». dm/group — только по строкам членства (IDOR: нельзя пинговать чужого,
    кто не в комнате).
    """
    if room.type == "channel":
        return None
    rows = await session.execute(
        select(RoomMember.user_id).where(RoomMember.room_id == room.id)
    )
    return set(rows.scalars().all())


async def _mention_recipient_ids(
    session: AsyncSession, message: Message, room: Room
) -> list[int]:
    """id пользователей, упомянутых через @ в тексте и имеющих доступ к комнате.

    Себя не уведомляем. Для dm/group упоминание чужого (не участника) молча
    игнорируем — уведомление ушло бы тому, кто комнату даже не видит.
    """
    usernames = _mentioned_usernames(message.content)
    if not usernames:
        return []
    rows = await session.execute(
        select(User.id, User.username, User.is_observer).where(
            func.lower(User.username).in_(usernames)
        )
    )
    allowed = await _room_user_ids(session, room)
    result: list[int] = []
    for uid, _username, is_observer in rows.all():
        if uid == message.sender_id:
            continue
        if is_observer:  # у наблюдателя нет ленты уведомлений
            continue
        if allowed is not None and uid not in allowed:
            continue
        result.append(uid)
    return result


async def _recipients(
    session: AsyncSession, message: Message, room: Room
) -> tuple[str, list[int]]:
    """(kind, [user_id]) получателей для этого сообщения. Пусто → уведомлять некого."""
    if message.thread_root_id is not None:
        recipient = await _reply_recipient(session, message)
        return "reply", [recipient] if recipient is not None else []
    if room.type == "dm":
        recipient = await _dm_recipient(session, message)
        return "dm", [recipient] if recipient is not None else []
    if room.is_news:
        return "news", await _news_recipients(session, message.sender_id, room.intake_id)
    # Верхнеуровневые сообщения в группах/личных каналах — только бейдж непрочитанных.
    return "", []


def _push_hook(
    user_id: int, payload: dict[str, object]
) -> Callable[[], Awaitable[None]]:
    """Обёртка: enqueue_push синхронный, а after_commit ждёт корутину-фабрику."""

    async def hook() -> None:
        push_service.enqueue_push(user_id, payload)

    return hook


def _notif_hook(
    user_id: int, event: dict[str, object]
) -> Callable[[], Awaitable[None]]:
    """Фабрика хука WS-уведомления. Явная (не лямбда) — иначе mypy не выводит тип
    и корректно связывает значение в цикле, без ловушки позднего замыкания."""

    async def hook() -> None:
        await publish_user_event(user_id, event)

    return hook


async def on_new_message(
    session: AsyncSession, message: Message, room: Room, sender: User
) -> None:
    """Создать уведомления по новому сообщению и разослать их в реальном времени.

    Не должна ронять основной путь отправки: любую ошибку логируем и глотаем.
    """
    try:
        # Основной вид (reply/dm/news) + @упоминания. Один пользователь получает не
        # более одного уведомления по сообщению: основной вид приоритетнее mention
        # (не пингуем дважды того, кому и так «ответили»/пришла личка).
        kind, recipient_ids = await _recipients(session, message, room)
        kind_by_uid: dict[int, str] = {uid: kind for uid in recipient_ids}
        # Цитата (Telegram-style «ответить») — второй, более тихий слой: не отбирает
        # kind у треда/лички/новости (setdefault), reply переиспользуем как есть.
        quoted_uid = await _quote_recipient(session, message)
        if quoted_uid is not None:
            kind_by_uid.setdefault(quoted_uid, "reply")
        for uid in await _mention_recipient_ids(session, message, room):
            kind_by_uid.setdefault(uid, "mention")
        if not kind_by_uid:
            return

        # Применяем границу Рубки также к ответам, цитатам и упоминаниям.
        recipients = select(User.id, User.settings).where(User.id.in_(kind_by_uid))
        if room.is_news:
            recipients = recipients.where(_news_recipient_filter(room.intake_id))
        settings_by_uid: dict[int, dict[str, object]] = dict(
            (await session.execute(recipients)).tuples().all()
        )
        kind_by_uid = {uid: kind_by_uid[uid] for uid in settings_by_uid}
        if not kind_by_uid:
            return

        preview = _preview(message.content)
        preview_redacted = redact_zoom_links(preview) if preview is not None else None
        cheap_tariff_uids: set[int] = set()
        if preview_redacted != preview and "news" in kind_by_uid.values():
            cheap_tariff_uids = await cheap_tariff_user_ids(
                session, [uid for uid, k in kind_by_uid.items() if k == "news"]
            )
        # Личка группируется по автору, новости — по каналу независимо от автора.
        dm_uids = [uid for uid, kind in kind_by_uid.items() if kind == "dm"]
        news_uids = [uid for uid, kind in kind_by_uid.items() if kind == "news"]
        existing_by_uid: dict[int, Notification] = {}
        if dm_uids or news_uids:
            existing_rows = await session.scalars(
                select(Notification)
                .where(
                    Notification.room_id == message.room_id,
                    Notification.read_at.is_(None),
                    or_(
                        and_(
                            Notification.kind == "dm",
                            Notification.user_id.in_(dm_uids),
                            Notification.actor_id == sender.id,
                        ),
                        and_(
                            Notification.kind == "news",
                            Notification.user_id.in_(news_uids),
                        ),
                    ),
                )
                .order_by(Notification.id)
                .with_for_update()
            )
            # В старых данных может быть несколько непрочитанных строк одного канала.
            existing_by_uid = {row.user_id: row for row in existing_rows}

        new_rows: list[Notification] = []
        updated_rows: list[Notification] = []
        for uid, row_kind in kind_by_uid.items():
            existing = existing_by_uid.get(uid)
            if existing is not None:
                existing.actor_id = sender.id
                existing.message_id = message.id
                existing.group_count += 1
                existing.created_at = func.now()
                updated_rows.append(existing)
            else:
                new_rows.append(
                    Notification(
                        user_id=uid,
                        kind=row_kind,
                        room_id=message.room_id,
                        message_id=message.id,
                        actor_id=sender.id,
                    )
                )
        session.add_all(new_rows)
        await session.flush()  # присваивает id и created_at (нужны для payload)
        rows = new_rows + updated_rows
        for row in rows:
            await session.refresh(row)
            row_preview = (
                preview_redacted if row.user_id in cheap_tariff_uids else preview
            )
            out = NotificationOut(
                id=row.id,
                kind=row.kind,
                room_id=row.room_id,
                message_id=row.message_id,
                actor_id=row.actor_id,
                actor_name=sender.display_name,
                preview=row_preview,
                ref_date=None,
                group_count=row.group_count,
                created_at=row.created_at,
                read_at=row.read_at,
            )
            # Сайд-эффекты откладываем до commit: WS/push про уведомление не
            # должны уходить, если сообщение в итоге не закоммитится (откат).
            # Дефолт-аргументы лямбд связывают значения текущей итерации.
            notif_event = ws_schemas.notification_new_event(out)
            after_commit(session, _notif_hook(row.user_id, notif_event))
            if push_allowed(settings_by_uid.get(row.user_id), row.kind):
                # Клик по push ведёт в приложение: новости — на /news (канал
                # авто-открывается), остальные комнаты открываются через ленту на /.
                url = "/news" if row.kind == "news" else "/"
                payload = push_service.build_payload(
                    title=sender.display_name,
                    body=row_preview,
                    url=url,
                    tag=f"room-{message.room_id}",
                )
                after_commit(
                    session,
                    _push_hook(row.user_id, payload),
                )
    except Exception:
        logger.exception("Failed to create notifications for message %s", message.id)


async def broadcast_admin(
    session: AsyncSession, title: str, body: str
) -> int:
    """Разослать админ-уведомление всем пользователям платформы.

    Создаёт по строке в ленте каждому + WS-событие + нативный push тем, у кого
    включён тумблер `admin`. В отличие от message-driven путей, тут ошибку НЕ
    глотаем — это явное действие админа, ему важно знать результат. Возвращает
    число адресатов.
    """
    # Наблюдателей исключаем: ленты уведомлений у них нет (пассивный доступ).
    users = (
        await session.execute(
            select(User.id, User.settings).where(User.is_observer.is_(False))
        )
    ).tuples().all()
    preview = _preview(body)
    for uid, user_settings in users:
        row = Notification(user_id=uid, kind="admin", title=title, body=body)
        session.add(row)
        await session.flush()
        await session.refresh(row)
        out = NotificationOut(
            id=row.id,
            kind="admin",
            room_id=None,
            message_id=None,
            actor_id=None,
            actor_name=None,
            preview=preview,
            ref_date=None,
            title=title,
            created_at=row.created_at,
            read_at=row.read_at,
        )
        notif_event = ws_schemas.notification_new_event(out)
        after_commit(session, _notif_hook(uid, notif_event))
        if push_allowed(user_settings, "admin"):
            payload = push_service.build_payload(
                title=title, body=preview, url="/", tag=f"admin-{row.id}"
            )
            after_commit(session, _push_hook(uid, payload))
    return len(users)


async def notify_cabin_granted(session: AsyncSession, user_id: int) -> None:
    """Уведомить участника, что админ открыл ему раздел «Каюта».

    Системное уведомление без привязки к комнате (room_id пуст) и без автора —
    клик по нему ведёт в /cabin (обрабатывается на фронте по kind). Идемпотентности
    не требуется: вызывается только на переходе флага false→true. Ошибку логируем и
    глотаем, чтобы не ронять сам PATCH пользователя.
    """
    try:
        row = Notification(user_id=user_id, kind="cabin_granted")
        session.add(row)
        await session.flush()
        await session.refresh(row)
        out = NotificationOut(
            id=row.id,
            kind="cabin_granted",
            room_id=None,
            message_id=None,
            actor_id=None,
            actor_name=None,
            preview=None,
            ref_date=None,
            created_at=row.created_at,
            read_at=row.read_at,
        )
        notif_event = ws_schemas.notification_new_event(out)
        after_commit(session, _notif_hook(user_id, notif_event))
        user_settings = await session.scalar(
            select(User.settings).where(User.id == user_id)
        )
        if push_allowed(user_settings, "cabin_granted"):
            payload = push_service.build_payload(
                title="Открыт доступ к разделу «Каюта»",
                body="Нажмите, чтобы перейти",
                url="/cabin",
                tag="cabin-granted",
            )
            after_commit(session, _push_hook(user_id, payload))
    except Exception:
        logger.exception("Failed to create cabin_granted notification for user %s", user_id)


async def notify_torch_granted(session: AsyncSession, user_id: int) -> None:
    """Уведомить участника, что админ открыл ему раздел «Грот» (бывший «Факел»).

    Системное уведомление без привязки к комнате/автору (room_id/actor_id пусты) —
    клик по нему ведёт в /torch (обрабатывается на фронте по kind). Вызывается
    только на переходе `torch_unlocked` false→true (см. `grant_torch_access`),
    идемпотентности внутри не требуется. Ошибку логируем и глотаем, чтобы не
    ронять сам admin-эндпоинт тумблера.
    """
    try:
        row = Notification(user_id=user_id, kind="torch_granted")
        session.add(row)
        await session.flush()
        await session.refresh(row)
        out = NotificationOut(
            id=row.id,
            kind="torch_granted",
            room_id=None,
            message_id=None,
            actor_id=None,
            actor_name=None,
            preview=None,
            ref_date=None,
            created_at=row.created_at,
            read_at=row.read_at,
        )
        notif_event = ws_schemas.notification_new_event(out)
        after_commit(session, _notif_hook(user_id, notif_event))
        user_settings = await session.scalar(
            select(User.settings).where(User.id == user_id)
        )
        if push_allowed(user_settings, "torch_granted"):
            payload = push_service.build_payload(
                title="Открыт доступ к разделу «Грот»",
                body="Нажмите, чтобы перейти",
                url="/torch",
                tag="torch-granted",
            )
            after_commit(session, _push_hook(user_id, payload))
    except Exception:
        logger.exception("Failed to create torch_granted notification for user %s", user_id)


async def notify_task_comment(
    session: AsyncSession, user_id: int, task_id: int, task_title: str
) -> None:
    """Комментарий администратора к сдаче: колокольчик и push её владельцу."""
    try:
        user = await session.get(User, user_id)
        if user is None or user.is_observer:
            return
        row = Notification(user_id=user_id, kind="task_comment", task_id=task_id)
        session.add(row)
        await session.flush()
        await session.refresh(row)
        out = NotificationOut(
            id=row.id,
            kind="task_comment",
            room_id=None,
            message_id=None,
            actor_id=None,
            actor_name=None,
            preview=None,
            ref_date=None,
            task_id=task_id,
            created_at=row.created_at,
            read_at=row.read_at,
        )
        after_commit(session, _notif_hook(user_id, ws_schemas.notification_new_event(out)))
        if push_allowed(user.settings, "task_comment"):
            payload = push_service.build_payload(
                title="Администратор оставил комментарий к вашей сдаче",
                body=task_title,
                url=f"/tasks/{task_id}",
                tag=f"task-comment-{task_id}",
            )
            after_commit(session, _push_hook(user_id, payload))
    except Exception:
        logger.exception("Failed to create task_comment notification for user %s", user_id)


async def notify_task_returned(
    session: AsyncSession, user_id: int, task_id: int, task_title: str
) -> None:
    """Уведомить участника, что его сдача возвращена на доработку.

    Системное уведомление без привязки к комнате/автору (room_id/actor_id пусты) —
    клик ведёт в /tasks/{task_id} (task_id задан, обрабатывается на фронте по kind).
    Ошибку логируем и глотаем, чтобы не ронять сам review.
    """
    try:
        row = Notification(user_id=user_id, kind="task_returned", task_id=task_id)
        session.add(row)
        await session.flush()
        await session.refresh(row)
        out = NotificationOut(
            id=row.id,
            kind="task_returned",
            room_id=None,
            message_id=None,
            actor_id=None,
            actor_name=None,
            preview=None,
            ref_date=None,
            task_id=task_id,
            created_at=row.created_at,
            read_at=row.read_at,
        )
        notif_event = ws_schemas.notification_new_event(out)
        after_commit(session, _notif_hook(user_id, notif_event))
        user_settings = await session.scalar(
            select(User.settings).where(User.id == user_id)
        )
        if push_allowed(user_settings, "task_returned"):
            payload = push_service.build_payload(
                title="Задача возвращена на доработку",
                body=task_title,
                url=f"/tasks/{task_id}",
                tag=f"task-returned-{task_id}",
            )
            after_commit(session, _push_hook(user_id, payload))
    except Exception:
        logger.exception(
            "Failed to create task_returned notification for user %s", user_id
        )


async def notify_survey_submitted(session: AsyncSession, submitter_name: str) -> None:
    """Уведомить всех админов, что участник сдал выпускную анкету.

    Бёрст без привязки к actor_id/room_id (в отличие от DM): пока у админа висит
    непрочитанная строка `survey_submitted`, следующая сдача просто растит её
    `group_count`, а не заводит новую — несколько анкет подряд стакаются в одно
    «N новых анкет» вместо N отдельных уведомлений. Системное уведомление
    (room/message/actor пусты), клик ведёт в /admin/survey. Ошибку логируем и
    глотаем, чтобы не ронять сам сабмит анкеты.
    """
    try:
        admins = (
            await session.execute(
                select(User.id, User.settings).where(User.role == "admin")
            )
        ).tuples().all()
        if not admins:
            return
        admin_ids = [uid for uid, _ in admins]
        settings_by_uid = {uid: prefs for uid, prefs in admins}

        existing_rows = (
            (
                await session.execute(
                    select(Notification).where(
                        Notification.user_id.in_(admin_ids),
                        Notification.kind == "survey_submitted",
                        Notification.read_at.is_(None),
                    )
                )
            )
            .scalars()
            .all()
        )
        existing_by_uid = {row.user_id: row for row in existing_rows}

        new_rows: list[Notification] = []
        updated_rows: list[Notification] = []
        for uid in admin_ids:
            existing = existing_by_uid.get(uid)
            if existing is not None:
                existing.group_count += 1
                existing.created_at = func.now()
                updated_rows.append(existing)
            else:
                new_rows.append(Notification(user_id=uid, kind="survey_submitted"))
        session.add_all(new_rows)
        await session.flush()

        for row in new_rows + updated_rows:
            await session.refresh(row)
            out = NotificationOut(
                id=row.id,
                kind="survey_submitted",
                room_id=None,
                message_id=None,
                actor_id=None,
                actor_name=None,
                preview=None,
                ref_date=None,
                group_count=row.group_count,
                created_at=row.created_at,
                read_at=row.read_at,
            )
            notif_event = ws_schemas.notification_new_event(out)
            after_commit(session, _notif_hook(row.user_id, notif_event))
            if push_allowed(settings_by_uid.get(row.user_id), "survey_submitted"):
                title = (
                    "Новая анкета"
                    if row.group_count == 1
                    else f"Новых анкет: {row.group_count}"
                )
                payload = push_service.build_payload(
                    title=title,
                    body=submitter_name,
                    url="/admin/survey",
                    tag="survey-submitted",
                )
                after_commit(session, _push_hook(row.user_id, payload))
    except Exception:
        logger.exception("Failed to create survey_submitted notifications")
