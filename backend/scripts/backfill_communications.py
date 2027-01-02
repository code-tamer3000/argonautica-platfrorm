"""Copy chat history after identity, media, and expedition plans have been loaded."""
import asyncio

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.session import SessionLocal

# Explicit projections preserve IDs and the entire history, including deleted messages.
# These relations have the same columns in both schemas.
HISTORY = {
    "messages": (
        "id, room_id, sender_id, content, thread_root_id, sticker_id, reply_count, "
        "last_reply_at, created_at, edited_at, deleted_at, forwarded_from_sender_id, "
        "quoted_message_id, playlist_id, client_id"
    ),
    "room_members": "room_id, user_id, role_in_room, joined_at, last_read_message_id, is_muted",
    "message_attachments": "message_id, media_asset_id",
    "message_refs": 'message_id, kind, ref_id, "position"',
    "message_reactions": "message_id, user_id, created_at",
    "pinned_messages": "room_id, message_id, pinned_by, pinned_at",
    "room_read_ranges": "user_id, room_id, seen",
}

ROOM_FIELDS = (
    "id, type, name, avatar_url, dm_key, created_by, created_at, is_personal, "
    "is_news, avatar_media_id, dm_unlocked_by_admin, is_readonly, is_torch, "
    "torch_scope, torch_autojoin, prompt_text, pin_order"
)


async def _copy_and_check(
    session: AsyncSession, table: str, columns: str, source: str
) -> int:
    await session.execute(text(f"""
        INSERT INTO communications.{table} ({columns}) {source}
        ON CONFLICT DO NOTHING
    """))
    mismatches = await session.scalar(text(f"""
        WITH source AS ({source}), target AS (SELECT {columns} FROM communications.{table})
        SELECT EXISTS (TABLE source EXCEPT TABLE target)
            OR EXISTS (TABLE target EXCEPT TABLE source)
    """))
    if mismatches:
        raise RuntimeError(f"Communications transfer disagrees with source: {table}")
    return int(await session.scalar(text(f"SELECT count(*) FROM ({source}) AS source")))


async def backfill_communications(session: AsyncSession) -> dict[str, int]:
    """Run with writers frozen in the migration transaction; abort on unresolved history."""
    await session.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    counts = {
        "rooms": await _copy_and_check(
            session, "rooms", f"{ROOM_FIELDS}, expedition_id",
            f"SELECT {ROOM_FIELDS}, intake_id FROM public.rooms",
        )
    }
    missing_plan_scope = await session.scalar(text("""
        SELECT EXISTS (
            SELECT 1 FROM public.room_plans AS link
            JOIN public.rooms AS room ON room.id = link.room_id
            LEFT JOIN commerce.plans AS plan
                ON plan.legacy_plan_id = link.plan_id AND plan.expedition_id = room.intake_id
            WHERE plan.id IS NULL
        )
    """))
    if missing_plan_scope:
        raise RuntimeError("Resolve legacy room tariff links without a matching expedition plan")
    counts["room_plans"] = await _copy_and_check(
        session, "room_plans", "room_id, plan_id, expedition_id", """
        SELECT link.room_id, plan.id, plan.expedition_id
        FROM public.room_plans AS link
        JOIN public.rooms AS room ON room.id = link.room_id
        JOIN commerce.plans AS plan
            ON plan.legacy_plan_id = link.plan_id AND plan.expedition_id = room.intake_id
        UNION
        SELECT room_id, plan_id, expedition_id FROM public.room_expedition_plans
        """,
    )
    for table, columns in HISTORY.items():
        counts[table] = await _copy_and_check(
            session, table, columns, f"SELECT {columns} FROM public.{table}",
        )
    for table in ("rooms", "messages"):
        await session.execute(text(f"""
            SELECT setval(
                'communications.{table}_id_seq',
                GREATEST(
                    (SELECT max(id) FROM communications.{table}),
                    (SELECT last_value FROM communications.{table}_id_seq),
                    pg_sequence_last_value(pg_get_serial_sequence('public.{table}', 'id')::regclass)
                )
            )
        """))
    return counts


async def main() -> None:
    async with SessionLocal.begin() as session:
        counts = await backfill_communications(session)
    print(counts)


if __name__ == "__main__":
    asyncio.run(main())
