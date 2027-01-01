"""Integration coverage for enrolling an existing account in the admin panel."""

from datetime import UTC, date, datetime

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.domain_catalog import Expedition, ExpeditionPlan
from app.models.membership import ExpeditionAdmin, Membership, Participant

from .conftest import MakeUser, auth_headers, get_or_create_intake, login


async def test_admin_enrollment_is_scoped_and_repeatable(
    client: AsyncClient,
    session: AsyncSession,
    make_user: MakeUser,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = await get_or_create_intake(session, date(2020, 8, 1))
    second = await get_or_create_intake(session, date(2020, 9, 1))
    operator = await make_user(intake_id=second.id)
    account = await make_user(intake_id=first.id)
    password_hash = account.password_hash
    previous_member = Membership(user_id=account.id, expedition_id=first.id, is_active=True)
    operator_member = Membership(user_id=operator.id, expedition_id=second.id, is_active=True)
    session.add_all([previous_member, operator_member])
    for intake in (first, second):
        session.add(Expedition(id=intake.id, starts_on=intake.starts_on, ends_on=intake.ends_on))
    await session.flush()
    first_plan = ExpeditionPlan(name="A", expedition_id=first.id, price=100)
    second_plan = ExpeditionPlan(name="B", expedition_id=second.id, price=200)
    session.add_all([first_plan, second_plan, ExpeditionAdmin(membership_id=operator_member.id)])
    await session.flush()
    graduated = datetime.now(UTC)
    previous = Participant(
        membership_id=previous_member.id, expedition_id=first.id,
        plan_id=first_plan.id, graduated_at=graduated,
    )
    session.add(previous)
    await session.commit()

    token = await login(client, operator.username, "initpass123")
    headers = auth_headers(token["access_token"])
    listed = await client.get("/api/auth/participations", headers=headers)
    headers["X-Expedition-Revision"] = listed.json()["participation"]["revision"]
    url = f"/api/admin/enrollment?context_expedition_id={second.id}"
    data = {"user_id": account.id, "expedition_id": second.id, "plan_id": second_plan.id}

    assert (await client.get(url, headers=headers)).json() is None
    assert (await client.post(url, headers=headers, json=data)).status_code == 404
    monkeypatch.setattr(get_settings(), "expedition_enrollment_enabled", True)

    options = await client.get(url, headers=headers)
    assert options.status_code == 200
    assert [row["id"] for row in options.json()["expeditions"]] == [second.id]
    assert options.json()["expeditions"][0]["plans"] == [{"id": second_plan.id, "name": "B"}]
    assert any(row["id"] == account.id for row in options.json()["accounts"])

    forbidden = await client.post(url, headers=headers, json={
        **data, "expedition_id": first.id, "plan_id": first_plan.id,
    })
    assert forbidden.status_code == 403
    wrong_plan = await client.post(url, headers=headers, json={**data, "plan_id": first_plan.id})
    assert wrong_plan.status_code == 400
    stale = await client.post(
        url, headers={**headers, "X-Expedition-Revision": "stale"}, json=data,
    )
    assert stale.status_code == 409

    enrolled = await client.post(url, headers=headers, json=data)
    assert enrolled.status_code == 200, enrolled.text
    repeated = await client.post(url, headers=headers, json=data)
    assert repeated.json() == enrolled.json()
    membership_id = enrolled.json()["membership_id"]
    assert enrolled.json()["plan"]["id"] == second_plan.id
    memberships = list(await session.scalars(
        select(Membership).where(Membership.user_id == account.id)
    ))
    assert {item.id for item in memberships} == {previous_member.id, membership_id}
    await session.refresh(previous)
    await session.refresh(account)
    assert previous.plan_id == first_plan.id
    assert previous.graduated_at == graduated
    assert account.intake_id == first.id
    assert account.password_hash == password_hash
