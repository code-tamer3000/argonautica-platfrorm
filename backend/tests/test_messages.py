"""Тесты сообщений и тредов: плоскость, denorm reply_count, лента, доступ,
мягкое удаление, статусы прочтения и ленивое членство в каналах."""
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import SessionLocal
from app.models.media import MediaAsset
from app.models.message import Message, MessageAttachment
from app.models.room import Room, RoomMember
from app.models.sticker import Sticker, Stickerpack
from app.models.user import User
from app.services.redaction import ZOOM_LINK_PLACEHOLDER
from app.services.rooms import ensure_news_channel
from app.services.visibility import CHEAP_TARIFF_NAME

from .conftest import (
    AddMembership,
    MakeRoom,
    MakeUser,
    auth_headers,
    login,
)


async def _headers(client: AsyncClient, user: User) -> dict[str, str]:
    tokens = await login(client, user.username, "initpass123")
    return auth_headers(tokens["access_token"])


async def _send(
    client: AsyncClient, headers: dict[str, str], room_id: int, **body: object
) -> dict:
    resp = await client.post(
        f"/api/rooms/{room_id}/messages", headers=headers, json=body
    )
    assert resp.status_code == 201, resp.text
    return resp.json()


async def _create_plan(client: AsyncClient, headers: dict[str, str], name: str) -> int:
    resp = await client.post(
        "/api/admin/plans", headers=headers, json={"name": name, "price": 1000}
    )
    assert resp.status_code == 201, resp.text
    return int(resp.json()["id"])


async def _membership_count(
    session: AsyncSession, room_id: int, user_id: int
) -> int:
    return (
        await session.execute(
            select(func.count())
            .select_from(RoomMember)
            .where(RoomMember.room_id == room_id, RoomMember.user_id == user_id)
        )
    ).scalar_one()


# --- треды -----------------------------------------------------------------


