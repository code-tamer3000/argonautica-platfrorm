"""Select participation and guard writes against stale session context."""

from dataclasses import asdict, dataclass
from uuid import uuid4

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.intake import ExpeditionSession
from app.models.participation_session import ParticipationSession
from app.models.user import User
from app.services.expedition_access import ExpeditionCapabilities, get_expedition_capabilities


@dataclass(frozen=True, slots=True)
class ParticipationContext:
    revision: str
    capabilities: ExpeditionCapabilities


def _stale_context() -> HTTPException:
    return HTTPException(status.HTTP_409_CONFLICT, "Expedition context changed. Reload it first.")


async def _locked_session(
    session: AsyncSession, user_id: int, sid: str, *, shared: bool = False
) -> ParticipationSession | None:
    if not sid:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "A session ID is required.")
    return await session.scalar(
        select(ParticipationSession)
        .where(ParticipationSession.sid == sid, ParticipationSession.user_id == user_id)
        .with_for_update(read=shared)
        .execution_options(populate_existing=True)
    )


async def _current_capabilities(
    session: AsyncSession, row: ParticipationSession
) -> ExpeditionCapabilities:
    capabilities = await get_expedition_capabilities(
        session, user_id=row.user_id, expedition_id=row.expedition_id
    )
    return capabilities if capabilities.can_access_expedition else ExpeditionCapabilities(None)


async def _initial_capabilities(
    session: AsyncSession, user: User, sid: str
) -> ExpeditionCapabilities:
    result = await session.execute(
        select(ExpeditionSession.user_id, ExpeditionSession.intake_id).where(
            ExpeditionSession.sid == sid
        )
    )
    legacy = result.tuples().one_or_none()
    if legacy is not None and legacy[0] != user.id:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session unavailable.")
    old_choice = legacy[1] if legacy is not None else None
    for expedition_id in dict.fromkeys((old_choice, user.last_expedition_id, user.intake_id)):
        if expedition_id is None or expedition_id <= 0:
            continue
        capabilities = await get_expedition_capabilities(
            session, user_id=user.id, expedition_id=expedition_id
        )
        if capabilities.can_access_expedition:
            return capabilities
    return ExpeditionCapabilities(None)


def _apply_context(
    row: ParticipationSession, capabilities: ExpeditionCapabilities
) -> ParticipationContext:
    snapshot = asdict(capabilities)
    if row.access_snapshot != snapshot:
        row.expedition_id = capabilities.expedition_id
        row.access_snapshot = snapshot
        row.revision = str(uuid4())
    return ParticipationContext(row.revision, capabilities)


async def get_participation_context(
    session: AsyncSession, *, user: User, sid: str
) -> ParticipationContext:
    row = await _locked_session(session, user.id, sid)
    if row is None:
        initial = await _initial_capabilities(session, user, sid)
        await session.execute(
            insert(ParticipationSession)
            .values(
                sid=sid,
                user_id=user.id,
                expedition_id=initial.expedition_id,
                revision=str(uuid4()),
                access_snapshot=asdict(initial),
            )
            .on_conflict_do_nothing(index_elements=["sid"])
        )
        row = await _locked_session(session, user.id, sid)
        if row is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session unavailable.")

    context = _apply_context(row, await _current_capabilities(session, row))
    await session.flush()
    return context


async def sync_legacy_participation(
    session: AsyncSession, *, user: User, sid: str, expedition_id: int | None
) -> str | None:
    """Keep the legacy admin filters and stale-write guard aligned with a concrete choice."""
    if user.role != "admin" or expedition_id is None:
        return None

    # Lock the new participation row before the legacy row. Legacy writers take
    # their session lock before writing the user preference.
    await session.execute(
        insert(ExpeditionSession)
        .values(sid=sid, user_id=user.id, intake_id=expedition_id, revision=str(uuid4()))
        .on_conflict_do_nothing(index_elements=["sid"])
    )
    row = await session.scalar(
        select(ExpeditionSession)
        .where(ExpeditionSession.sid == sid, ExpeditionSession.user_id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Session unavailable.")
    if row.intake_id != expedition_id:
        row.intake_id = expedition_id
        row.revision = str(uuid4())
    return row.revision


async def switch_participation(
    session: AsyncSession,
    *,
    user: User,
    sid: str,
    expected_revision: str | None,
    expedition_id: int,
) -> ParticipationContext:
    row = await _locked_session(session, user.id, sid)
    if row is None or row.revision != expected_revision:
        raise _stale_context()
    if row.access_snapshot != asdict(await _current_capabilities(session, row)):
        raise _stale_context()

    target = await get_expedition_capabilities(
        session, user_id=user.id, expedition_id=expedition_id
    )
    if not target.can_access_expedition:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Expedition unavailable.")
    context = _apply_context(row, target)
    await sync_legacy_participation(session, user=user, sid=sid, expedition_id=expedition_id)
    user.last_expedition_id = expedition_id
    await session.flush()
    return context


async def require_participation_context(
    session: AsyncSession,
    *,
    user_id: int,
    sid: str,
    expected_revision: str | None,
    expedition_id: int,
) -> ExpeditionCapabilities:
    """Hold a shared lock through a scoped write; callers check its specific capability."""
    row = await _locked_session(session, user_id, sid, shared=True)
    if row is None or row.revision != expected_revision:
        raise _stale_context()
    if row.expedition_id != expedition_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Expedition unavailable.")

    current = await _current_capabilities(session, row)
    if not current.can_access_expedition:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "Expedition unavailable.")
    if row.access_snapshot != asdict(current):
        raise _stale_context()
    return current


async def verify_participation_revision(
    session: AsyncSession, *, user_id: int, sid: str, expected_revision: str | None,
) -> ExpeditionCapabilities:
    """Verify a selected session, including sessions with no expedition selected."""
    row = await _locked_session(session, user_id, sid, shared=True)
    if row is None or row.revision != expected_revision:
        raise _stale_context()
    current = await _current_capabilities(session, row)
    if row.access_snapshot != asdict(current):
        raise _stale_context()
    return current
