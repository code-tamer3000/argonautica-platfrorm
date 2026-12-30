"""Create the remaining target domain tables alongside the public schema (ARG-232)."""

from pathlib import Path

from alembic import op

revision = "c62bb7329da5"
down_revision = "b2c54ef180a7"
branch_labels = None
depends_on = None

DDL_DIRECTORY = Path(__file__).resolve().parents[1] / "sql" / "arg232_domain_tables"
DDL_FILES = (
    "01_identity.sql",
    "02_expeditions.sql",
    "03_commerce.sql",
    "04_tasks.sql",
    "05_journal.sql",
    "06_knowledge.sql",
    "07_communications.sql",
    "08_personal.sql",
    "09_media.sql",
    "10_club.sql",
    "11_platform.sql",
    "12_participation_and_club.sql",
    "13_foreign_keys.sql",
)

# Only relations created by this revision. An external dependency should block a downgrade.
NEW_TABLES = (
    "identity.users",
    "expeditions.expeditions",
    "expeditions.stages",
    "expeditions.expedition_locks",
    "expeditions.calendar_events",
    "expeditions.calendar_event_plans",
    "expeditions.survey_responses",
    "commerce.plans",
    "commerce.intake_applications",
    "tasks.tasks",
    "tasks.task_plans",
    "tasks.task_media",
    "tasks.task_assignments",
    "tasks.task_submissions",
    "tasks.task_submission_media",
    "tasks.task_comments",
    "tasks.task_pairs",
    "tasks.task_pair_members",
    "journal.journal_programs",
    "journal.journal_sections",
    "journal.journal_credits",
    "journal.journal_pardons",
    "knowledge.kb_categories",
    "knowledge.kb_items",
    "knowledge.kb_item_plans",
    "knowledge.kb_item_media",
    "knowledge.kb_comments",
    "knowledge.kb_video_progress",
    "communications.rooms",
    "communications.room_plans",
    "communications.room_members",
    "communications.messages",
    "communications.message_attachments",
    "communications.message_refs",
    "communications.message_reactions",
    "communications.pinned_messages",
    "communications.room_read_ranges",
    "personal.cabin_entries",
    "media.media_assets",
    "media.playlists",
    "media.playlist_tracks",
    "media.stickerpacks",
    "media.stickers",
    "club.torch_settings",
    "club.torch_posts",
    "platform.notifications",
    "platform.push_subscriptions",
    "platform.feedback",
    "platform.faq_items",
    "expeditions.participant_access",
    "expeditions.participant_discipline",
    "expeditions.participant_completion",
    "personal.diaries",
    "journal.journal_entries",
    "club.memberships",
    "club.applications",
    "club.expedition_settings",
)


def upgrade() -> None:
    for filename in DDL_FILES:
        sql = (DDL_DIRECTORY / filename).read_text(encoding="utf-8")
        # A single statement works both with asyncpg and with Alembic's offline SQL.
        op.execute(f"DO $arg232$ BEGIN\n{sql}END;\n$arg232$")


def downgrade() -> None:
    op.execute(
        """
        ALTER TABLE expeditions.participants
            DROP COLUMN welcome_popup_dismissed,
            DROP COLUMN graduated_at,
            DROP COLUMN plan_id,
            DROP COLUMN expedition_id
        """
    )
    op.execute("DROP TABLE " + ", ".join(NEW_TABLES))
    op.drop_constraint(
        "uq_memberships_expedition_scope", "memberships", schema="expeditions", type_="unique"
    )
