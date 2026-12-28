"""Уведомления: личка → пиру, ответ в тред → автору корня, пост в новостях → участникам потока;
себе не шлём; отметка прочитанными гасит счётчик."""
from datetime import UTC, date, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.notification import Notification
from app.models.user import User
from app.services.rooms import ensure_news_channel
from app.services.visibility import CHEAP_TARIFF_NAME

from .conftest import AddMembership, MakeRoom, MakeUser, auth_headers, login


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


async def _notifications(client: AsyncClient, headers: dict[str, str]) -> dict:
    resp = await client.get("/api/notifications", headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()


async def _read_message(
    client: AsyncClient, headers: dict[str, str], room_id: int, message_id: int
) -> None:
    resp = await client.post(
        f"/api/rooms/{room_id}/read", headers=headers, json={"last_read_message_id": message_id}
    )
    assert resp.status_code == 200, resp.text


async def _create_plan(client: AsyncClient, headers: dict[str, str], name: str) -> int:
    resp = await client.post(
        "/api/admin/plans", headers=headers, json={"name": name, "price": 1000}
    )
    assert resp.status_code == 201, resp.text
    return int(resp.json()["id"])


async def _db_count(session: AsyncSession, user_id: int) -> int:
    return (
        await session.execute(
            select(func.count())
            .select_from(Notification)
            .where(Notification.user_id == user_id)
        )
    ).scalar_one()


async def test_dm_message_notifies_peer(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    a = await make_user()
    b = await make_user()
    room = await make_room(created_by=a.id, type="dm", name=None)
    await add_membership(room.id, a.id)
    await add_membership(room.id, b.id)

    await _send(client, await _headers(client, a), room.id, content="привет")

    data = await _notifications(client, await _headers(client, b))
    assert data["unread_count"] == 1
    assert len(data["items"]) == 1
    item = data["items"][0]
    assert item["kind"] == "dm"
    assert item["actor_id"] == a.id
    assert item["preview"] == "привет"

    # Автор себе уведомление не создаёт.
    a_data = await _notifications(client, await _headers(client, a))
    assert a_data["unread_count"] == 0


async def test_dm_burst_collapses_into_one_notification(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
    session: AsyncSession,
) -> None:
    """Несколько сообщений подряд от одного собеседника в личку — одна строка в
    колокольчике с растущим group_count, а не по уведомлению на сообщение."""
    a = await make_user()
    b = await make_user()
    room = await make_room(created_by=a.id, type="dm", name=None)
    await add_membership(room.id, a.id)
    await add_membership(room.id, b.id)
    ha = await _headers(client, a)
    hb = await _headers(client, b)

    first = await _send(client, ha, room.id, content="привет")
    [first_notice] = (await _notifications(client, hb))["items"]
    await _send(client, ha, room.id, content="как дела?")
    last = await _send(client, ha, room.id, content="ты тут?")

    data = await _notifications(client, hb)
    assert data["unread_count"] == 1
    assert len(data["items"]) == 1
    item = data["items"][0]
    assert item["kind"] == "dm"
    assert item["group_count"] == 3
    assert item["message_id"] == last["id"]
    assert item["preview"] == "ты тут?"

    # Единственная строка в БД для этого получателя, не три.
    assert await _db_count(session, b.id) == 1

    # Старый курсор и клик по устаревшей версии строки не гасят более новое сообщение.
    await _read_message(client, hb, room.id, first["id"])
    resp = await client.post(
        "/api/notifications/read", headers=hb,
        json={"notification_id": first_notice["id"], "message_id": first["id"]},
    )
    assert resp.status_code == 200, resp.text
    assert (await _notifications(client, hb))["unread_count"] == 1

    await _read_message(client, hb, room.id, last["id"])
    assert (await _notifications(client, hb))["unread_count"] == 0
    # Следующее сообщение уже создаёт новую строку.
    await _send(client, ha, room.id, content="ещё одно")
    data2 = await _notifications(client, hb)
    unread = [n for n in data2["items"] if n["read_at"] is None]
    assert len(unread) == 1
    assert unread[0]["group_count"] == 1


async def test_thread_reply_notifies_root_author(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    a = await make_user()
    b = await make_user()
    room = await make_room(created_by=a.id)
    await add_membership(room.id, a.id, "owner")
    await add_membership(room.id, b.id)

    ha = await _headers(client, a)
    hb = await _headers(client, b)

    root = await _send(client, ha, room.id, content="root")
    # A отвечает на свой же корень — уведомления быть не должно.
    await _send(client, ha, room.id, content="self reply", reply_to_message_id=root["id"])
    # B отвечает на корень A — A получает 'reply'.
    await _send(client, hb, room.id, content="ответ", reply_to_message_id=root["id"])

    data = await _notifications(client, ha)
    assert data["unread_count"] == 1
    item = data["items"][0]
    assert item["kind"] == "reply"
    assert item["actor_id"] == b.id

    # Ответивший (B) себе уведомление не создаёт.
    b_data = await _notifications(client, hb)
    assert b_data["unread_count"] == 0


async def test_reading_thread_only_clears_notifications_from_that_thread(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
    session: AsyncSession,
) -> None:
    reader = await make_user()
    sender = await make_user()
    room = await make_room(created_by=reader.id)
    await add_membership(room.id, reader.id, "owner")
    await add_membership(room.id, sender.id)
    hr = await _headers(client, reader)
    hs = await _headers(client, sender)
    session.add(Notification(user_id=reader.id, kind="admin", title="Системное"))
    await session.commit()

    root_one = await _send(client, hr, room.id, content="Первая ветка")
    root_two = await _send(client, hr, room.id, content="Вторая ветка")
    other_reply = await _send(
        client, hs, room.id, content="Другая ветка", reply_to_message_id=root_two["id"]
    )
    mention = await _send(client, hs, room.id, content=f"@{reader.username} в общей ленте")
    reply = await _send(
        client, hs, room.id, content="Открытый тред", reply_to_message_id=root_one["id"]
    )

    await _read_message(client, hr, room.id, reply["id"])
    feed = await _notifications(client, hr)
    assert feed["unread_count"] == 3
    unread = {item["message_id"] for item in feed["items"] if item["read_at"] is None}
    assert unread == {None, other_reply["id"], mention["id"]}

    # Курсор комнаты уже выше упоминания, но чтение общей ленты гасит именно его.
    await _read_message(client, hr, room.id, mention["id"])
    feed = await _notifications(client, hr)
    unread = {item["message_id"]: item for item in feed["items"] if item["read_at"] is None}
    assert set(unread) == {None, other_reply["id"]}
    resp = await client.post(
        "/api/notifications/read", headers=hr,
        json={"notification_id": unread[other_reply["id"]]["id"], "message_id": other_reply["id"]},
    )
    assert resp.status_code == 200, resp.text
    feed = await _notifications(client, hr)
    assert feed["unread_count"] == 1
    assert [item["kind"] for item in feed["items"] if item["read_at"] is None] == ["admin"]


async def test_group_top_level_message_creates_no_notification(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
    session: AsyncSession,
) -> None:
    a = await make_user()
    b = await make_user()
    room = await make_room(created_by=a.id)
    await add_membership(room.id, a.id, "owner")
    await add_membership(room.id, b.id)

    await _send(client, await _headers(client, a), room.id, content="всем привет")

    # Верхнеуровневое сообщение в группе — только бейдж непрочитанных, не уведомление.
    assert await _db_count(session, b.id) == 0


async def test_news_post_only_notifies_participants_in_its_intake(
    client: AsyncClient,
    make_user: MakeUser,
    session: AsyncSession,
) -> None:
    admin = await make_user(role="admin")
    other_admin = await make_user(role="admin")
    participant = await make_user(intake_starts_on=date.today() - timedelta(days=3))
    outsider = await make_user(intake_id=admin.intake_id)
    observer = await make_user(intake_id=participant.intake_id, is_observer=True)
    news = await ensure_news_channel(session, participant.intake_id)
    assert news is not None
    await session.commit()

    post = await _send(
        client, await _headers(client, admin), news.id, content=f"Важный пост @{outsider.username}"
    )

    headers = await _headers(client, participant)
    data = await _notifications(client, headers)
    [item] = data["items"]
    assert data["unread_count"] == 1
    assert item["kind"] == "news"
    assert item["actor_id"] == admin.id
    for user in (admin, other_admin, outsider, observer):
        assert await _db_count(session, user.id) == 0

    await _read_message(client, headers, news.id, post["id"])
    assert (await _notifications(client, headers))["unread_count"] == 0

    # Старые ошибочные строки остаются в БД, но исчезают из ленты и числа непрочитанных.
    session.add(Notification(
        user_id=outsider.id, kind="news", room_id=news.id, message_id=post["id"], actor_id=admin.id
    ))
    await session.commit()
    assert await _db_count(session, outsider.id) == 1
    assert await _notifications(client, await _headers(client, outsider)) == {
        "items": [], "unread_count": 0,
    }


async def test_unread_news_posts_from_different_authors_share_one_notification(
    client: AsyncClient,
    make_user: MakeUser,
    session: AsyncSession,
) -> None:
    first_admin = await make_user(role="admin")
    second_admin = await make_user(role="admin")
    participant = await make_user(intake_starts_on=date.today() - timedelta(days=6))
    news = await ensure_news_channel(session, participant.intake_id)
    assert news is not None
    await session.commit()
    first_headers = await _headers(client, first_admin)
    second_headers = await _headers(client, second_admin)
    participant_headers = await _headers(client, participant)

    first = await _send(client, first_headers, news.id, content="Первый анонс")
    await _send(client, first_headers, news.id, content="Второй анонс")
    third = await _send(client, second_headers, news.id, content="Третий анонс")
    feed = await _notifications(client, participant_headers)
    [group] = feed["items"]
    assert feed["unread_count"] == 1
    assert group["group_count"] == 3
    assert group["message_id"] == third["id"]
    assert group["actor_id"] == second_admin.id
    assert group["preview"] == "Третий анонс"

    await _read_message(client, participant_headers, news.id, first["id"])
    assert (await _notifications(client, participant_headers))["unread_count"] == 1
    await _read_message(client, participant_headers, news.id, third["id"])
    assert (await _notifications(client, participant_headers))["unread_count"] == 0

    await _send(client, first_headers, news.id, content="Новый анонс")
    feed = await _notifications(client, participant_headers)
    [new_group] = [item for item in feed["items"] if item["read_at"] is None]
    assert new_group["id"] != group["id"]
    assert new_group["group_count"] == 1


async def test_admin_notification_filter_uses_selected_intake_and_preserves_other_unread(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    session: AsyncSession,
) -> None:
    admin = await make_user(role="admin")
    first = await make_user(intake_id=admin.intake_id)
    second = await make_user(intake_starts_on=date.today() - timedelta(days=3))
    first_diary = await make_room(created_by=first.id, type="channel")
    first_diary.is_personal = True
    second_diary = await make_room(created_by=second.id, type="channel")
    second_diary.is_personal = True
    second_chat = await make_room(created_by=admin.id)
    second_chat.intake_id = second.intake_id
    common_chat = await make_room(created_by=admin.id)
    common_chat.intake_id = None
    await session.commit()

    scoped_rooms = [first_diary, second_diary, second_chat, common_chat]
    session.add_all([
        Notification(user_id=admin.id, kind="mention", room_id=room.id)
        for room in scoped_rooms
    ] + [Notification(user_id=admin.id, kind="admin", title="Общее")])
    await session.commit()
    headers = await _headers(client, admin)
    first_query = f"?intake_id={first.intake_id}"
    second_query = f"?intake_id={second.intake_id}"

    response = await client.get(f"/api/notifications{first_query}", headers=headers)
    assert response.status_code == 200, response.text
    assert {item["room_id"] for item in response.json()["items"]} == {
        first_diary.id, common_chat.id, None,
    }
    assert response.json()["unread_count"] == 3
    assert (await _notifications(client, headers))["unread_count"] == 5

    dashboard = await client.get(f"/api/dashboard{first_query}", headers=headers)
    assert dashboard.status_code == 200, dashboard.text
    assert dashboard.json()["unread_notifications"] == 3

    response = await client.post(
        f"/api/notifications/read{first_query}", headers=headers,
        json={"up_to_id": 0, "all_visible": True},
    )
    assert response.status_code == 200, response.text
    assert response.json()["unread_count"] == 0
    response = await client.get(f"/api/notifications{second_query}", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["unread_count"] == 2
    assert {
        item["room_id"] for item in response.json()["items"] if item["read_at"] is None
    } == {second_diary.id, second_chat.id}


_ZOOM_TEXT = "Эфир в 20:00\nhttps://us06web.zoom.us/j/86812929090?pwd=Zy533wnP"


async def test_news_notification_feed_redacts_zoom_link_for_cheap_tariff(
    client: AsyncClient,
    make_user: MakeUser,
    session: AsyncSession,
) -> None:
    """ARG-116: REST-лента уведомлений — тот же плейсхолдер, что в самой Рубке (ARG-115)."""
    admin = await make_user(role="admin")
    admin_h = await _headers(client, admin)
    news = await ensure_news_channel(session, admin.intake_id)
    await session.commit()

    cheap_plan = await _create_plan(client, admin_h, CHEAP_TARIFF_NAME)
    cheap_viewer = await make_user(intake_id=admin.intake_id, plan_id=cheap_plan)
    regular_viewer = await make_user(intake_id=admin.intake_id)

    await _send(client, admin_h, news.id, content=_ZOOM_TEXT)

    cheap_data = await _notifications(client, await _headers(client, cheap_viewer))
    cheap_news = next(i for i in cheap_data["items"] if i["kind"] == "news")
    assert "zoom.us" not in cheap_news["preview"]
    assert "Эфир в 20:00" in cheap_news["preview"]

    regular_data = await _notifications(client, await _headers(client, regular_viewer))
    regular_news = next(i for i in regular_data["items"] if i["kind"] == "news")
    assert "zoom.us" in regular_news["preview"]


async def test_news_notification_live_event_redacts_only_for_cheap_tariff_recipient(
    client: AsyncClient,
    make_user: MakeUser,
    session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ARG-116: живая рассылка (on_new_message) считает preview один раз на все
    получателей — регресс-тест на то, что per-получателю всё равно расходится
    правильно (WS notification.new к дешёвому тарифу редактирован, к обычному — нет)."""
    admin = await make_user(role="admin")
    admin_h = await _headers(client, admin)
    news = await ensure_news_channel(session, admin.intake_id)
    await session.commit()

    cheap_plan = await _create_plan(client, admin_h, CHEAP_TARIFF_NAME)
    cheap_viewer = await make_user(intake_id=admin.intake_id, plan_id=cheap_plan)
    regular_viewer = await make_user(intake_id=admin.intake_id)

    published: list[tuple[int, dict[str, object]]] = []

    async def _spy(user_id: int, event: dict[str, object]) -> None:
        published.append((user_id, event))

    monkeypatch.setattr("app.services.notifications.publish_user_event", _spy)

    await _send(client, admin_h, news.id, content=_ZOOM_TEXT)

    by_user = {uid: event for uid, event in published}
    cheap_preview = by_user[cheap_viewer.id]["notification"]["preview"]
    regular_preview = by_user[regular_viewer.id]["notification"]["preview"]
    assert "zoom.us" not in cheap_preview
    assert "zoom.us" in regular_preview


async def test_mention_notifies_group_member(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    a = await make_user()
    b = await make_user()
    room = await make_room(created_by=a.id)
    await add_membership(room.id, a.id, "owner")
    await add_membership(room.id, b.id)

    await _send(
        client, await _headers(client, a), room.id, content=f"эй @{b.username} глянь"
    )

    data = await _notifications(client, await _headers(client, b))
    assert data["unread_count"] == 1
    item = data["items"][0]
    assert item["kind"] == "mention"
    assert item["actor_id"] == a.id
    assert item["room_id"] == room.id


async def test_mention_is_case_insensitive(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    a = await make_user()
    b = await make_user()
    room = await make_room(created_by=a.id)
    await add_membership(room.id, a.id, "owner")
    await add_membership(room.id, b.id)

    # Ник в верхнем регистре в тексте — совпадение регистронезависимо.
    await _send(
        client, await _headers(client, a), room.id, content=f"привет @{b.username.upper()}"
    )

    data = await _notifications(client, await _headers(client, b))
    assert data["unread_count"] == 1
    assert data["items"][0]["kind"] == "mention"


async def test_mention_of_non_member_is_ignored(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
    session: AsyncSession,
) -> None:
    a = await make_user()
    b = await make_user()
    outsider = await make_user()
    room = await make_room(created_by=a.id)
    await add_membership(room.id, a.id, "owner")
    await add_membership(room.id, b.id)

    await _send(
        client, await _headers(client, a), room.id, content=f"@{outsider.username} ау"
    )

    # Аутсайдер не в комнате — уведомление ему не уходит (IDOR).
    assert await _db_count(session, outsider.id) == 0


async def test_self_mention_creates_no_notification(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
    session: AsyncSession,
) -> None:
    a = await make_user()
    room = await make_room(created_by=a.id)
    await add_membership(room.id, a.id, "owner")

    await _send(
        client, await _headers(client, a), room.id, content=f"напоминалка @{a.username}"
    )

    assert await _db_count(session, a.id) == 0


async def test_reply_wins_over_mention_no_double_notify(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
    session: AsyncSession,
) -> None:
    a = await make_user()
    b = await make_user()
    room = await make_room(created_by=a.id)
    await add_membership(room.id, a.id, "owner")
    await add_membership(room.id, b.id)

    ha = await _headers(client, a)
    hb = await _headers(client, b)
    root = await _send(client, ha, room.id, content="root")
    before = await _db_count(session, a.id)
    # B отвечает на корень A и заодно упоминает A в тексте — ровно одно уведомление,
    # вид 'reply' (приоритетнее mention).
    await _send(
        client, hb, room.id, content=f"@{a.username} вот", reply_to_message_id=root["id"]
    )

    data = await _notifications(client, ha)
    assert data["items"][0]["kind"] == "reply"
    assert await _db_count(session, a.id) == before + 1


async def test_mark_read_clears_unread(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    a = await make_user()
    b = await make_user()
    room = await make_room(created_by=a.id, type="dm", name=None)
    await add_membership(room.id, a.id)
    await add_membership(room.id, b.id)
    await _send(client, await _headers(client, a), room.id, content="ping")

    hb = await _headers(client, b)
    assert (await _notifications(client, hb))["unread_count"] == 1

    resp = await client.post("/api/notifications/read", headers=hb, json={})
    assert resp.status_code == 200, resp.text
    assert resp.json()["unread_count"] == 0
    assert (await _notifications(client, hb))["unread_count"] == 0


async def test_feed_drops_notifications_read_over_48h_ago(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
    session: AsyncSession,
) -> None:
    a = await make_user()
    b = await make_user()
    room = await make_room(created_by=a.id, type="dm", name=None)
    await add_membership(room.id, a.id)
    await add_membership(room.id, b.id)

    ha = await _headers(client, a)
    hb = await _headers(client, b)

    # Старое: b получает уведомление, читает его прямо сейчас, но помечаем read_at
    # так, будто это случилось больше 48 часов назад.
    await _send(client, ha, room.id, content="old ping")
    old_id = (await _notifications(client, hb))["items"][0]["id"]
    await client.post("/api/notifications/read", headers=hb, json={"up_to_id": old_id})
    stale_read_at = datetime.now(UTC) - timedelta(hours=49)
    await session.execute(
        update(Notification).where(Notification.id == old_id).values(read_at=stale_read_at)
    )
    await session.commit()

    # Свежее: новое уведомление, прочитанное только что.
    await _send(client, ha, room.id, content="fresh ping")
    fresh_id = (await _notifications(client, hb))["items"][0]["id"]
    await client.post("/api/notifications/read", headers=hb, json={"up_to_id": fresh_id})

    data = await _notifications(client, hb)
    ids = [item["id"] for item in data["items"]]
    assert fresh_id in ids
    assert old_id not in ids
    assert data["unread_count"] == 0

    # Строка никуда не делась из БД — фильтр только в выдаче.
    assert await session.scalar(
        select(func.count()).select_from(Notification).where(Notification.id == old_id)
    ) == 1


async def test_preview_strips_inline_formatting_marks(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Превью в колокольчике/push — обычный текст: маркеры **/*/++ панели
    форматирования (frontend/src/features/chat/useTextFormatting.tsx) не рендерятся
    нигде на бэкенде, значит не должны утекать в превью как сырые символы."""
    a = await make_user()
    b = await make_user()
    room = await make_room(created_by=a.id, type="dm", name=None)
    await add_membership(room.id, a.id)
    await add_membership(room.id, b.id)

    await _send(
        client,
        await _headers(client, a),
        room.id,
        content="**жирный** и *курсив* и ++подчёркнутый++ текст",
    )

    data = await _notifications(client, await _headers(client, b))
    item = data["items"][0]
    assert item["preview"] == "жирный и курсив и подчёркнутый текст"


async def test_bold_mention_still_notifies(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """@упоминание внутри жирного (**@user**) — маркер стоит впритык к @, серверный
    парсер упоминаний (_MENTION_RE) требует лишь «не словесный символ перед @», а `*`
    им не является — регрессия не должна возникнуть при добавлении разметки."""
    a = await make_user()
    b = await make_user()
    room = await make_room(created_by=a.id)
    await add_membership(room.id, a.id, "owner")
    await add_membership(room.id, b.id)

    await _send(
        client, await _headers(client, a), room.id, content=f"**@{b.username}** глянь"
    )

    data = await _notifications(client, await _headers(client, b))
    assert data["unread_count"] == 1
    item = data["items"][0]
    assert item["kind"] == "mention"
    assert item["actor_id"] == a.id


async def test_quote_in_group_notifies_original_author(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Цитата — второй, более тихий слой поверх _recipients: верхнеуровневое
    сообщение в группе само по себе не уведомляет (см. test_group_top_level_
    message_creates_no_notification), но цитата в нём — уведомляет автора оригинала."""
    a = await make_user()
    b = await make_user()
    room = await make_room(created_by=a.id)
    await add_membership(room.id, a.id, "owner")
    await add_membership(room.id, b.id)

    ha = await _headers(client, a)
    hb = await _headers(client, b)

    original = await _send(client, ha, room.id, content="root")
    await _send(
        client, hb, room.id, content="цитирую тебя", quoted_message_id=original["id"]
    )

    data = await _notifications(client, ha)
    assert data["unread_count"] == 1
    assert data["items"][0]["kind"] == "reply"
    assert data["items"][0]["actor_id"] == b.id


async def test_self_quote_creates_no_notification(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
    session: AsyncSession,
) -> None:
    a = await make_user()
    room = await make_room(created_by=a.id)
    await add_membership(room.id, a.id, "owner")
    ha = await _headers(client, a)

    original = await _send(client, ha, room.id, content="root")
    await _send(
        client, ha, room.id, content="цитирую себя", quoted_message_id=original["id"]
    )
    assert await _db_count(session, a.id) == 0


async def test_quote_of_third_party_inside_thread_does_not_steal_reply(
    client: AsyncClient,
    make_user: MakeUser,
    make_room: MakeRoom,
    add_membership: AddMembership,
) -> None:
    """Ответ в треде с цитатой третьего: автор КОРНЯ не теряет своё 'reply', автор
    процитированного получает своё — ровно по одному уведомлению каждому, без дублей."""
    a = await make_user()
    b = await make_user()
    c = await make_user()
    room = await make_room(created_by=a.id)
    await add_membership(room.id, a.id, "owner")
    await add_membership(room.id, b.id)
    await add_membership(room.id, c.id)

    ha = await _headers(client, a)
    hb = await _headers(client, b)
    hc = await _headers(client, c)

    root = await _send(client, ha, room.id, content="root")
    aside = await _send(client, hb, room.id, content="реплика в сторону")
    await _send(
        client,
        hc,
        room.id,
        content="ответ в треде с цитатой b",
        reply_to_message_id=root["id"],
        quoted_message_id=aside["id"],
    )

    a_data = await _notifications(client, ha)
    assert a_data["unread_count"] == 1
    assert a_data["items"][0]["kind"] == "reply"
    assert a_data["items"][0]["actor_id"] == c.id

    b_data = await _notifications(client, hb)
    assert b_data["unread_count"] == 1
    assert b_data["items"][0]["kind"] == "reply"
    assert b_data["items"][0]["actor_id"] == c.id
