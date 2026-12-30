"""Database checks for independent global admin assignments."""

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.membership import ExpeditionAdmin, Membership
from app.models.platform_admin import PlatformAdmin
from scripts.backfill_platform_admins import backfill_platform_admins

from .conftest import MakeUser


async def test_backfill_is_idempotent_and_independent(
    session: AsyncSession, make_user: MakeUser
) -> None:
    first = await make_user(role="admin")
    second = await make_user()
    local = await make_user(role="admin")
    assert first.intake_id is not None
    local_membership = Membership(
        user_id=first.id, expedition_id=first.intake_id, is_active=True
    )
    session.add(local_membership)
    await session.flush()
    session.add(ExpeditionAdmin(membership_id=local_membership.id))

    await backfill_platform_admins(session, [first.id, second.id, first.id])
    await backfill_platform_admins(session, [second.id, first.id])

    relevant_ids = (first.id, second.id, local.id)
    scoped = select(PlatformAdmin.user_id).where(PlatformAdmin.user_id.in_(relevant_ids))
    assert set(await session.scalars(scoped)) == {first.id, second.id}

    memberships = await session.scalars(
        select(Membership.id).where(Membership.user_id.in_(relevant_ids))
    )
    assert list(memberships) == [local_membership.id]
    assert second.role == "participant"

    assignment = await session.get(PlatformAdmin, first.id)
    assert assignment is not None
    await session.delete(assignment)
    await session.flush()
    assert set(await session.scalars(scoped)) == {second.id}
    assert await session.get(ExpeditionAdmin, local_membership.id) is not None


async def test_platform_admin_requires_an_existing_user(
    session: AsyncSession, make_user: MakeUser
) -> None:
    user = await make_user()
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            await backfill_platform_admins(session, [user.id, 2**63 - 1])

    assert await session.get(PlatformAdmin, user.id) is None
