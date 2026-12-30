"""Resolve a user's capabilities for one expedition using current assignments."""

from dataclasses import dataclass

from sqlalchemy import ColumnElement, and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.intake import Intake
from app.models.membership import ExpeditionAdmin, Membership, Participant
from app.models.platform_admin import PlatformAdmin


@dataclass(frozen=True, slots=True)
class ExpeditionCapabilities:
    expedition_id: int | None
    membership_id: int | None = None
    is_platform_admin: bool = False
    is_expedition_admin: bool = False
    is_participant: bool = False
    is_navigator: bool = False
    has_cabin_review_grant: bool = False

    @property
    def can_access_expedition(self) -> bool:
        return self.is_platform_admin or self.membership_id is not None

    @property
    def can_administer(self) -> bool:
        return self.is_platform_admin or self.is_expedition_admin

    @property
    def can_review_cabin(self) -> bool:
        return self.can_administer or self.has_cabin_review_grant


def _active_membership(user_id: int) -> ColumnElement[bool]:
    return and_(
        Membership.expedition_id == Intake.id,
        Membership.user_id == user_id,
        Membership.is_active.is_(True),
    )


def _platform_admin(user_id: int) -> ColumnElement[bool]:
    return select(PlatformAdmin.user_id).where(PlatformAdmin.user_id == user_id).exists()


async def list_accessible_expeditions(session: AsyncSession, *, user_id: int) -> list[Intake]:
    membership = select(Membership.id).where(_active_membership(user_id)).exists()
    return list(await session.scalars(
        select(Intake)
        .where(or_(membership, _platform_admin(user_id)))
        .order_by(Intake.starts_on.desc())
    ))


async def get_expedition_capabilities(
    session: AsyncSession, *, user_id: int, expedition_id: int | None
) -> ExpeditionCapabilities:
    """Resolve rights for the object's expedition and the authenticated account."""
    if expedition_id is None:
        return ExpeditionCapabilities(expedition_id)

    result = await session.execute(
        select(
            Membership.id,
            ExpeditionAdmin.membership_id,
            Participant.membership_id,
            ExpeditionAdmin.is_navigator,
            Membership.can_view_cabin_entries,
            _platform_admin(user_id),
        )
        .select_from(Intake)
        .outerjoin(Membership, _active_membership(user_id))
        .outerjoin(ExpeditionAdmin, ExpeditionAdmin.membership_id == Membership.id)
        .outerjoin(Participant, Participant.membership_id == Membership.id)
        .where(Intake.id == expedition_id)
    )
    row = result.tuples().one_or_none()
    if row is None:
        return ExpeditionCapabilities(expedition_id)

    membership_id, admin_id, participant_id, navigator, cabin_review, is_platform_admin = row
    return ExpeditionCapabilities(
        expedition_id=expedition_id,
        membership_id=membership_id,
        is_platform_admin=is_platform_admin,
        is_expedition_admin=admin_id is not None,
        is_participant=participant_id is not None,
        is_navigator=bool(navigator),
        has_cabin_review_grant=participant_id is not None and bool(cabin_review),
    )
