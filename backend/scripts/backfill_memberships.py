"""Populate the expansion tables from legacy data and the approved membership map."""

import argparse
import asyncio
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, model_validator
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
    is_navigator: bool = False
    can_view_cabin_entries: bool = False

    @model_validator(mode="after")
    def validate_profile_grants(self) -> Self:
        if self.is_navigator and self.profile != "admin":
            raise ValueError("Navigator requires an admin profile")
        if self.can_view_cabin_entries and self.profile != "participant":
            raise ValueError("Delegated Cabin review requires a participant profile")
        return self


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
    navigators: set[MembershipKey] = set()
    cabin_reviewers: set[MembershipKey] = set()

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
        if entry.is_navigator:
            navigators.add(key)
        if entry.can_view_cabin_entries:
            cabin_reviewers.add(key)
        if entry.profile == "admin":
            admins.add(key)
        else:
            participants.setdefault(key, None)

    keys = sorted(participants.keys() | admins)
    if not keys:
        return 0, 0, 0

    membership_insert = insert(Membership)
    await session.execute(
        membership_insert.on_conflict_do_update(
            constraint="uq_memberships_user_expedition",
            set_={"can_view_cabin_entries": True},
            where=(
                membership_insert.excluded.can_view_cabin_entries.is_(True)
                & Membership.can_view_cabin_entries.is_(False)
            ),
        ),
        [
            {
                "user_id": user_id,
                "expedition_id": expedition_id,
                "is_active": (user_id, expedition_id) in active,
                "can_view_cabin_entries": (user_id, expedition_id) in cabin_reviewers,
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
        admin_insert = insert(ExpeditionAdmin)
        await session.execute(
            admin_insert.on_conflict_do_update(
                index_elements=["membership_id"],
                set_={"is_navigator": True},
                where=(
                    admin_insert.excluded.is_navigator.is_(True)
                    & ExpeditionAdmin.is_navigator.is_(False)
                ),
            ),
            [
                {"membership_id": membership_ids[key], "is_navigator": key in navigators}
                for key in sorted(admins)
            ],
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
