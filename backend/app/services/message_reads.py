"""Unread messages shared by the room list, room detail, feed and jump navigation."""
from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import aliased

from app.models.message import Message
from app.models.room import RoomMember, RoomReadRanges


def unread_messages(user_id: int) -> Select[tuple[int, int, int | None]]:
    root = aliased(Message)
    return (
        select(Message.id, Message.room_id, Message.thread_root_id)
        .outerjoin(RoomMember, (RoomMember.room_id == Message.room_id)
                   & (RoomMember.user_id == user_id))
        .outerjoin(RoomReadRanges, (RoomReadRanges.room_id == Message.room_id)
                   & (RoomReadRanges.user_id == user_id))
        .outerjoin(root, root.id == Message.thread_root_id)
        .where(
            Message.sender_id != user_id,
            Message.deleted_at.is_(None),
            root.deleted_at.is_(None),
            Message.id > func.coalesce(RoomMember.last_read_message_id, 0),
            or_(RoomReadRanges.seen.is_(None), ~RoomReadRanges.seen.contains(Message.id)),
        )
    )
