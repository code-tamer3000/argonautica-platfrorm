"""Populate the expansion tables from legacy data and the approved membership map."""

import argparse
import asyncio
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter
from sqlalchemy import func, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import SessionLocal
from app.models.intake_application import STATUS_CONFIRMED, IntakeApplication
from app.models.membership import ExpeditionAdmin, Membership, Participant
from app.models.user import User

type MembershipKey = tuple[int, int]


class ApprovedProfile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    user_id: Annotated[int, Field(gt=0)]
    expedition_id: Annotated[int, Field(gt=0)]
    profile: Literal["participant", "admin"]
    is_active: bool


async def backfill_memberships(
    session: AsyncSession, approved: Sequence[ApprovedProfile]
) -> tuple[int, int, int]:
    """Insert missing targets and return candidate counts within the caller's transaction."""
    current = await session.execute(
        select(User.id, User.intake_id).where(User.role == "participant")
    )
    active: set[MembershipKey] = {
        (user_id, intake_id) for user_id, intake_id in current.tuples() if intake_id is not None
    }
    participants: dict[MembershipKey, datetime | None] = dict.fromkeys(active)
    admins: set[MembershipKey] = set()

    confirmed = await session.execute(
        select(
            IntakeApplication.user_id,
            IntakeApplication.intake_id,
            func.min(IntakeApplication.confirmed_at),
        )
        .where(IntakeApplication.status == STATUS_CONFIRMED)
        .group_by(IntakeApplication.user_id, IntakeApplication.intake_id)
    )
    for user_id, intake_id, enrolled_at in confirmed.tuples():
        if user_id is not None and intake_id is not None:
            participants[user_id, intake_id] = enrolled_at

    for entry in approved:
        key = (entry.user_id, entry.expedition_id)
        if entry.is_active:
            active.add(key)
        if entry.profile == "admin":
            admins.add(key)
        else:
            participants.setdefault(key, None)

    keys = sorted(participants.keys() | admins)
    if not keys:
        return 0, 0, 0

    await session.execute(
        insert(Membership).on_conflict_do_nothing(constraint="uq_memberships_user_expedition"),
        [
            {
                "user_id": user_id,
                "expedition_id": expedition_id,
                "is_active": (user_id, expedition_id) in active,
            }
            for user_id, expedition_id in keys
        ],
    )
    memberships = await session.execute(
        select(Membership.id, Membership.user_id, Membership.expedition_id).where(
            tuple_(Membership.user_id, Membership.expedition_id).in_(keys)
        )
    )
    membership_ids = {
        (user_id, expedition_id): membership_id
        for membership_id, user_id, expedition_id in memberships.tuples()
    }

    if admins:
        await session.execute(
            insert(ExpeditionAdmin).on_conflict_do_nothing(index_elements=["membership_id"]),
            [{"membership_id": membership_ids[key]} for key in sorted(admins)],
        )
    if participants:
        await session.execute(
            insert(Participant).on_conflict_do_nothing(index_elements=["membership_id"]),
            [
                {"membership_id": membership_ids[key], "enrolled_at": participants[key]}
                for key in sorted(participants)
            ],
        )
    return len(keys), len(participants), len(admins)


async def run(manifest: Path) -> None:
    approved = TypeAdapter(list[ApprovedProfile]).validate_json(manifest.read_bytes())
    async with SessionLocal.begin() as session:
        memberships, participants, admins = await backfill_memberships(session, approved)
    print(f"Processed memberships={memberships}, participant profiles={participants}, admins={admins}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True, help="Approved profiles as JSON")
    asyncio.run(run(parser.parse_args().manifest))
