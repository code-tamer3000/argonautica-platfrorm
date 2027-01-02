"""Сборка RoomOut из комнаты и уже загруженных данных."""

from dataclasses import dataclass, field

from app.models.room import Room
from app.models.user import User
from app.schemas.room import RoomOut
from app.services.visibility import is_intake_navigator


@dataclass(frozen=True)
class RoomReadData:
    unread_count: int = 0
    plan_ids: list[int] = field(default_factory=list)
    owner_plan: tuple[int | None, str | None] | None = None
    avatar_url: str | None = None
    peer_id: int | None = None
    peer: User | None = None
    dm_write_locked: bool = False
    scoped_dm: bool = False
    peer_is_scoped_navigator: bool = False


def build_room_out(
    room: Room,
    *,
    data: RoomReadData | None = None,
    viewer: User | None = None,
) -> RoomOut:
    item = RoomOut.model_validate(room)
    if data is None:
        return item

    item.plan_ids = data.plan_ids
    item.unread_count = data.unread_count
    if room.is_personal and data.owner_plan is not None:
        item.owner_plan_id, item.owner_plan_name = data.owner_plan
    if room.is_personal or room.type == "group":
        item.avatar_url = data.avatar_url
    if room.type == "dm":
        item.peer_id = data.peer_id
        item.dm_write_locked = data.dm_write_locked
        if data.scoped_dm:
            item.intake_id = None
            item.peer_is_intake_navigator = data.peer_is_scoped_navigator
        elif data.peer is not None and viewer is not None:
            item.peer_intake_id = data.peer.intake_id
            item.peer_is_intake_navigator = is_intake_navigator(viewer, data.peer)
    return item
