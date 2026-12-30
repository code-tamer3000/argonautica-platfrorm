"""Integration coverage for participation context and revision checks."""

from datetime import date, timedelta
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.intake import ExpeditionSession
from app.models.membership import ExpeditionAdmin, Membership, Participant
from app.services.participation_session import (
    get_participation_context,
    require_participation_context,
    switch_participation,
)

from .conftest import MakeUser, get_or_create_intake


async def test_switch_keeps_other_sessions_and_rejects_stale_requests(
    session: AsyncSession, make_user: MakeUser
) -> None:
    user = await make_user()
    other_user = await make_user()
    first_id = user.intake_id
    assert first_id is not None
    other_start = date.today() - timedelta(days=120)
    second = await get_or_create_intake(session, other_start, other_start + timedelta(days=28))
    unrelated_start = other_start - timedelta(days=120)
    unrelated = await get_or_create_intake(
        session, unrelated_start, unrelated_start + timedelta(days=28)
    )
    sid = str(uuid4())
    independent_sid = str(uuid4())
    old_revision = str(uuid4())
    session.add_all(
        [
            Membership(user_id=user.id, expedition_id=first_id, is_active=True),
            Membership(user_id=user.id, expedition_id=second.id, is_active=True),
            ExpeditionSession(sid=sid, user_id=user.id, intake_id=first_id, revision=old_revision),
        ]
    )
    user.last_expedition_id = first_id
    await session.flush()

    with pytest.raises(HTTPException) as stolen_legacy_sid:
        await get_participation_context(session, user=other_user, sid=sid)
    assert stolen_legacy_sid.value.status_code == 401

    first = await get_participation_context(session, user=user, sid=sid)
    independent = await get_participation_context(session, user=user, sid=independent_sid)
    assert first.capabilities.expedition_id == first_id
    assert first.revision != old_revision
    assert independent.capabilities.expedition_id == first_id

    switched = await switch_participation(
        session, user=user, sid=sid, expected_revision=first.revision, expedition_id=second.id
    )
    assert switched.capabilities.expedition_id == second.id
    assert switched.revision != first.revision
    assert user.last_expedition_id == second.id
    assert await get_participation_context(session, user=user, sid=independent_sid) == independent

    legacy = await session.get(ExpeditionSession, sid)
    assert legacy is not None
    assert legacy.intake_id == first_id and legacy.revision == old_revision

    with pytest.raises(HTTPException) as stale_switch:
        await switch_participation(
            session, user=user, sid=sid, expected_revision=first.revision, expedition_id=first_id
        )
    assert stale_switch.value.status_code == 409

    with pytest.raises(HTTPException) as stale_write:
        await require_participation_context(
            session, user_id=user.id, sid=sid, expected_revision=first.revision,
            expedition_id=first_id,
        )
    assert stale_write.value.status_code == 409

    with pytest.raises(HTTPException) as foreign_object:
        await require_participation_context(
            session, user_id=user.id, sid=sid, expected_revision=switched.revision,
            expedition_id=first_id,
        )
    assert foreign_object.value.status_code == 403

    with pytest.raises(HTTPException) as denied_switch:
        await switch_participation(
            session, user=user, sid=sid, expected_revision=switched.revision,
            expedition_id=unrelated.id,
        )
    assert denied_switch.value.status_code == 403
    assert await get_participation_context(session, user=user, sid=sid) == switched

    with pytest.raises(HTTPException) as stolen_new_sid:
        await get_participation_context(session, user=other_user, sid=sid)
    assert stolen_new_sid.value.status_code == 401


async def test_context_rechecks_rights_and_clears_an_inaccessible_selection(
    session: AsyncSession, make_user: MakeUser
) -> None:
    user = await make_user(role="admin")
    expedition_id = user.intake_id
    assert expedition_id is not None
    membership = Membership(user_id=user.id, expedition_id=expedition_id, is_active=True)
    session.add(membership)
    await session.flush()
    admin = ExpeditionAdmin(membership_id=membership.id)
    session.add_all([admin, Participant(membership_id=membership.id)])
    user.last_expedition_id = expedition_id
    await session.flush()

    sid = str(uuid4())
    initial = await get_participation_context(session, user=user, sid=sid)
    assert initial.capabilities.can_administer

    await session.delete(admin)
    await session.flush()
    with pytest.raises(HTTPException) as changed_rights:
        await require_participation_context(
            session, user_id=user.id, sid=sid, expected_revision=initial.revision,
            expedition_id=expedition_id,
        )
    assert changed_rights.value.status_code == 409

    refreshed = await get_participation_context(session, user=user, sid=sid)
    assert refreshed.revision != initial.revision
    assert refreshed.capabilities.is_participant and not refreshed.capabilities.can_administer
    assert await require_participation_context(
        session, user_id=user.id, sid=sid, expected_revision=refreshed.revision,
        expedition_id=expedition_id,
    ) == refreshed.capabilities

    membership.is_active = False
    await session.flush()
    with pytest.raises(HTTPException) as revoked:
        await require_participation_context(
            session, user_id=user.id, sid=sid, expected_revision=refreshed.revision,
            expedition_id=expedition_id,
        )
    assert revoked.value.status_code == 403
    cleared = await get_participation_context(session, user=user, sid=sid)
    assert cleared.revision != refreshed.revision
    assert cleared.capabilities.expedition_id is None
    assert user.last_expedition_id == expedition_id
    new_context = await get_participation_context(session, user=user, sid=str(uuid4()))
    assert new_context.capabilities.expedition_id is None
