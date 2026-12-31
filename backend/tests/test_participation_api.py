"""HTTP coverage for the participation selector against PostgreSQL."""

import asyncio
from datetime import date, timedelta

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.security import create_access_token
from app.models.membership import ExpeditionAdmin, Membership, Participant
from app.models.platform_admin import PlatformAdmin

from .conftest import MakeUser, auth_headers, get_or_create_intake, login

ME = "/api/auth/me"
PARTICIPATIONS = "/api/auth/participations"
SWITCH = "/api/auth/participation"


async def test_participation_list_switch_and_me(
    client: AsyncClient, session: AsyncSession, make_user: MakeUser
) -> None:
    user = await make_user(role="admin", is_navigator=True)
    first_id = user.intake_id
    assert first_id is not None
    second = await get_or_create_intake(session, date.today() - timedelta(days=70))
    foreign = await get_or_create_intake(session, date.today() - timedelta(days=100))
    first_membership = Membership(user_id=user.id, expedition_id=first_id, is_active=True)
    second_membership = Membership(
        user_id=user.id, expedition_id=second.id, is_active=True, can_view_cabin_entries=True
    )
    session.add_all([
        first_membership,
        second_membership,
        Membership(user_id=user.id, expedition_id=foreign.id, is_active=False),
    ])
    await session.flush()
    session.add_all([
        ExpeditionAdmin(membership_id=first_membership.id, is_navigator=True),
        Participant(membership_id=second_membership.id),
    ])
    user.last_expedition_id = first_id
    await session.commit()

    tokens = await login(client, user.username, "initpass123")
    viewer = auth_headers(tokens["access_token"])
    other_tokens = await login(client, user.username, "initpass123")
    other_viewer = auth_headers(other_tokens["access_token"])

    legacy = await client.get("/api/admin/expedition-context", headers=viewer)
    assert legacy.status_code == 200, legacy.text
    listed = await client.get(PARTICIPATIONS, headers=viewer)
    assert listed.status_code == 200, listed.text
    data = listed.json()
    assert [row["id"] for row in data["available_participations"]] == [first_id, second.id]
    first = data["participation"]
    assert first["capabilities"]["expedition_id"] == first_id
    assert first["capabilities"]["can_administer"]
    assert first["capabilities"]["is_navigator"]
    assert data["legacy_revision"] == legacy.json()["revision"]
    assert (await client.get(PARTICIPATIONS, headers=other_viewer)).json()[
        "participation"
    ]["capabilities"]["expedition_id"] == first_id
    me = await client.get(ME, headers=viewer)
    assert me.status_code == 200, me.text
    assert me.json()["participation"] == first
    assert me.json()["available_participations"] == data["available_participations"]

    current_headers = {**viewer, "X-Expedition-Revision": first["revision"]}
    assert (await client.put(
        SWITCH, headers=current_headers, json={"expedition_id": foreign.id}
    )).status_code == 403
    assert (await client.put(
        SWITCH, headers=viewer, json={"expedition_id": second.id}
    )).status_code == 409

    # Two tabs share this access token and submit the same revision concurrently.
    responses = await asyncio.gather(*(
        client.put(SWITCH, headers=current_headers, json={"expedition_id": second.id})
        for _ in range(2)
    ))
    assert sorted(response.status_code for response in responses) == [200, 409]
    switched = next(response.json() for response in responses if response.status_code == 200)
    assert switched["revision"] != first["revision"]
    assert switched["capabilities"]["expedition_id"] == second.id
    assert switched["capabilities"]["is_participant"]
    assert switched["capabilities"]["can_review_cabin"]
    assert not switched["capabilities"]["can_administer"]
    assert not switched["capabilities"]["is_navigator"]

    refreshed = await client.post(
        "/api/auth/refresh", json={"refresh_token": tokens["refresh_token"]}
    )
    assert refreshed.status_code == 200, refreshed.text
    viewer = auth_headers(refreshed.json()["access_token"])
    me = (await client.get(ME, headers=viewer)).json()
    assert me["participation"] == switched
    assert me["role"] == "admin"
    assert me["intake_id"] == first_id
    assert me["is_navigator"]
    legacy_after = await client.get("/api/admin/expedition-context", headers=viewer)
    assert legacy_after.status_code == 200, legacy_after.text
    assert legacy_after.json()["intake_id"] == second.id
    assert legacy_after.json()["revision"] != legacy.json()["revision"]
    stale_legacy = await client.put(
        "/api/admin/expedition-context",
        headers={**viewer, "X-Expedition-Revision": legacy.json()["revision"]},
        json={"intake_id": first_id},
    )
    assert stale_legacy.status_code == 409
    listed_after = (await client.get(PARTICIPATIONS, headers=viewer)).json()
    assert listed_after["legacy_revision"] == legacy_after.json()["revision"]
    other_context = (await client.get(PARTICIPATIONS, headers=other_viewer)).json()["participation"]
    assert other_context["capabilities"]["expedition_id"] == first_id

    second_membership.is_active = False
    await session.commit()
    assert (await client.put(
        SWITCH,
        headers={**viewer, "X-Expedition-Revision": switched["revision"]},
        json={"expedition_id": first_id},
    )).status_code == 409
    me = (await client.get(ME, headers=viewer)).json()
    assert me["participation"]["revision"] != switched["revision"]
    assert me["participation"]["capabilities"]["expedition_id"] is None
    assert [row["id"] for row in me["available_participations"]] == [first_id]


