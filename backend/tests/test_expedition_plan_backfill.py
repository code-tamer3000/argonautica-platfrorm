"""Integration coverage for scoped copies of shared legacy tariffs."""

import uuid
from datetime import date, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.domain_catalog import ExpeditionPlan
from app.models.intake import Intake
from app.models.intake_application import STATUS_CONFIRMED, IntakeApplication
from app.models.membership import Membership, Participant
from app.models.plan import Plan
from scripts.backfill_expedition_plans import backfill_expedition_plans
from scripts.backfill_memberships import ApprovedProfile, backfill_memberships

from .conftest import MakeUser


async def test_backfill_copies_plans_and_preserves_legacy_terms(
    session: AsyncSession, make_user: MakeUser
) -> None:
    user = await make_user()
    assert user.intake_id is not None
    earlier, manual, ambiguous = [
        Intake(starts_on=start, ends_on=start + timedelta(days=28))
        for start in (date(2090, 1, 1), date(2090, 2, 1), date(2090, 3, 1))
    ]
    legacy = Plan(name="Navigator", price=100, description="Terms", discipline_tracked=True)
    another_plan = Plan(name="Legacy alternative", price=500, is_active=False)
    session.add_all([earlier, manual, ambiguous, legacy, another_plan])
    await session.flush()
    user.plan_id = legacy.id
    application = IntakeApplication(
        tg_id=uuid.uuid4().int % (2**63),
        user_id=user.id,
        intake_id=earlier.id,
        plan_id=legacy.id,
        status=STATUS_CONFIRMED,
        price_snapshot={str(legacy.id): 70},
        offer_version="v1",
    )
    session.add(application)
    session.add_all([
        IntakeApplication(
            tg_id=uuid.uuid4().int % (2**63),
            user_id=user.id,
            intake_id=ambiguous.id,
            plan_id=plan_id,
            status=STATUS_CONFIRMED,
        )
        for plan_id in (legacy.id, another_plan.id)
    ])
    await session.flush()
    await backfill_memberships(session, [
        ApprovedProfile(
            user_id=user.id, expedition_id=manual.id, profile="participant", is_active=False
        )
    ])

    first_run = await backfill_expedition_plans(session)
    assert first_run.copied_plans >= 2
    assert first_run.updated_profiles >= 4
    assert first_run.profiles_without_plan >= 2

    plans = {
        row.expedition_id: row
        for row in await session.scalars(
            select(ExpeditionPlan).where(ExpeditionPlan.legacy_plan_id == legacy.id)
        )
    }
    current = plans[user.intake_id]
    historical = plans[earlier.id]
    assert current.id != historical.id
    assert (current.name, current.price, current.description) == ("Navigator", 100, "Terms")
    assert current.is_active and current.discipline_tracked

    profiles = {
        row.expedition_id: row
        for row in await session.scalars(
            select(Participant)
            .join(Membership, Participant.membership_id == Membership.id)
            .where(Membership.user_id == user.id)
        )
    }
    assert profiles[user.intake_id].plan_id == current.id
    assert profiles[earlier.id].plan_id == historical.id
    assert profiles[manual.id].plan_id is None
    assert profiles[ambiguous.id].plan_id is None

    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            profiles[manual.id].plan_id = historical.id
            await session.flush()

    historical.price = 200
    await session.flush()
    second_run = await backfill_expedition_plans(session)
    assert second_run.copied_plans == second_run.updated_profiles == 0
    assert second_run.profiles_without_plan == first_run.profiles_without_plan
    await session.refresh(historical)
    await session.refresh(current)
    await session.refresh(application)
    assert historical.price == 200
    assert current.price == legacy.price == 100
    assert application.plan_id == legacy.id
    assert application.price_snapshot == {str(legacy.id): 70}
    assert application.offer_version == "v1"
