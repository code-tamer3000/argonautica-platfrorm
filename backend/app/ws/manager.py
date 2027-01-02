"""Реестр WebSocket-соединений в пределах одного процесса.

Доставка между воркерами идёт через Redis pub/sub (см. `pubsub.py`); этот реестр —
последняя миля: раздать пришедшее из шины событие локальным сокетам, подписанным на
комнату. Один инстанс `manager` на процесс.
"""
from collections.abc import Callable
from typing import Any

from fastapi import HTTPException, WebSocket
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import SessionLocal
from app.models.intake import ExpeditionSession
from app.models.user import User
from app.services.chat_access import chat_access
from app.services.rooms import assert_room_access, load_room


class Conn:
    """Одно WebSocket-соединение: сокет + кто за ним + на какие комнаты подписан."""

    def __init__(
        self, websocket: WebSocket, user: User, is_cheap_tariff: bool = False
    ) -> None:
        self.websocket = websocket
        self.user = user
        self.subscribed: set[int] = set()
        # Снимок на момент коннекта (ARG-115), как graduated_at на user —
        # смена тарифа посреди сессии подхватится на переподключении, не раньше.
        self.is_cheap_tariff = is_cheap_tariff

    async def refresh_scoped_user(self, session: AsyncSession) -> User:
        user = await session.get(User, self.user.id)
        if user is None or user.must_change_password or user.survey_required:
            raise HTTPException(403, "Account unavailable")
        session.info["chat_credentials"] = self.websocket.state.chat_credentials
        access = await chat_access(session, user)
        if access is not None:
            self.is_cheap_tariff = access.cheap_tariff
        sid = self.websocket.state.expedition_sid
        if sid:
            legacy = await session.get(ExpeditionSession, sid)
            if legacy and legacy.user_id == user.id:
                session.info.update(
                    expedition_intake_id=legacy.intake_id, expedition_viewer=user.id,
                )
        return user

    @property
    def scoped(self) -> bool:
        return getattr(self.websocket.state, "chat_credentials", None) is not None

    async def send_json(
        self, payload: dict[str, Any], *, room_id: int | None = None,
        per_conn: Callable[["Conn"], dict[str, Any]] | None = None,
    ) -> bool:
        """Check room fanout against live rights; return false for a closed socket."""
        try:
            if self.scoped:
                async with SessionLocal() as session:
                    try:
                        user = await self.refresh_scoped_user(session)
                    except HTTPException:
                        await self.websocket.close(code=1008)
                        return False
                    if room_id is not None:
                        try:
                            room = await load_room(session, room_id)
                            await assert_room_access(session, room, user)
                        except HTTPException:
                            manager.unsubscribe(self, room_id)
                            return True
                    await self.websocket.send_json(per_conn(self) if per_conn else payload)
                    return True

            sid = getattr(self.websocket.state, "expedition_sid", None)
            if sid:
                async with SessionLocal() as session:
                    context = await session.get(ExpeditionSession, sid)
                    revision = context.revision if context else None
                    if revision != self.websocket.state.expedition_revision:
                        await self.websocket.close(code=1008)
                        return False
            await self.websocket.send_json(per_conn(self) if per_conn else payload)
            return True
        except Exception:
            return False


class ConnectionManager:
    def __init__(self) -> None:
        self._rooms: dict[int, set[Conn]] = {}
        self._conns: set[Conn] = set()
        # user_id -> его соединения (может быть несколько вкладок/устройств).
        # Нужен для персональной доставки уведомлений, не привязанной к комнате.
        self._users: dict[int, set[Conn]] = {}

    def register(self, conn: Conn) -> None:
        self._conns.add(conn)
        self._users.setdefault(conn.user.id, set()).add(conn)

    def unregister(self, conn: Conn) -> None:
        self._conns.discard(conn)
        peers = self._users.get(conn.user.id)
        if peers is not None:
            peers.discard(conn)
            if not peers:
                del self._users[conn.user.id]
        for room_id in list(conn.subscribed):
            self._unbind(conn, room_id)
        conn.subscribed.clear()

    def subscribe(self, conn: Conn, room_id: int) -> None:
        conn.subscribed.add(room_id)
        self._rooms.setdefault(room_id, set()).add(conn)

    def unsubscribe(self, conn: Conn, room_id: int) -> None:
        conn.subscribed.discard(room_id)
        self._unbind(conn, room_id)

    def _unbind(self, conn: Conn, room_id: int) -> None:
        peers = self._rooms.get(room_id)
        if peers is not None:
            peers.discard(conn)
            if not peers:
                del self._rooms[room_id]

    async def fanout_room(
        self,
        room_id: int,
        payload: dict[str, Any],
        per_conn: Callable[[Conn], dict[str, Any]] | None = None,
    ) -> None:
        """Раздать событие подписчикам комнаты; мёртвые соединения снять.

        `per_conn` (ARG-115, Zoom-ссылки в новостях) — вместо одного payload'а всем,
        построить его индивидуально по получателю (напр. убрать/подменить поле для
        дешёвого тарифа). Без него поведение как раньше — один и тот же payload."""
        for conn in list(self._rooms.get(room_id, ())):
            if room_id not in conn.subscribed:
                continue
            if not await conn.send_json(payload, room_id=room_id, per_conn=per_conn):
                self.unregister(conn)

    async def fanout_user(self, user_id: int, payload: dict[str, Any]) -> None:
        """Раздать событие всем соединениям конкретного юзера (уведомления)."""
        notification = payload.get("notification")
        room_id = notification.get("room_id") if isinstance(notification, dict) else None
        for conn in list(self._users.get(user_id, ())):
            if not await conn.send_json(payload, room_id=room_id):
                self.unregister(conn)

    async def broadcast(self, payload: dict[str, Any]) -> None:
        """Раздать событие всем соединениям процесса (presence)."""
        for conn in list(self._conns):
            if not await conn.send_json(payload):
                self.unregister(conn)

    def connection_count(self) -> int:
        """Живых WebSocket-соединений в этом процессе (для админ-мониторинга)."""
        return len(self._conns)


manager = ConnectionManager()
