"""Membership-backed policy for communications during the legacy table expansion."""

from dataclasses import dataclass
from datetime import datetime

from fastapi import HTTPException
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.domain_catalog import ExpeditionPlan
from app.models.membership import Participant
from app.models.room import Room, RoomExpeditionPlan, RoomMember, RoomPlan
from app.models.user import User
from app.services.expedition_access import ExpeditionCapabilities
from app.services.participation_session import verify_participation_revision
from app.services.visibility import CHEAP_TARIFF_NAME


@dataclass(frozen=True)
class ChatAccess:
    capabilities: ExpeditionCapabilities
    plan_id: int | None
    graduated_at: datetime | None
    cheap_tariff: bool
    can_create_groups: bool

    @property
    def expedition_id(self) -> int | None:
        return self.capabilities.expedition_id

    @property
    def can_administer(self) -> bool:
        return self.capabilities.can_administer


async def chat_access(session: AsyncSession, user: User) -> ChatAccess | None:
    credentials = session.info.get("chat_credentials")
    if credentials is None:
        return None
    cached = session.info.get("chat_access")
    if isinstance(cached, ChatAccess):
        return cached
    sid, revision = credentials
    if not sid:
        raise HTTPException(401, "Session unavailable.")
    capabilities = await verify_participation_revision(
        session, user_id=user.id, sid=sid, expected_revision=revision,
    )
    access = await load_chat_access(session, user, capabilities)
    session.info["chat_access"] = access
    return access


async def load_chat_access(
    session: AsyncSession, user: User, capabilities: ExpeditionCapabilities,
) -> ChatAccess:
    profile, plan_name = (await session.execute(
        select(Participant, ExpeditionPlan.name)
        .outerjoin(ExpeditionPlan, ExpeditionPlan.id == Participant.plan_id)
        .where(Participant.membership_id == capabilities.membership_id)
    )).one_or_none() or (None, None)
    can_create_groups = capabilities.can_administer
    if profile is not None and not can_create_groups:
        scoped_grant = await session.scalar(text("""
            SELECT can_create_groups FROM expeditions.participant_access
            WHERE participant_id = :membership_id
        """), {"membership_id": profile.membership_id})
        can_create_groups = (
            bool(scoped_grant) if scoped_grant is not None
            else user.can_create_groups if capabilities.expedition_id == user.intake_id
            else True
        )
    return ChatAccess(
        capabilities, profile.plan_id if profile else None,
        profile.graduated_at if profile else None, plan_name == CHEAP_TARIFF_NAME,
        can_create_groups,
    )


def assert_room_scope(room: Room, access: ChatAccess) -> None:
    if (
        room.type != "dm" and not room.torch_scope and not room.is_personal
        and room.intake_id is not None and room.intake_id != access.expedition_id
    ):
        raise HTTPException(404, "Room not found")


async def room_admin(session: AsyncSession, room: Room, user: User) -> bool:
    access = await chat_access(session, user)
    if access is None or room.is_personal:
        return user.role == "admin"
    assert_room_scope(room, access)
    if room.type == "dm" or (room.intake_id is None and not room.torch_scope):
        return access.capabilities.is_platform_admin
    return access.can_administer


async def room_tariffs(
    session: AsyncSession, room_id: int, expedition_id: int | None,
) -> tuple[bool, list[int]]:
    scoped = list(await session.scalars(
        select(RoomExpeditionPlan.plan_id).where(
            RoomExpeditionPlan.room_id == room_id,
            RoomExpeditionPlan.expedition_id == expedition_id,
        )
    ))
    if scoped:
        return True, scoped
    if await session.scalar(select(RoomExpeditionPlan.room_id).where(
        RoomExpeditionPlan.room_id == room_id
    ).limit(1)):
        return True, []
    legacy = list(await session.scalars(
        select(RoomPlan.plan_id).where(RoomPlan.room_id == room_id)
    ))
    if not legacy or expedition_id is None:
        return bool(legacy), []
    mapped = list(await session.scalars(
        select(ExpeditionPlan.id).where(
            ExpeditionPlan.expedition_id == expedition_id,
            ExpeditionPlan.legacy_plan_id.in_(legacy),
        )
    ))
    return True, mapped


async def assert_scoped_room_access(
    session: AsyncSession, room: Room, membership: RoomMember | None, access: ChatAccess,
) -> None:
    assert_room_scope(room, access)
    if room.type == "channel":
        can_manage = room.intake_id is not None or access.capabilities.is_platform_admin
        if access.can_administer and can_manage:
            return
        restricted, plans = await room_tariffs(session, room.id, access.expedition_id)
        if not restricted or access.plan_id in plans:
            return
    elif membership is not None or (room.is_torch and access.can_administer):
        return
    raise HTTPException(403, "Not a member of this room")


async def replace_scoped_room_tariffs(
    session: AsyncSession, room: Room, plan_ids: list[int],
) -> None:
    plans = list(await session.scalars(
        select(ExpeditionPlan).where(
            ExpeditionPlan.id.in_(plan_ids), ExpeditionPlan.expedition_id == room.intake_id,
        )
    ))
    if {plan.id for plan in plans} != set(plan_ids):
        raise HTTPException(404, "Plan not found in this expedition")
    await session.execute(select(Room.id).where(Room.id == room.id).with_for_update())
    await session.execute(delete(RoomExpeditionPlan).where(RoomExpeditionPlan.room_id == room.id))
    await session.execute(delete(RoomPlan).where(RoomPlan.room_id == room.id))
    session.add_all(
        RoomExpeditionPlan(room_id=room.id, plan_id=plan.id, expedition_id=plan.expedition_id)
        for plan in plans
    )
    session.add_all(
        RoomPlan(room_id=room.id, plan_id=plan_id)
        for plan_id in {plan.legacy_plan_id for plan in plans if plan.legacy_plan_id is not None}
    )
