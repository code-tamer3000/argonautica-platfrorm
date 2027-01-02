"""One contact policy for the roster, invitations, and first messages."""

from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.domain_catalog import ExpeditionPlan
from app.models.membership import ExpeditionAdmin, Membership, Participant
from app.models.user import User
from app.services.chat_access import ChatAccess
from app.services.visibility import CHEAP_TARIFF_NAME, can_message_admin


@dataclass(frozen=True)
class ChatContact:
    user: User
    is_admin: bool
    is_navigator: bool
    plan_id: int | None
    plan_name: str | None
    price: int | None

    @property
    def sort_group(self) -> int:
        return 2 if self.is_admin else int(self.plan_name == CHEAP_TARIFF_NAME)


async def expedition_contacts(
    session: AsyncSession, expedition_id: int | None,
) -> tuple[dict[int, ChatContact], dict[int, int]]:
    if expedition_id is None:
        return {}, {}
    cache: dict[int, tuple[dict[int, ChatContact], dict[int, int]]] = session.info.setdefault(
        "expedition_contacts", {},
    )
    if expedition_id in cache:
        return cache[expedition_id]
    rows = (await session.execute(
        select(
            User, ExpeditionAdmin.membership_id, ExpeditionAdmin.is_navigator, Participant.plan_id,
            ExpeditionPlan.name, ExpeditionPlan.price,
        )
        .join(Membership, Membership.user_id == User.id)
        .outerjoin(ExpeditionAdmin, ExpeditionAdmin.membership_id == Membership.id)
        .outerjoin(Participant, Participant.membership_id == Membership.id)
        .outerjoin(ExpeditionPlan, ExpeditionPlan.id == Participant.plan_id)
        .where(Membership.expedition_id == expedition_id, Membership.is_active.is_(True))
        .where(
            Participant.membership_id.is_not(None) | ExpeditionAdmin.membership_id.is_not(None)
        )
    )).tuples()
    contacts = {
        user.id: ChatContact(user, admin_id is not None, bool(navigator), plan_id, name, price)
        for user, admin_id, navigator, plan_id, name, price in rows
    }
    plans = {
        (contact.price, contact.plan_id) for contact in contacts.values()
        if contact.price is not None and contact.plan_id is not None
    }
    ranks = {plan_id: rank for rank, (_, plan_id) in enumerate(sorted(plans), start=1)}
    cache[expedition_id] = (contacts, ranks)
    return contacts, ranks


def can_contact(access: ChatAccess, peer: ChatContact, ranks: dict[int, int]) -> bool:
    if access.can_administer:
        return True
    if not access.capabilities.is_participant:
        return False
    if peer.is_navigator:
        return True
    viewer_rank = ranks.get(access.plan_id, 0) if access.plan_id is not None else 0
    if peer.is_admin:
        return can_message_admin(viewer_rank, ranks)
    peer_rank = ranks.get(peer.plan_id, 0) if peer.plan_id is not None else 0
    return peer_rank <= viewer_rank
