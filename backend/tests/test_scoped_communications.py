"""Integration checks for ARG-241 against the real HTTP, PostgreSQL and Redis paths."""

from datetime import date, timedelta

import pytest
from httpx import AsyncClient
from httpx_ws import WebSocketDisconnect, aconnect_ws
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.models.domain_catalog import Expedition, ExpeditionPlan
from app.models.membership import ExpeditionAdmin, Membership, Participant
from app.models.room import Room, RoomExpeditionPlan
from app.models.user import User
from app.ws.pubsub import publish_room_event, publish_user_event

from .conftest import AddMembership, MakeUser, auth_headers, get_or_create_intake, login
from .test_ws import _client, _is, _wait, _ws_url


@pytest.fixture(autouse=True)
def enable_scoped_communications(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "expedition_communications_enabled", True)


async def _scope(client: AsyncClient, headers: dict[str, str]) -> dict[str, str]:
    response = await client.get("/api/auth/participations", headers=headers)
    assert response.status_code == 200, response.text
    data = response.json()
    scoped = {**headers, "X-Participation-Revision": data["participation"]["revision"]}
    if data["legacy_revision"]:
        scoped["X-Expedition-Revision"] = data["legacy_revision"]
    return scoped


async def _participate(
    session: AsyncSession, user: User, expedition_id: int, *, navigator: bool = False,
) -> Membership:
    membership = Membership(user_id=user.id, expedition_id=expedition_id, is_active=True)
    session.add(membership)
    await session.flush()
    if navigator:
        session.add(ExpeditionAdmin(membership_id=membership.id, is_navigator=True))
    else:
        session.add(Participant(membership_id=membership.id))
    await session.flush()
    return membership


async def test_switch_scopes_channels_and_contacts_but_preserves_dm_history(
    client: AsyncClient, session: AsyncSession, make_user: MakeUser,
) -> None:
    viewer = await make_user(role="admin")
    navigator = await make_user()
    assert viewer.intake_id is not None
    other = await get_or_create_intake(session, date.today() - timedelta(days=131))
    viewer.last_expedition_id = viewer.intake_id
    await _participate(session, viewer, viewer.intake_id, navigator=True)
    await _participate(session, viewer, other.id)
    await _participate(session, navigator, viewer.intake_id, navigator=True)
    foreign = Room(type="channel", created_by=viewer.id, intake_id=other.id, name="B")
    session.add(foreign)
    await session.commit()

    credentials = await login(client, viewer.username, "initpass123")
    account = auth_headers(credentials["access_token"])
    first = await _scope(client, account)
    strangers_room = f"/api/rooms/{foreign.id}"
    assert (await client.get(strangers_room, headers=first)).status_code == 404
    assert (await client.get(f"{strangers_room}/messages", headers=first)).status_code == 404
    assert (await client.post(
        f"{strangers_room}/messages", headers=first, json={"content": "foreign"},
    )).status_code == 404
    assert (await client.post(
        f"{strangers_room}/read", headers=first, json={"last_read_message_id": 1},
    )).status_code == 404
    contacts = await client.get("/api/users/contacts?navigators_only=true", headers=first)
    assert [row["id"] for row in contacts.json() if row["id"] == navigator.id] == [navigator.id]
    created = await client.post(
        "/api/rooms", headers=first, json={"type": "dm", "peer_id": navigator.id},
    )
    assert created.status_code == 201, created.text
    dm = f"/api/rooms/{created.json()['id']}"

    message = await client.post(f"{dm}/messages", headers=first, json={"content": "history"})
    assert message.status_code == 201, message.text
    message_id = message.json()["id"]
    cursor = await client.post(
        f"{dm}/read", headers=first, json={"last_read_message_id": message_id},
    )
    assert cursor.status_code == 200, cursor.text

    switched = await client.put(
        "/api/auth/participation",
        headers={**account, "X-Expedition-Revision": first["X-Participation-Revision"]},
        json={"expedition_id": other.id},
    )
    assert switched.status_code == 200, switched.text
    assert (await client.get(f"{dm}/messages", headers=first)).status_code == 409
    second = await _scope(client, account)
    assert (await client.get(strangers_room, headers=second)).status_code == 200
    assert (await client.patch(strangers_room, headers=second, json={"name": "new"})).status_code == 403
    listed = await client.get("/api/users/contacts?navigators_only=true", headers=second)
    assert all(row["id"] != navigator.id for row in listed.json())
    history = await client.get(f"{dm}/messages", headers=second)
    assert history.status_code == 200, history.text
    assert history.json()[0]["id"] == message_id
    assert history.json()[0]["sender_id"] == viewer.id
    item = await client.get(dm, headers=second)
    assert item.json()["peer_is_intake_navigator"] is False
    restored = await client.post(
        "/api/rooms", headers=second, json={"type": "dm", "peer_id": navigator.id},
    )
    assert restored.status_code == 200, restored.text
    assert restored.json()["id"] == created.json()["id"]
    cursor = await client.post(
        f"{dm}/read", headers=second, json={"last_read_message_id": message_id},
    )
    assert cursor.json()["last_read_message_id"] == message_id


