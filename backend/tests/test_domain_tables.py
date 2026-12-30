"""Integration checks for the additive domain table migrations."""

from datetime import date

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.domain_catalog import Expedition, ExpeditionPlan
from app.models.membership import Membership, Participant

from .conftest import MakeUser

TARGET_TABLES = {
    "identity": "users platform_admins expedition_sessions",
    "expeditions": (
        "expeditions stages expedition_locks calendar_events calendar_event_plans "
        "survey_responses memberships admins participants participant_access "
        "participant_discipline participant_completion"
    ),
    "commerce": "plans intake_applications",
    "tasks": (
        "tasks task_plans task_media task_assignments task_submissions task_submission_media "
        "task_comments task_pairs task_pair_members"
    ),
    "journal": "journal_programs journal_sections journal_credits journal_pardons journal_entries",
    "knowledge": "kb_categories kb_items kb_item_plans kb_item_media kb_comments kb_video_progress",
    "communications": (
        "rooms room_plans room_members messages message_attachments message_refs "
        "message_reactions pinned_messages room_read_ranges"
    ),
    "personal": "diaries cabin_entries",
    "media": "media_assets playlists playlist_tracks stickerpacks stickers",
    "club": "torch_settings torch_posts memberships applications expedition_settings",
    "platform": "notifications push_subscriptions feedback faq_items",
}


async def test_all_target_tables_and_independent_identity_sequences(session: AsyncSession) -> None:
    expected = {(schema, name) for schema, names in TARGET_TABLES.items() for name in names.split()}
    tables = await session.execute(text("SELECT schemaname, tablename FROM pg_catalog.pg_tables"))
    actual = set(tables.tuples())
    assert expected <= actual
    assert ("public", "users") in actual
    assert ("public", "messages") in actual

    for source, target in (
        ("public.users", "identity.users"),
        ("public.messages", "communications.messages"),
        ("public.intakes", "expeditions.expeditions"),
    ):
        result = await session.execute(
            text(
                "SELECT pg_get_serial_sequence(:source, 'id'), "
                "pg_get_serial_sequence(:target, 'id')"
            ),
            {"source": source, "target": target},
        )
        source_sequence, target_sequence = result.tuples().one()
        assert source_sequence and target_sequence
        assert target_sequence.startswith(f"{target.split('.')[0]}.")
        assert source_sequence != target_sequence


async def test_target_foreign_keys_do_not_reference_legacy_tables(session: AsyncSession) -> None:
    result = await session.execute(
        text("""
            SELECT src_ns.nspname, src.relname, dst.relname
            FROM pg_catalog.pg_constraint AS fk
            JOIN pg_catalog.pg_class AS src ON src.oid = fk.conrelid
            JOIN pg_catalog.pg_namespace AS src_ns ON src_ns.oid = src.relnamespace
            JOIN pg_catalog.pg_class AS dst ON dst.oid = fk.confrelid
            JOIN pg_catalog.pg_namespace AS dst_ns ON dst_ns.oid = dst.relnamespace
            WHERE fk.contype = 'f' AND dst_ns.nspname = 'public'
        """)
    )
    existing_compatibility = {
        ("identity", "platform_admins", "users"),
        ("identity", "expedition_sessions", "users"),
        ("identity", "expedition_sessions", "intakes"),
        ("expeditions", "memberships", "users"),
        ("expeditions", "memberships", "intakes"),
    }
    relevant = {row for row in result.tuples() if row[0] in TARGET_TABLES}
    assert relevant <= existing_compatibility


async def test_plan_and_participant_use_the_same_expedition(
    session: AsyncSession, make_user: MakeUser
) -> None:
    first_user = await make_user()
    assert first_user.intake_id is not None
    first = Expedition(
        id=first_user.intake_id, starts_on=date(2026, 8, 1), ends_on=date(2026, 8, 31)
    )
    second = Expedition(id=-100, starts_on=date(2026, 9, 1), ends_on=date(2026, 9, 30))
    session.add_all([first, second])
    await session.flush()

    local_plan = ExpeditionPlan(name="Player", price=100, expedition_id=first.id)
    foreign_plan = ExpeditionPlan(name="Player", price=100, expedition_id=second.id)
    membership = Membership(user_id=first_user.id, expedition_id=first.id, is_active=True)
    session.add_all([local_plan, foreign_plan, membership])
    await session.flush()
    with pytest.raises(IntegrityError):
        async with session.begin_nested():
            session.add(
                Participant(
                    membership_id=membership.id, expedition_id=first.id, plan_id=foreign_plan.id
                )
            )
            await session.flush()

    session.add(
        Participant(membership_id=membership.id, expedition_id=first.id, plan_id=local_plan.id)
    )
    await session.flush()
    assert await session.scalar(
        select(Participant.plan_id).where(Participant.membership_id == membership.id)
    ) == local_plan.id
