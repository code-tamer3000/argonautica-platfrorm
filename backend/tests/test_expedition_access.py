"""Integration matrix for the expedition capabilities resolver."""

from datetime import date, timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.membership import ExpeditionAdmin, Membership
from app.models.platform_admin import PlatformAdmin
from app.services.expedition_access import ExpeditionCapabilities, get_expedition_capabilities
from scripts.backfill_memberships import ApprovedProfile, backfill_memberships

from .conftest import MakeUser, get_or_create_intake


async def test_capabilities_are_specific_to_the_expedition(
    session: AsyncSession, make_user: MakeUser
) -> None:
    local = await make_user(role="admin", is_navigator=True)
    reviewer = await make_user(can_view_cabin_entries=True)
    platform = await make_user(role="admin")
    legacy_only = await make_user(role="admin", is_navigator=True, can_view_cabin_entries=True)
    first_id = local.intake_id
    assert first_id is not None
    other_start = date.today() - timedelta(days=80)
    other = await get_or_create_intake(session, other_start, other_start + timedelta(days=28))
    future_start = date.today() + timedelta(days=80)
    future = await get_or_create_intake(session, future_start, future_start + timedelta(days=28))

    approved = [
        ApprovedProfile(
            user_id=local.id, expedition_id=first_id, profile="admin", is_active=True
        ),
        ApprovedProfile(
            user_id=local.id, expedition_id=other.id, profile="participant", is_active=True
        ),
        ApprovedProfile(
            user_id=reviewer.id,
            expedition_id=first_id,
            profile="participant",
            is_active=True,
        ),
        ApprovedProfile(
            user_id=reviewer.id,
            expedition_id=other.id,
            profile="participant",
            is_active=True,
        ),
    ]
    await backfill_memberships(session, approved)
    first = await get_expedition_capabilities(session, user_id=local.id, expedition_id=first_id)
    reviewer_first = await get_expedition_capabilities(
        session, user_id=reviewer.id, expedition_id=first_id
    )
    assert first.is_expedition_admin and not first.is_navigator
    assert reviewer_first.is_participant and not reviewer_first.can_review_cabin

    approved[0].is_navigator = True
    approved[2].can_view_cabin_entries = True
    await backfill_memberships(session, approved)
    session.add(PlatformAdmin(user_id=platform.id))
    await session.flush()

    first = await get_expedition_capabilities(session, user_id=local.id, expedition_id=first_id)
    second = await get_expedition_capabilities(session, user_id=local.id, expedition_id=other.id)
    assert first.can_access_expedition and first.can_administer and first.can_review_cabin
    assert first.is_navigator and not first.is_participant and not first.is_platform_admin
    assert second.can_access_expedition and second.is_participant
    assert not second.can_administer and not second.is_navigator and not second.can_review_cabin

    review = await get_expedition_capabilities(session, user_id=reviewer.id, expedition_id=first_id)
    review_other = await get_expedition_capabilities(
        session, user_id=reviewer.id, expedition_id=other.id
    )
    assert review.can_review_cabin and not review.can_administer
    assert not review_other.can_review_cabin

    # A global assignment does not depend on the expedition's dates.
    for expedition_id in (first_id, other.id, future.id):
        capabilities = await get_expedition_capabilities(
            session, user_id=platform.id, expedition_id=expedition_id
        )
        assert capabilities.is_platform_admin and capabilities.can_administer
        assert not capabilities.is_participant and not capabilities.is_navigator

    denied = await get_expedition_capabilities(
        session, user_id=legacy_only.id, expedition_id=first_id
    )
    assert denied == ExpeditionCapabilities(first_id)
    for expedition_id in (None, -1):
        denied = await get_expedition_capabilities(
            session, user_id=platform.id, expedition_id=expedition_id
        )
        assert denied == ExpeditionCapabilities(expedition_id)


async def test_capabilities_follow_revoked_assignments_and_memberships(
    session: AsyncSession, make_user: MakeUser
) -> None:
    user = await make_user(role="admin")
    assert user.intake_id is not None
    membership = Membership(user_id=user.id, expedition_id=user.intake_id, is_active=True)
    session.add(membership)
    await session.flush()
    admin = ExpeditionAdmin(membership_id=membership.id, is_navigator=True)
    platform = PlatformAdmin(user_id=user.id)
    session.add_all([admin, platform])
    await session.flush()

    rights = await get_expedition_capabilities(
        session, user_id=user.id, expedition_id=user.intake_id
    )
    assert rights.is_platform_admin and rights.is_navigator

    await session.delete(platform)
    await session.flush()
    rights = await get_expedition_capabilities(
        session, user_id=user.id, expedition_id=user.intake_id
    )
    assert not rights.is_platform_admin and rights.can_administer

    membership.is_active = False
    await session.flush()
    rights = await get_expedition_capabilities(
        session, user_id=user.id, expedition_id=user.intake_id
    )
    assert rights == ExpeditionCapabilities(user.intake_id)

    membership.is_active = True
    await session.delete(admin)
    await session.flush()
    rights = await get_expedition_capabilities(
        session, user_id=user.id, expedition_id=user.intake_id
    )
    assert rights.can_access_expedition
    assert not rights.can_administer and not rights.is_navigator and not rights.can_review_cabin