async def test_channel_tariffs_are_scoped_and_checked_on_every_read(
    client: AsyncClient, session: AsyncSession, make_user: MakeUser,
) -> None:
    viewer = await make_user()
    assert viewer.intake_id is not None
    expedition = await get_or_create_intake(session, date.today() - timedelta(days=132))
    session.add(Expedition(
        id=expedition.id, starts_on=expedition.starts_on, ends_on=expedition.ends_on,
    ))
    await session.flush()
    plan = ExpeditionPlan(expedition_id=expedition.id, name="Required", price=100)
    session.add(plan)
    await session.flush()
    viewer.last_expedition_id = expedition.id
    membership = await _participate(session, viewer, expedition.id)
    room = Room(type="channel", created_by=viewer.id, intake_id=expedition.id, name="Restricted")
    session.add(room)
    await session.flush()
    session.add(RoomExpeditionPlan(
        room_id=room.id, expedition_id=expedition.id, plan_id=plan.id,
    ))
    await session.commit()

    token = (await login(client, viewer.username, "initpass123"))["access_token"]
    headers = await _scope(client, auth_headers(token))
    path = f"/api/rooms/{room.id}"
    assert (await client.get(path, headers=headers)).status_code == 403
    assert (await client.get(f"{path}/messages", headers=headers)).status_code == 403
    profile = await session.get(Participant, membership.id)
    assert profile is not None
    profile.expedition_id = expedition.id
    profile.plan_id = plan.id
    await session.commit()
    assert (await client.get(path, headers=headers)).status_code == 200
    assert room.id in {row["id"] for row in (await client.get("/api/rooms", headers=headers)).json()}


async def test_socket_denies_foreign_room_and_closes_after_membership_revocation(
    session: AsyncSession, make_user: MakeUser, add_membership: AddMembership,
) -> None:
    user = await make_user()
    assert user.intake_id is not None
    foreign = await get_or_create_intake(session, date.today() - timedelta(days=133))
    membership = await _participate(session, user, user.intake_id)
    channel = Room(type="channel", created_by=user.id, intake_id=user.intake_id, name="Own")
    closed = Room(type="channel", created_by=user.id, intake_id=foreign.id, name="Foreign")
    group = Room(type="group", created_by=user.id, intake_id=user.intake_id, name="Group")
    session.add_all((channel, closed, group))
    await session.commit()
    group_membership = await add_membership(group.id, user.id, "member")
    async with _client() as client:
        token = (await login(client, user.username, "initpass123"))["access_token"]
        headers = await _scope(client, auth_headers(token))
        url = f"{_ws_url(token)}&participation={headers['X-Participation-Revision']}"
        async with aconnect_ws(url, client) as ws:
            await ws.send_json({"type": "subscribe", "room_id": closed.id})
            assert (await _wait(ws, _is("error")))["room_id"] == closed.id
            await ws.send_json({"type": "subscribe", "room_id": channel.id})
            await _wait(ws, _is("subscribed"))
            await ws.send_json({"type": "subscribe", "room_id": group.id})
            await _wait(ws, _is("subscribed"))
            await session.delete(group_membership)
            await session.commit()
            await publish_room_event(group.id, {"type": "revoked-room"})
            await publish_user_event(user.id, {"type": "barrier"})
            event = await _wait(ws, lambda m: m["type"] in ("revoked-room", "barrier"))
            assert event["type"] == "barrier"

            membership.is_active = False
            await session.commit()
            await publish_room_event(channel.id, {"type": "revoked-expedition"})
            with pytest.raises(WebSocketDisconnect) as error:
                await _wait(ws, _is("revoked-expedition"))
            assert error.value.code == 1008
