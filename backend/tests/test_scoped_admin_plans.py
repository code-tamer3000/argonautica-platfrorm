"""HTTP coverage for the expedition-scoped tariff catalog."""

from datetime import date

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.domain_catalog import Expedition, ExpeditionPlan
from app.models.membership import ExpeditionAdmin, Membership
from app.models.platform_admin import PlatformAdmin

from .conftest import MakeUser, auth_headers, get_or_create_intake, login


async def test_scoped_plan_admin_crud(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(get_settings(), "expedition_plan_admin_enabled", True)
    first = await get_or_create_intake(session, date(2020, 4, 1))
    second = await get_or_create_intake(session, date(2020, 5, 1))
    local_admin = await make_user(intake_id=first.id)
    global_admin = await make_user(intake_id=first.id)
    participant = await make_user(intake_id=first.id)
    membership = Membership(user_id=local_admin.id, expedition_id=first.id, is_active=True)
    session.add_all([
        Expedition(id=first.id, starts_on=first.starts_on, ends_on=first.ends_on),
        Expedition(id=second.id, starts_on=second.starts_on, ends_on=second.ends_on),
        PlatformAdmin(user_id=global_admin.id),
        membership,
        Membership(user_id=participant.id, expedition_id=first.id, is_active=True),
    ])
    await session.flush()
    session.add(ExpeditionAdmin(membership_id=membership.id))
    imported = ExpeditionPlan(name="Огонь", price=100, expedition_id=second.id, legacy_plan_id=123)
    session.add(imported)
    await session.commit()

    first_url = f"/api/admin/expeditions/{first.id}/plans"
    second_url = f"/api/admin/expeditions/{second.id}/plans"
    participant_token = await login(client, participant.username, "initpass123")
    viewer = auth_headers(participant_token["access_token"])
    listed = await client.get("/api/auth/participations", headers=viewer)
    viewer["X-Expedition-Revision"] = listed.json()["participation"]["revision"]
    assert (await client.get(first_url, headers=viewer)).status_code == 403

    local_token = await login(client, local_admin.username, "initpass123")
    local = auth_headers(local_token["access_token"])
    listed = await client.get("/api/auth/participations", headers=local)
    assert listed.status_code == 200
    local["X-Expedition-Revision"] = listed.json()["participation"]["revision"]

    created = await client.post(first_url, headers=local, json={"name": "A", "price": 100})
    assert created.status_code == 201, created.text
    plan_id = created.json()["id"]
    assert (await client.get(second_url, headers=local)).status_code == 403
    assert (await client.patch(
        f"{first_url}/{imported.id}", headers=local, json={"price": 50}
    )).status_code == 404

    token = await login(client, global_admin.username, "initpass123")
    headers = auth_headers(token["access_token"])
    listed = await client.get("/api/auth/participations", headers=headers)
    assert listed.status_code == 200
    headers["X-Expedition-Revision"] = listed.json()["participation"]["revision"]
    switched = await client.put(
        "/api/auth/participation", headers=headers, json={"expedition_id": second.id}
    )
    assert switched.status_code == 200
    assert (await client.patch(
        f"{first_url}/{plan_id}", headers=headers, json={"price": 99}
    )).status_code == 409

    headers["X-Expedition-Revision"] = switched.json()["revision"]
    updated = await client.patch(
        f"{second_url}/{imported.id}", headers=headers, json={"price": 200, "is_active": False}
    )
    assert updated.status_code == 200, updated.text
    listed = await client.get(second_url, headers=headers)
    assert listed.status_code == 200
    assert [(row["id"], row["price"], row["is_active"]) for row in listed.json()] == [
        (imported.id, 200, False)
    ]
    listed = await client.get(first_url, headers=local)
    assert listed.status_code == 200
    assert [(row["id"], row["price"]) for row in listed.json()] == [(plan_id, 100)]
    assert (await client.delete(f"{second_url}/{imported.id}", headers=headers)).status_code == 409
    assert (await client.delete(f"{first_url}/{plan_id}", headers=local)).status_code == 204

    monkeypatch.setattr(get_settings(), "expedition_plan_admin_enabled", False)
    assert (await client.get(first_url, headers=local)).json() is None
    assert (await client.post(
        first_url, headers=local, json={"name": "A", "price": 100}
    )).status_code == 404