async def test_platform_admin_can_select_without_membership(
    client: AsyncClient, session: AsyncSession, make_user: MakeUser
) -> None:
    user = await make_user()
    other = await get_or_create_intake(session, date.today() - timedelta(days=95))
    session.add(PlatformAdmin(user_id=user.id))
    await session.commit()
    viewer = auth_headers((await login(client, user.username, "initpass123"))["access_token"])

    listed = await client.get(PARTICIPATIONS, headers=viewer)
    assert listed.status_code == 200, listed.text
    assert user.intake_id in {row["id"] for row in listed.json()["available_participations"]}
    assert listed.json()["participation"]["capabilities"]["expedition_id"] == user.intake_id
    assert listed.json()["legacy_revision"] is None
    revision = listed.json()["participation"]["revision"]
    switched = await client.put(
        SWITCH,
        headers={**viewer, "X-Expedition-Revision": revision},
        json={"expedition_id": other.id},
    )
    assert switched.status_code == 200, switched.text
    caps = switched.json()["capabilities"]
    assert caps["is_platform_admin"] and caps["can_administer"]
    assert caps["membership_id"] is None
    assert caps["expedition_id"] == other.id


async def test_participation_requires_a_signed_session_and_respects_account_gate(
    client: AsyncClient, make_user: MakeUser,
) -> None:
    user = await make_user(must_change=True)
    viewer = auth_headers((await login(client, user.username, "initpass123"))["access_token"])
    body = {"expedition_id": user.intake_id}
    assert (await client.get(PARTICIPATIONS)).status_code == 401
    assert (await client.put(SWITCH, json=body)).status_code == 401
    assert (await client.get(PARTICIPATIONS, headers=viewer)).status_code == 403
    assert (await client.put(SWITCH, headers=viewer, json=body)).status_code == 403
    assert (await client.get(ME, headers=viewer)).status_code == 200

    active_user = await make_user()
    legacy_viewer = auth_headers(create_access_token(active_user.id))
    me = await client.get(ME, headers=legacy_viewer)
    assert me.status_code == 200, me.text
    assert me.json()["participation"] is None
    assert me.json()["available_participations"] == []
    assert (await client.get(PARTICIPATIONS, headers=legacy_viewer)).status_code == 401
    assert (await client.put(SWITCH, headers=legacy_viewer, json=body)).status_code == 401