async def test_thread_reply_is_flat(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    root = await _send(client, headers, room.id, content="root")
    reply = await _send(
        client, headers, room.id, content="reply", reply_to_message_id=root["id"]
    )
    assert reply["thread_root_id"] == root["id"]

    # Ответ на ОТВЕТ привязывается к КОРНЮ, а не к id ответа (плоскость).
    nested = await _send(
        client, headers, room.id, content="nested", reply_to_message_id=reply["id"]
    )
    assert nested["thread_root_id"] == root["id"]


async def test_reply_count_grows(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    root = await _send(client, headers, room.id, content="root")
    await _send(client, headers, room.id, content="r1", reply_to_message_id=root["id"])
    await _send(client, headers, room.id, content="r2", reply_to_message_id=root["id"])

    resp = await client.get(
        f"/api/rooms/{room.id}/messages/{root['id']}/thread", headers=headers
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["root"]["reply_count"] == 2
    assert body["root"]["last_reply_at"] is not None
    assert len(body["replies"]) == 2


async def test_unread_reply_count_in_feed(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    reader = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    await add_membership(room.id, reader.id, "member")
    oh = await _headers(client, owner)
    rh = await _headers(client, reader)

    root = await _send(client, oh, room.id, content="root")
    r1 = await _send(client, oh, room.id, content="r1", reply_to_message_id=root["id"])

    # reader ставит курсор прочтения на первый ответ → он не «новый».
    resp = await client.post(
        f"/api/rooms/{room.id}/read",
        headers=rh,
        json={"last_read_message_id": r1["id"]},
    )
    assert resp.status_code == 200

    # Ещё два ответа приходят после курсора reader'а — их и считаем новыми.
    await _send(client, oh, room.id, content="r2", reply_to_message_id=root["id"])
    r3 = await _send(client, oh, room.id, content="r3", reply_to_message_id=root["id"])

    feed = await client.get(f"/api/rooms/{room.id}/messages", headers=rh)
    assert feed.status_code == 200
    root_item = next(m for m in feed.json() if m["id"] == root["id"])
    assert root_item["reply_count"] == 3
    assert root_item["unread_reply_count"] == 2

    # После прочтения вплоть до последнего ответа — непрочитанных не остаётся.
    all_read = await client.post(
        f"/api/rooms/{room.id}/read",
        headers=rh,
        json={"last_read_message_id": r3["id"]},
    )
    assert all_read.status_code == 200
    feed2 = await client.get(f"/api/rooms/{room.id}/messages", headers=rh)
    root_item2 = next(m for m in feed2.json() if m["id"] == root["id"])
    assert root_item2["unread_reply_count"] == 0


# --- лента -----------------------------------------------------------------


async def test_feed_excludes_deleted_and_thread_replies(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    root1 = await _send(client, headers, room.id, content="root1")
    root2 = await _send(client, headers, room.id, content="root2")
    await _send(client, headers, room.id, content="reply", reply_to_message_id=root1["id"])

    # Удаляем root2 — он не должен попасть в ленту.
    deleted = await client.delete(
        f"/api/rooms/{room.id}/messages/{root2['id']}", headers=headers
    )
    assert deleted.status_code == 204

    resp = await client.get(f"/api/rooms/{room.id}/messages", headers=headers)
    assert resp.status_code == 200
    ids = {m["id"] for m in resp.json()}
    assert ids == {root1["id"]}  # без удалённого root2 и без тред-ответа


# --- доступ ----------------------------------------------------------------


async def test_outsider_cannot_read_private_room(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    outsider = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")

    resp = await client.get(
        f"/api/rooms/{room.id}/messages", headers=await _headers(client, outsider)
    )
    assert resp.status_code == 403

    posted = await client.post(
        f"/api/rooms/{room.id}/messages",
        headers=await _headers(client, outsider),
        json={"content": "sneaky"},
    )
    assert posted.status_code == 403


# --- прочтения -------------------------------------------------------------


async def test_read_moves_only_forward(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    reader = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    await add_membership(room.id, reader.id, "member")
    owner_headers = await _headers(client, owner)
    reader_headers = await _headers(client, reader)

    m1 = await _send(client, owner_headers, room.id, content="m1")
    m2 = await _send(client, owner_headers, room.id, content="m2")

    fwd = await client.post(
        f"/api/rooms/{room.id}/read",
        headers=reader_headers,
        json={"last_read_message_id": m2["id"]},
    )
    assert fwd.status_code == 200
    assert fwd.json()["last_read_message_id"] == m2["id"]

    # Попытка откатить назад — игнорируется, остаётся m2.
    back = await client.post(
        f"/api/rooms/{room.id}/read",
        headers=reader_headers,
        json={"last_read_message_id": m1["id"]},
    )
    assert back.status_code == 200
    assert back.json()["last_read_message_id"] == m2["id"]


async def test_channel_membership_created_lazily_on_read(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    make_room: MakeRoom,
) -> None:
    admin = await make_user(role="admin")
    reader = await make_user()
    channel = await make_room(created_by=admin.id, type="channel", name="Chan")
    posted = await _send(client, await _headers(client, admin), channel.id, content="hi")

    # До отметки прочтения строки членства в канале нет (вариант А).
    assert await _membership_count(session, channel.id, reader.id) == 0

    resp = await client.post(
        f"/api/rooms/{channel.id}/read",
        headers=await _headers(client, reader),
        json={"last_read_message_id": posted["id"]},
    )
    assert resp.status_code == 200
    assert resp.json()["last_read_message_id"] == posted["id"]
    # Появилась ровно одна строка — лениво, только ради last_read.
    assert await _membership_count(session, channel.id, reader.id) == 1


async def test_unread_count_in_room_list(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    member = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    await add_membership(room.id, member.id, "member")
    owner_headers = await _headers(client, owner)
    member_headers = await _headers(client, member)

    await _send(client, owner_headers, room.id, content="m1")
    m2 = await _send(client, owner_headers, room.id, content="m2")
    await _send(client, owner_headers, room.id, content="m3")

    async def _unread() -> int:
        resp = await client.get("/api/rooms", headers=member_headers)
        assert resp.status_code == 200
        return next(r for r in resp.json() if r["id"] == room.id)["unread_count"]

    assert await _unread() == 3  # три чужих, ни одного прочитанного

    await client.post(
        f"/api/rooms/{room.id}/read",
        headers=member_headers,
        json={"last_read_message_id": m2["id"]},
    )
    assert await _unread() == 1  # остался только m3


# --- удаление и полезная нагрузка ------------------------------------------


async def test_delete_permissions(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    member = await make_user()
    admin = await make_user(role="admin")
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    await add_membership(room.id, member.id, "member")
    await add_membership(room.id, admin.id, "member")

    msg = await _send(client, await _headers(client, owner), room.id, content="mine")

    # Посторонний участник (не автор, не admin) — 403.
    forbidden = await client.delete(
        f"/api/rooms/{room.id}/messages/{msg['id']}",
        headers=await _headers(client, member),
    )
    assert forbidden.status_code == 403

    # Автор удаляет своё — 204.
    own = await client.delete(
        f"/api/rooms/{room.id}/messages/{msg['id']}",
        headers=await _headers(client, owner),
    )
    assert own.status_code == 204

    # Admin удаляет любое.
    other = await _send(client, await _headers(client, member), room.id, content="m2")
    by_admin = await client.delete(
        f"/api/rooms/{room.id}/messages/{other['id']}",
        headers=await _headers(client, admin),
    )
    assert by_admin.status_code == 204


async def test_empty_message_rejected(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")

    resp = await client.post(
        f"/api/rooms/{room.id}/messages",
        headers=await _headers(client, owner),
        json={},
    )
    assert resp.status_code == 422  # ни текста, ни стикера, ни вложений


async def test_sticker_and_attachment_message(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    pack = Stickerpack(name="pack", created_by=owner.id)
    session.add(pack)
    await session.flush()
    sticker = Sticker(pack_id=pack.id, image_url="http://x/s.png")
    asset = MediaAsset(
        bucket="chat-media",
        storage_key="2026/06/x.png",
        kind="image",
        mime_type="image/png",
        size=10,
        created_by=owner.id,
    )
    session.add_all([sticker, asset])
    await session.commit()

    # Сообщение-стикер: content=NULL, sticker_id заполнен.
    st = await _send(client, headers, room.id, sticker_id=sticker.id)
    assert st["content"] is None
    assert st["sticker_id"] == sticker.id

    # Сообщение с вложением.
    att = await _send(client, headers, room.id, attachment_ids=[asset.id])
    assert att["attachment_ids"] == [asset.id]


# --- редактирование --------------------------------------------------------


async def test_author_edits_own_text(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    msg = await _send(client, headers, room.id, content="typo")
    assert msg["edited_at"] is None

    resp = await client.patch(
        f"/api/rooms/{room.id}/messages/{msg['id']}",
        headers=headers,
        json={"content": "fixed"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["content"] == "fixed"
    assert body["edited_at"] is not None


async def test_non_author_cannot_edit(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    admin = await make_user(role="admin")
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    await add_membership(room.id, admin.id, "member")

    msg = await _send(client, await _headers(client, owner), room.id, content="mine")

    # Даже admin не переписывает чужой текст (в отличие от удаления).
    resp = await client.patch(
        f"/api/rooms/{room.id}/messages/{msg['id']}",
        headers=await _headers(client, admin),
        json={"content": "hijack"},
    )
    assert resp.status_code == 403


async def test_edit_sticker_only_message_rejected(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    pack = Stickerpack(name="pack", created_by=owner.id)
    session.add(pack)
    await session.flush()
    sticker = Sticker(pack_id=pack.id, image_url="http://x/s.png")
    session.add(sticker)
    await session.commit()

    msg = await _send(client, headers, room.id, sticker_id=sticker.id)
    resp = await client.patch(
        f"/api/rooms/{room.id}/messages/{msg['id']}",
        headers=headers,
        json={"content": "now text"},
    )
    assert resp.status_code == 400  # стикер-сообщение не редактируется целиком


async def test_edit_deleted_message_404(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    msg = await _send(client, headers, room.id, content="bye")
    await client.delete(f"/api/rooms/{room.id}/messages/{msg['id']}", headers=headers)
    resp = await client.patch(
        f"/api/rooms/{room.id}/messages/{msg['id']}",
        headers=headers,
        json={"content": "back"},
    )
    assert resp.status_code == 404


async def test_edit_blank_content_rejected(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    # Пустой текст сам по себе допустим (можно стереть текст, оставив вложения) —
    # но здесь у сообщения кроме текста ничего нет, и его стирание оставило бы
    # сообщение вовсе без контента: 400 с бизнес-уровня, а не 422 от pydantic
    # (в отличие от send, edit не может провалидировать это на схеме — решение
    # зависит от текущего состояния сообщения в БД).
    msg = await _send(client, headers, room.id, content="keep")
    resp = await client.patch(
        f"/api/rooms/{room.id}/messages/{msg['id']}",
        headers=headers,
        json={"content": "   "},
    )
    assert resp.status_code == 400


async def test_edit_nothing_rejected(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    msg = await _send(client, headers, room.id, content="keep")
    resp = await client.patch(
        f"/api/rooms/{room.id}/messages/{msg['id']}", headers=headers, json={}
    )
    assert resp.status_code == 400  # ни content, ни attachment_ids не переданы


async def test_edit_attachments_add_and_remove(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    def make_asset(key: str) -> MediaAsset:
        return MediaAsset(
            bucket="chat-media",
            storage_key=key,
            kind="image",
            mime_type="image/png",
            size=10,
            created_by=owner.id,
        )

    a1, a2, a3 = make_asset("1.png"), make_asset("2.png"), make_asset("3.png")
    session.add_all([a1, a2, a3])
    await session.commit()

    msg = await _send(client, headers, room.id, content="pic", attachment_ids=[a1.id, a2.id])
    assert set(msg["attachment_ids"]) == {a1.id, a2.id}

    # Убрать одно, добавить другое — не трогая text.
    resp = await client.patch(
        f"/api/rooms/{room.id}/messages/{msg['id']}",
        headers=headers,
        json={"attachment_ids": [a2.id, a3.id]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert set(body["attachment_ids"]) == {a2.id, a3.id}
    assert body["content"] == "pic"  # content не передан — не тронут

    remaining = (
        await session.execute(
            select(MessageAttachment.media_asset_id).where(
                MessageAttachment.message_id == msg["id"]
            )
        )
    ).scalars().all()
    assert set(remaining) == {a2.id, a3.id}


async def test_edit_attachment_only_message_now_allowed(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    asset = MediaAsset(
        bucket="chat-media",
        storage_key="only.png",
        kind="image",
        mime_type="image/png",
        size=10,
        created_by=owner.id,
    )
    session.add(asset)
    await session.commit()

    msg = await _send(client, headers, room.id, attachment_ids=[asset.id])
    assert msg["content"] is None

    resp = await client.patch(
        f"/api/rooms/{room.id}/messages/{msg['id']}",
        headers=headers,
        json={"content": "now has text"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["content"] == "now has text"
    assert resp.json()["attachment_ids"] == [asset.id]  # вложение не тронуто


async def test_edit_attachment_foreign_asset_rejected(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    other = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    foreign_asset = MediaAsset(
        bucket="chat-media",
        storage_key="foreign.png",
        kind="image",
        mime_type="image/png",
        size=10,
        created_by=other.id,
    )
    session.add(foreign_asset)
    await session.commit()

    msg = await _send(client, headers, room.id, content="mine")
    resp = await client.patch(
        f"/api/rooms/{room.id}/messages/{msg['id']}",
        headers=headers,
        json={"attachment_ids": [foreign_asset.id]},
    )
    assert resp.status_code == 404  # анти-IDOR — чужой asset нельзя подставить


async def test_edit_removing_only_attachment_without_text_rejected(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    asset = MediaAsset(
        bucket="chat-media",
        storage_key="alone.png",
        kind="image",
        mime_type="image/png",
        size=10,
        created_by=owner.id,
    )
    session.add(asset)
    await session.commit()

    msg = await _send(client, headers, room.id, attachment_ids=[asset.id])
    resp = await client.patch(
        f"/api/rooms/{room.id}/messages/{msg['id']}",
        headers=headers,
        json={"attachment_ids": []},
    )
    assert resp.status_code == 400  # сообщение осталось бы вовсе без контента


async def test_edit_too_many_attachments_rejected(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    msg = await _send(client, headers, room.id, content="pic")
    resp = await client.patch(
        f"/api/rooms/{room.id}/messages/{msg['id']}",
        headers=headers,
        json={"attachment_ids": list(range(1, 8))},
    )
    assert resp.status_code == 422  # > MAX_ATTACHMENTS, та же схемная валидация, что у send


# --- репост в новостной канал ----------------------------------------------


async def test_admin_reposts_to_news(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Админ репостит чужое сообщение (с вложением) в новостной канал: пост в news,
    автор = админ, исходный автор сохранён в forwarded_from_sender_id, вложение
    продублировано (та же media_asset_id)."""
    admin = await make_user(role="admin")
    author = await make_user()
    room = await make_room(created_by=author.id)
    await add_membership(room.id, author.id, "owner")
    await add_membership(room.id, admin.id, "member")

    asset = MediaAsset(
        bucket="chat-media",
        storage_key="2026/07/r.png",
        kind="image",
        mime_type="image/png",
        size=10,
        created_by=author.id,
    )
    session.add(asset)
    await session.commit()

    author_headers = await _headers(client, author)
    src = await _send(
        client, author_headers, room.id, content="original", attachment_ids=[asset.id]
    )

    admin_headers = await _headers(client, admin)
    # room — group (make_room), кросс-поточная (intake_id=NULL): целевой поток
    # новостей задаём явно (ARG-104).
    resp = await client.post(
        f"/api/rooms/{room.id}/messages/{src['id']}/repost",
        headers=admin_headers,
        params={"target_intake_id": admin.intake_id},
    )
    assert resp.status_code == 201, resp.text
    out = resp.json()

    news = (
        await session.execute(
            select(Room).where(Room.is_news.is_(True), Room.intake_id == admin.intake_id)
        )
    ).scalar_one()
    assert out["room_id"] == news.id
    assert out["sender_id"] == admin.id
    assert out["forwarded_from_sender_id"] == author.id
    assert out["content"] == "original"
    assert out["attachment_ids"] == [asset.id]

    # Вложение действительно продублировано как отдельная строка связи на новом посте.
    dup = (
        await session.execute(
            select(func.count())
            .select_from(MessageAttachment)
            .where(MessageAttachment.message_id == out["id"])
        )
    ).scalar_one()
    assert dup == 1


async def test_non_admin_cannot_repost(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    msg = await _send(client, headers, room.id, content="hi")
    resp = await client.post(
        f"/api/rooms/{room.id}/messages/{msg['id']}/repost", headers=headers
    )
    assert resp.status_code == 403


async def test_participant_forwards_to_own_dm(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Обычный участник пересылает сообщение в свой dm через target_room_id — не
    только admin, и не только в новости (общий случай пересылки)."""
    sender = await make_user()
    peer = await make_user()
    source_room = await make_room(created_by=sender.id)
    await add_membership(source_room.id, sender.id, "owner")

    dm = await make_room(created_by=sender.id, type="dm")
    await add_membership(dm.id, sender.id, "member")
    await add_membership(dm.id, peer.id, "member")

    headers = await _headers(client, sender)
    src = await _send(client, headers, source_room.id, content="original")

    resp = await client.post(
        f"/api/rooms/{source_room.id}/messages/{src['id']}/repost",
        headers=headers,
        params={"target_room_id": dm.id},
    )
    assert resp.status_code == 201, resp.text
    out = resp.json()
    assert out["room_id"] == dm.id
    assert out["sender_id"] == sender.id
    assert out["forwarded_from_sender_id"] == sender.id
    assert out["content"] == "original"


async def test_forward_chain_keeps_first_author(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Пересылка пересылки сохраняет ПЕРВОГО автора, а не промежуточного пересыльщика."""
    author = await make_user()
    forwarder = await make_user()
    room = await make_room(created_by=author.id)
    await add_membership(room.id, author.id, "owner")
    await add_membership(room.id, forwarder.id, "member")

    dm1 = await make_room(created_by=forwarder.id, type="dm")
    await add_membership(dm1.id, forwarder.id, "member")
    dm2 = await make_room(created_by=forwarder.id, type="dm")
    await add_membership(dm2.id, forwarder.id, "member")

    author_headers = await _headers(client, author)
    src = await _send(client, author_headers, room.id, content="original")

    forwarder_headers = await _headers(client, forwarder)
    first = await client.post(
        f"/api/rooms/{room.id}/messages/{src['id']}/repost",
        headers=forwarder_headers,
        params={"target_room_id": dm1.id},
    )
    assert first.status_code == 201, first.text
    first_out = first.json()
    assert first_out["forwarded_from_sender_id"] == author.id

    second = await client.post(
        f"/api/rooms/{dm1.id}/messages/{first_out['id']}/repost",
        headers=forwarder_headers,
        params={"target_room_id": dm2.id},
    )
    assert second.status_code == 201, second.text
    assert second.json()["forwarded_from_sender_id"] == author.id


async def test_cannot_forward_to_inaccessible_room(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    sender = await make_user()
    room = await make_room(created_by=sender.id)
    await add_membership(room.id, sender.id, "owner")
    headers = await _headers(client, sender)
    src = await _send(client, headers, room.id, content="hi")

    stranger = await make_user()
    other_dm = await make_room(created_by=stranger.id, type="dm")
    await add_membership(other_dm.id, stranger.id, "member")

    resp = await client.post(
        f"/api/rooms/{room.id}/messages/{src['id']}/repost",
        headers=headers,
        params={"target_room_id": other_dm.id},
    )
    assert resp.status_code == 403


async def test_cannot_forward_to_news_without_admin(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    sender = await make_user()
    room = await make_room(created_by=sender.id)
    await add_membership(room.id, sender.id, "owner")
    headers = await _headers(client, sender)
    src = await _send(client, headers, room.id, content="hi")

    news = await ensure_news_channel(session, sender.intake_id)
    await session.commit()
    assert news is not None

    resp = await client.post(
        f"/api/rooms/{room.id}/messages/{src['id']}/repost",
        headers=headers,
        params={"target_room_id": news.id},
    )
    assert resp.status_code == 403


async def test_observer_cannot_forward(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    author = await make_user()
    room = await make_room(created_by=author.id)
    await add_membership(room.id, author.id, "owner")
    author_headers = await _headers(client, author)
    src = await _send(client, author_headers, room.id, content="hi")

    observer = await make_user(is_observer=True)
    observer_headers = await _headers(client, observer)
    resp = await client.post(
        f"/api/rooms/{room.id}/messages/{src['id']}/repost",
        headers=observer_headers,
        params={"target_room_id": room.id},
    )
    assert resp.status_code == 403


# --- Регресс: publish-before-commit («отправлено, но потерялось») ------------
# Раньше WS-событие message_new публиковалось ДО commit транзакции. Если commit
# падал (blue-green, обрыв Postgres), подписчики уже видели сообщение, а в БД
# его не было. Теперь публикация отложена на after-commit: при откате её быть
# не должно.


async def test_failed_commit_does_not_publish_message(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    published: list[tuple[int, dict[str, object]]] = []

    async def _spy(room_id: int, event: dict[str, object]) -> None:
        published.append((room_id, event))

    # Считаем, сколько сообщений в комнате ДО попытки (для проверки отсутствия строки).
    before = (
        await session.execute(
            select(func.count()).select_from(Message).where(Message.room_id == room.id)
        )
    ).scalar_one()

    # Ломаем commit — как отказ Postgres на финальной фиксации запроса.
    from sqlalchemy.ext.asyncio import AsyncSession as _AS

    async def _boom(self: _AS) -> None:
        raise RuntimeError("commit failed (simulated)")

    monkeypatch.setattr("app.services.messages.publish_room_event", _spy)
    monkeypatch.setattr(_AS, "commit", _boom)

    # commit падает → запрос не завершается успехом. ASGITransport пробрасывает
    # серверное исключение в тест — это и есть «запрос упал на фиксации».
    with pytest.raises(RuntimeError, match="commit failed"):
        await client.post(
            f"/api/rooms/{room.id}/messages",
            headers=headers,
            json={"content": "lost?"},
        )

    # Ключевое: раз транзакция не закоммитилась — НИКТО не должен был получить событие.
    assert published == [], "message_new опубликован несмотря на откат транзакции"

    # И строки в БД тоже нет (новая чистая сессия — прежняя откачена).
    async with SessionLocal() as fresh:
        after = (
            await fresh.execute(
                select(func.count())
                .select_from(Message)
                .where(Message.room_id == room.id)
            )
        ).scalar_one()
    assert after == before


async def test_successful_send_publishes_after_commit(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    published: list[tuple[int, dict[str, object]]] = []

    async def _spy(room_id: int, event: dict[str, object]) -> None:
        published.append((room_id, event))

    monkeypatch.setattr("app.services.messages.publish_room_event", _spy)

    resp = await client.post(
        f"/api/rooms/{room.id}/messages", headers=headers, json={"content": "hi"}
    )
    assert resp.status_code == 201, resp.text
    # Успешный путь: событие ушло ровно один раз, в нужную комнату.
    assert len(published) == 1
    assert published[0][0] == room.id


# --- ARG-115: Zoom-ссылки в новостях скрыты для дешёвого тарифа --------------

_ZOOM_TEXT = "Эфир в 20:00\nhttps://us06web.zoom.us/j/86812929090?pwd=Zy533wnP"


async def test_news_feed_redacts_zoom_link_for_cheap_tariff(
    client: AsyncClient, session: AsyncSession, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    admin_h = await _headers(client, admin)
    news = await ensure_news_channel(session, admin.intake_id)
    await session.commit()
    await _send(client, admin_h, news.id, content=_ZOOM_TEXT)

    cheap_plan = await _create_plan(client, admin_h, CHEAP_TARIFF_NAME)
    viewer = await make_user(intake_id=admin.intake_id, plan_id=cheap_plan)
    viewer_h = await _headers(client, viewer)

    resp = await client.get(f"/api/rooms/{news.id}/messages", headers=viewer_h)
    assert resp.status_code == 200
    post = resp.json()[0]
    assert ZOOM_LINK_PLACEHOLDER in post["content"]
    assert "zoom.us" not in post["content"]
    assert "Эфир в 20:00" in post["content"]


async def test_news_feed_keeps_zoom_link_for_regular_participant_and_admin(
    client: AsyncClient, session: AsyncSession, make_user: MakeUser
) -> None:
    admin = await make_user(role="admin")
    admin_h = await _headers(client, admin)
    news = await ensure_news_channel(session, admin.intake_id)
    await session.commit()
    await _send(client, admin_h, news.id, content=_ZOOM_TEXT)

    regular = await make_user(intake_id=admin.intake_id)
    regular_h = await _headers(client, regular)

    for headers in (regular_h, admin_h):
        resp = await client.get(f"/api/rooms/{news.id}/messages", headers=headers)
        assert resp.status_code == 200
        assert resp.json()[0]["content"] == _ZOOM_TEXT


async def test_zoom_link_kept_outside_news_channel_for_cheap_tariff(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Ограничение специфично новостному каналу — в обычной комнате не действует."""
    admin = await make_user(role="admin")
    admin_h = await _headers(client, admin)
    cheap_plan = await _create_plan(client, admin_h, CHEAP_TARIFF_NAME)
    viewer = await make_user(plan_id=cheap_plan)
    room = await make_room(created_by=viewer.id)
    await add_membership(room.id, viewer.id, "owner")
    viewer_h = await _headers(client, viewer)
    await _send(client, viewer_h, room.id, content=_ZOOM_TEXT)

    resp = await client.get(f"/api/rooms/{room.id}/messages", headers=viewer_h)
    assert resp.status_code == 200
    assert resp.json()[0]["content"] == _ZOOM_TEXT


async def test_message_new_ws_event_carries_redacted_variant_for_news_zoom_link(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Живая доставка (message.new) несёт оба варианта текста в payload'е — раздача
    по получателю разбирается в pubsub-слушателе, см. отдельный сквозной тест
    test_ws.py::test_news_message_new_hides_zoom_link_only_for_cheap_tariff."""
    admin = await make_user(role="admin")
    admin_h = await _headers(client, admin)
    news = await ensure_news_channel(session, admin.intake_id)
    await session.commit()

    published: list[tuple[int, dict[str, object]]] = []

    async def _spy(room_id: int, event: dict[str, object]) -> None:
        published.append((room_id, event))

    monkeypatch.setattr("app.services.messages.publish_room_event", _spy)

    resp = await client.post(
        f"/api/rooms/{news.id}/messages", headers=admin_h, json={"content": _ZOOM_TEXT}
    )
    assert resp.status_code == 201, resp.text

    assert len(published) == 1
    event = published[0][1]
    assert event["message"]["content"] == _ZOOM_TEXT  # обычный вариант не тронут
    assert ZOOM_LINK_PLACEHOLDER in event["content_for_cheap_tariff"]
    assert "zoom.us" not in event["content_for_cheap_tariff"]


async def test_message_new_ws_event_has_no_redacted_variant_without_zoom_link(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await make_user(role="admin")
    admin_h = await _headers(client, admin)
    news = await ensure_news_channel(session, admin.intake_id)
    await session.commit()

    published: list[tuple[int, dict[str, object]]] = []

    async def _spy(room_id: int, event: dict[str, object]) -> None:
        published.append((room_id, event))

    monkeypatch.setattr("app.services.messages.publish_room_event", _spy)

    resp = await client.post(
        f"/api/rooms/{news.id}/messages",
        headers=admin_h,
        json={"content": "Обычная новость без ссылок"},
    )
    assert resp.status_code == 201, resp.text
    assert "content_for_cheap_tariff" not in published[0][1]


# --- цитаты (Telegram-style «ответить», ортогональны треду) -----------------


async def test_send_with_quote_returns_preview(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    a = await make_user()
    b = await make_user()
    room = await make_room(created_by=a.id)
    await add_membership(room.id, a.id, "owner")
    await add_membership(room.id, b.id, "member")
    a_headers = await _headers(client, a)
    b_headers = await _headers(client, b)

    original = await _send(client, a_headers, room.id, content="исходный текст")
    quoting = await _send(
        client, b_headers, room.id, content="ответ", quoted_message_id=original["id"]
    )

    assert quoting["quote"]["id"] == original["id"]
    assert quoting["quote"]["sender_id"] == a.id
    assert quoting["quote"]["preview"] == "исходный текст"
    assert quoting["quote"]["kind"] == "text"
    assert quoting["quote"]["deleted"] is False


async def test_quote_does_not_create_thread(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Прямая защита ADR-002/ADR-010: цитата — презентация, не структура треда."""
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    original = await _send(client, headers, room.id, content="root")
    quoting = await _send(
        client, headers, room.id, content="quote reply", quoted_message_id=original["id"]
    )
    assert quoting["thread_root_id"] is None

    resp = await client.get(f"/api/rooms/{room.id}/messages", headers=headers)
    assert resp.status_code == 200
    ids = {m["id"] for m in resp.json()}
    assert ids == {original["id"], quoting["id"]}  # обе записи в ленте верхнего уровня

    row = (
        await session.execute(select(Message).where(Message.id == original["id"]))
    ).scalar_one()
    assert row.reply_count == 0
    assert row.last_reply_at is None


async def test_quote_foreign_room_404(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    room_a = await make_room(created_by=owner.id)
    room_b = await make_room(created_by=owner.id)
    await add_membership(room_a.id, owner.id, "owner")
    await add_membership(room_b.id, owner.id, "owner")
    headers = await _headers(client, owner)

    foreign = await _send(client, headers, room_b.id, content="из другой комнаты")
    resp = await client.post(
        f"/api/rooms/{room_a.id}/messages",
        headers=headers,
        json={"content": "цитирую чужое", "quoted_message_id": foreign["id"]},
    )
    assert resp.status_code == 404


async def test_quote_unknown_id_404(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    resp = await client.post(
        f"/api/rooms/{room.id}/messages",
        headers=headers,
        json={"content": "цитирую несуществующее", "quoted_message_id": 9_999_999},
    )
    assert resp.status_code == 404


async def test_quote_deleted_target_404(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    victim = await _send(client, headers, room.id, content="скоро удалю")
    deleted = await client.delete(
        f"/api/rooms/{room.id}/messages/{victim['id']}", headers=headers
    )
    assert deleted.status_code == 204

    resp = await client.post(
        f"/api/rooms/{room.id}/messages",
        headers=headers,
        json={"content": "цитирую удалённое", "quoted_message_id": victim["id"]},
    )
    assert resp.status_code == 404


async def test_quote_of_message_deleted_later(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Оригинал удалили ПОСЛЕ того, как его процитировали — текст/автор не текут."""
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    original = await _send(client, headers, room.id, content="исчезнет")
    quoting = await _send(
        client, headers, room.id, content="ответ", quoted_message_id=original["id"]
    )
    deleted = await client.delete(
        f"/api/rooms/{room.id}/messages/{original['id']}", headers=headers
    )
    assert deleted.status_code == 204

    resp = await client.get(f"/api/rooms/{room.id}/messages", headers=headers)
    assert resp.status_code == 200
    item = next(m for m in resp.json() if m["id"] == quoting["id"])
    assert item["quote"]["kind"] == "deleted"
    assert item["quote"]["deleted"] is True
    assert item["quote"]["preview"] is None
    assert item["quote"]["sender_id"] is None


async def test_quote_inside_thread(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """reply_to_message_id и quoted_message_id вместе: ветка остаётся плоской,
    цитата дополнительно резолвится в ThreadOut."""
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    root = await _send(client, headers, room.id, content="root")
    aside = await _send(client, headers, room.id, content="в сторону")
    reply = await _send(
        client,
        headers,
        room.id,
        content="ответ в треде с цитатой",
        reply_to_message_id=root["id"],
        quoted_message_id=aside["id"],
    )
    assert reply["thread_root_id"] == root["id"]
    assert reply["quote"]["id"] == aside["id"]

    thread = await client.get(
        f"/api/rooms/{room.id}/messages/{root['id']}/thread", headers=headers
    )
    assert thread.status_code == 200
    body = thread.json()
    assert body["root"]["reply_count"] == 1
    reply_in_thread = next(r for r in body["replies"] if r["id"] == reply["id"])
    assert reply_in_thread["quote"]["id"] == aside["id"]


async def test_quote_preview_keeps_marks_strips_journal_marker(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Превью цитаты рендерится клиентом теми же путями, что и полный текст
    (renderMessageText/renderMarkdown) — в отличие от превью уведомлений,
    inline-маркеры (**/*/ ++) СОХРАНЯЮТСЯ. Снимается только технический
    journal-маркер (HTML-комментарий, никогда не должен быть виден как есть)."""
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    marked = await _send(
        client, headers, room.id, content="<!--journal:mood-->**жирно**"
    )
    quoting = await _send(
        client, headers, room.id, content="ответ", quoted_message_id=marked["id"]
    )
    assert quoting["quote"]["preview"] == "**жирно**"

    long_text = "x" * 500
    long_original = await _send(client, headers, room.id, content=long_text)
    quoting_long = await _send(
        client,
        headers,
        room.id,
        content="ответ 2",
        quoted_message_id=long_original["id"],
    )
    assert len(quoting_long["quote"]["preview"]) == 140


async def test_quote_in_ws_payload(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    published: list[tuple[int, dict[str, object]]] = []

    async def _spy(room_id: int, event: dict[str, object]) -> None:
        published.append((room_id, event))

    monkeypatch.setattr("app.services.messages.publish_room_event", _spy)

    original = await _send(client, headers, room.id, content="исходный")
    await client.post(
        f"/api/rooms/{room.id}/messages",
        headers=headers,
        json={"content": "цитата в эфир", "quoted_message_id": original["id"]},
    )
    assert len(published) == 2  # исходное + цитирующее
    quote_event = published[-1][1]
    assert quote_event["message"]["quote"]["id"] == original["id"]
    assert quote_event["message"]["quote"]["preview"] == "исходный"


async def test_forward_drops_quote(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    sender = await make_user()
    peer = await make_user()
    room = await make_room(created_by=sender.id)
    await add_membership(room.id, sender.id, "owner")

    dm = await make_room(created_by=sender.id, type="dm")
    await add_membership(dm.id, sender.id, "member")
    await add_membership(dm.id, peer.id, "member")

    headers = await _headers(client, sender)
    original = await _send(client, headers, room.id, content="исходный")
    quoting = await _send(
        client, headers, room.id, content="цитата", quoted_message_id=original["id"]
    )

    resp = await client.post(
        f"/api/rooms/{room.id}/messages/{quoting['id']}/repost",
        headers=headers,
        params={"target_room_id": dm.id},
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["quote"] is None


async def test_feed_resolves_many_quotes(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Несколько разных цитат на одной странице резолвятся батчем без промахов."""
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    m1 = await _send(client, headers, room.id, content="первое")
    m2 = await _send(client, headers, room.id, content="второе")
    m3 = await _send(client, headers, room.id, content="третье")
    q1 = await _send(client, headers, room.id, content="q1", quoted_message_id=m1["id"])
    q2 = await _send(client, headers, room.id, content="q2", quoted_message_id=m2["id"])
    q3 = await _send(client, headers, room.id, content="q3", quoted_message_id=m3["id"])

    resp = await client.get(f"/api/rooms/{room.id}/messages", headers=headers)
    assert resp.status_code == 200
    by_id = {m["id"]: m for m in resp.json()}
    assert by_id[q1["id"]]["quote"]["preview"] == "первое"
    assert by_id[q2["id"]]["quote"]["preview"] == "второе"
    assert by_id[q3["id"]]["quote"]["preview"] == "третье"


async def test_news_quote_redaction_does_not_change_send_or_edit_response(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    admin = await make_user(role="admin")
    headers = await _headers(client, admin)
    news = await ensure_news_channel(session, admin.intake_id)
    await session.commit()
    announcement = await _send(client, headers, news.id, content=_ZOOM_TEXT)

    published: list[dict] = []

    async def _spy(room_id: int, event: dict) -> None:
        assert room_id == news.id
        published.append(event)

    monkeypatch.setattr("app.services.messages.publish_room_event", _spy)
    quoting = await _send(
        client, headers, news.id, content="см. выше", quoted_message_id=announcement["id"]
    )
    edited = await client.patch(
        f"/api/rooms/{news.id}/messages/{quoting['id']}",
        headers=headers,
        json={"content": "см. анонс"},
    )
    assert edited.status_code == 200, edited.text
    assert quoting["quote"]["preview"] == _ZOOM_TEXT
    assert edited.json()["quote"]["preview"] == _ZOOM_TEXT

    assert [event["type"] for event in published] == ["message.new", "message.edited"]
    for event in published:
        quote = event["message"]["quote"]
        assert quote["id"] == announcement["id"]
        assert ZOOM_LINK_PLACEHOLDER in quote["preview"]
        assert "zoom.us" not in quote["preview"]


async def test_news_quote_preview_redacts_zoom_link_for_cheap_tariff(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
) -> None:
    """ARG-115: цитата поста-анонса не должна обходить маскировку Zoom-ссылок."""
    admin = await make_user(role="admin")
    admin_h = await _headers(client, admin)
    news = await ensure_news_channel(session, admin.intake_id)
    await session.commit()

    announcement = await _send(client, admin_h, news.id, content=_ZOOM_TEXT)
    await _send(
        client,
        admin_h,
        news.id,
        content="см. выше",
        quoted_message_id=announcement["id"],
    )

    cheap_plan = await _create_plan(client, admin_h, CHEAP_TARIFF_NAME)
    viewer = await make_user(intake_id=admin.intake_id, plan_id=cheap_plan)
    viewer_h = await _headers(client, viewer)

    resp = await client.get(f"/api/rooms/{news.id}/messages", headers=viewer_h)
    assert resp.status_code == 200
    quoting_item = next(m for m in resp.json() if m.get("quote") is not None)
    assert ZOOM_LINK_PLACEHOLDER in quoting_item["quote"]["preview"]
    assert "zoom.us" not in quoting_item["quote"]["preview"]


# --- идемпотентность отправки (ARG-148) -------------------------------------


async def test_retry_with_same_client_id_does_not_duplicate(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Повтор outbox после потерянного ответа (тот же client_id) не должен
    создавать вторую строку в messages — регрессия на баг из прода: плохая
    связь → «Не отправлено» → «Повторить» → дубль сообщения в переписке."""
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    first = await _send(
        client, headers, room.id, content="привет", client_id="retry-1"
    )
    # Ретрай: то же тело, тот же client_id — сервер уже закоммитил первую попытку,
    # второй POST должен вернуть СУЩЕСТВУЮЩЕЕ сообщение, а не вставить новое.
    resp = await client.post(
        f"/api/rooms/{room.id}/messages",
        headers=headers,
        json={"content": "привет", "client_id": "retry-1"},
    )
    assert resp.status_code == 200, resp.text
    second = resp.json()
    assert second["id"] == first["id"]

    count = (
        await session.execute(
            select(func.count())
            .select_from(Message)
            .where(Message.room_id == room.id, Message.client_id == "retry-1")
        )
    ).scalar_one()
    assert count == 1


async def test_different_client_id_sends_separate_messages(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Два разных сообщения (разные client_id) от одного юзера в одной комнате —
    обычная вставка без коллизий."""
    owner = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    headers = await _headers(client, owner)

    first = await _send(client, headers, room.id, content="one", client_id="a")
    second = await _send(client, headers, room.id, content="two", client_id="b")
    assert first["id"] != second["id"]


async def test_viewport_reads_preserve_gaps_and_other_threads(
    client: AsyncClient, make_user: MakeUser, make_room: MakeRoom, add_membership: AddMembership,
) -> None:
    owner = await make_user()
    reader = await make_user()
    room = await make_room(created_by=owner.id)
    await add_membership(room.id, owner.id, "owner")
    await add_membership(room.id, reader.id)
    oh, rh = await _headers(client, owner), await _headers(client, reader)
    base = f"/api/rooms/{room.id}"
    root = await _send(client, oh, room.id, content="old thread")
    other = await _send(client, oh, room.id, content="another thread")
    first = await _send(client, oh, room.id, content="first", reply_to_message_id=root["id"])
    second = await _send(client, oh, room.id, content="second", reply_to_message_id=other["id"])
    tail = await _send(client, oh, room.id, content="bottom")
    await _send(client, rh, room.id, content="own", reply_to_message_id=root["id"])

    seen = {"ids": [tail["id"], first["id"]]}
    assert (await client.post(f"{base}/read-visible", headers=rh, json=seen)).status_code == 204
    fresh = await _send(client, oh, room.id, content="fresh", reply_to_message_id=root["id"])
    assert (await client.post(f"{base}/read-visible", headers=rh, json=seen)).status_code == 204
    unread = (await client.get(f"{base}/unread", headers=rh)).json()
    assert [m["id"] for m in unread] == [root["id"], fresh["id"], other["id"], second["id"]]
    feed = (await client.get(f"{base}/messages", headers=rh)).json()
    badges = {m["id"]: m["unread_reply_count"] for m in feed}
    assert badges[root["id"]] == badges[other["id"]] == 1
    assert (await client.get(base, headers=rh)).json()["unread_count"] == len(unread)
