"""Integration coverage for the membership expansion and backfill."""

import uuid
from datetime import UTC, date, datetime, timedelta

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.intake_application import (
    STATUS_CONFIRMED,
    STATUS_EXPIRED,
    IntakeApplication,
)
from app.models.membership import ExpeditionAdmin, Membership, Participant
from scripts.backfill_memberships import ApprovedProfile, backfill_memberships

from .conftest import MakeUser, get_or_create_intake


async def test_backfill_preserves_independent_memberships(
    session: AsyncSession, make_user: MakeUser
) -> None:
    user = await make_user()
    admin = await make_user(role="admin")
    global_only = await make_user(role="admin")
    current = user.intake_id
    assert current is not None
    earlier_start = date.today() - timedelta(days=100)
    earlier = await get_or_create_intake(session, earlier_start, earlier_start + timedelta(days=28))
    pending_start = earlier_start - timedelta(days=100)
    pending = await get_or_create_intake(session, pending_start, pending_start + timedelta(days=28))

    confirmed_at = datetime(2026, 9, 1, tzinfo=UTC)
    session.add_all(
        [
            IntakeApplication(
                tg_id=uuid.uuid4().int % (2**63),
                user_id=user.id,
                intake_id=earlier.id,
                status=STATUS_CONFIRMED,
                confirmed_at=confirmed_at,
            ),
            IntakeApplication(
                tg_id=uuid.uuid4().int % (2**63),
                user_id=user.id,
                intake_id=pending.id,
                status=STATUS_EXPIRED,
            ),
        ]
    )
    await session.flush()

    approved = [
        ApprovedProfile(
            user_id=admin.id, expedition_id=earlier.id, profile="admin", is_active=True
        ),
        ApprovedProfile(
            user_id=user.id, expedition_id=current, profile="admin", is_active=True
        ),
        ApprovedProfile(
            user_id=admin.id, expedition_id=pending.id, profile="participant", is_active=False
        ),
    ]
    relevant_users = (user.id, admin.id, global_only.id)
    scoped = select(Membership).where(Membership.user_id.in_(relevant_users))
    await backfill_memberships(session, approved)
    original = {
        (row.user_id, row.expedition_id): row.id for row in (await session.scalars(scoped))
    }
    await backfill_memberships(session, approved)

    memberships = {
        (row.user_id, row.expedition_id): row for row in (await session.scalars(scoped))
    }
    assert {key: row.id for key, row in memberships.items()} == original
    assert memberships.keys() == {
        (user.id, current),
        (user.id, earlier.id),
        (admin.id, earlier.id),
        (admin.id, pending.id),
    }
    current_membership = memberships[user.id, current]
    historical_membership = memberships[user.id, earlier.id]
    admin_membership = memberships[admin.id, earlier.id]
    manual_history = memberships[admin.id, pending.id]
    assert current_membership.is_active and admin_membership.is_active
    assert not historical_membership.is_active and not manual_history.is_active
    assert await session.get(Participant, current_membership.id) is not None
    assert await session.get(ExpeditionAdmin, current_membership.id) is not None
    assert await session.get(ExpeditionAdmin, admin_membership.id) is not None
    assert await session.get(Participant, admin_membership.id) is None
    assert await session.get(Participant, manual_history.id) is not None
    historical_profile = await session.get(Participant, historical_membership.id)
    assert historical_profile is not None
    assert historical_profile.enrolled_at == confirmed_at
    assert user.intake_id == current
    assert user.role == "participant"
    assert admin.role == "admin"


async def test_membership_constraints(session: AsyncSession, make_user: MakeUser) -> None:
    user = await make_user()
    assert user.intake_id is not None
    membership = Membership(user_id=user.id, expedition_id=user.intake_id)
    session.add(membership)
    await session.flush()

    for invalid in (
        Membership(user_id=user.id, expedition_id=user.intake_id),
        Membership(user_id=-1, expedition_id=user.intake_id),
        Membership(user_id=user.id, expedition_id=-1),
        ExpeditionAdmin(membership_id=-1),
        Participant(membership_id=-1),
    ):
        with pytest.raises(IntegrityError):
            async with session.begin_nested():
                session.add(invalid)
                await session.flush()
