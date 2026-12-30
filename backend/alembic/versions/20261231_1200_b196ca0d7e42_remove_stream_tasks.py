"""Remove stream tasks and their rooms (ARG-196).

Run after the compatibility release is serving all traffic and backups are ready.
Downgrade restores empty tables and the old check, but cannot restore data.
"""

import sqlalchemy as sa

from alembic import op

revision = "b196ca0d7e42"
down_revision = "b83fa276c4de"
branch_labels = None
depends_on = None

STREAM_TABLES = (
    "task_stream_votes",
    "task_stream_options",
    "task_stream_node_members",
    "task_stream_nodes",
    "task_stream_texts",
    "task_streams",
)


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '3s'")
    # Freeze identifiers before dropping the only link from a node to its room.
    op.execute("""
        CREATE TEMP TABLE arg196_tasks ON COMMIT DROP AS
        SELECT id FROM tasks WHERE type = 'stream'
    """)
    op.execute("""
        CREATE TEMP TABLE arg196_rooms ON COMMIT DROP AS
        SELECT DISTINCT room_id AS id FROM task_stream_nodes WHERE room_id IS NOT NULL
    """)
    op.execute("""
        DO $$
        BEGIN
            RAISE NOTICE 'ARG-196 stream tasks (%): %, nodes (%): %, rooms (%): %',
                (SELECT count(*) FROM arg196_tasks),
                (SELECT array_agg(id ORDER BY id) FROM arg196_tasks),
                (SELECT count(*) FROM task_stream_nodes),
                (SELECT array_agg(id ORDER BY id) FROM task_stream_nodes),
                (SELECT count(*) FROM arg196_rooms),
                (SELECT array_agg(id ORDER BY id) FROM arg196_rooms);
        END $$
    """)
    op.execute("""
        CREATE TEMP TABLE arg196_messages ON COMMIT DROP AS
        SELECT id FROM messages WHERE room_id IN (SELECT id FROM arg196_rooms)
    """)
    op.execute("""
        CREATE TEMP TABLE arg196_assignments ON COMMIT DROP AS
        SELECT id FROM task_assignments WHERE task_id IN (SELECT id FROM arg196_tasks)
    """)
    op.execute("""
        CREATE TEMP TABLE arg196_submissions ON COMMIT DROP AS
        SELECT id FROM task_submissions WHERE assignment_id IN (SELECT id FROM arg196_assignments)
    """)
    op.execute("""
        DELETE FROM notifications
        WHERE task_id IN (SELECT id FROM arg196_tasks)
           OR room_id IN (SELECT id FROM arg196_rooms)
           OR message_id IN (SELECT id FROM arg196_messages)
    """)
    op.execute("""
        DELETE FROM calendar_event_plans WHERE calendar_event_id IN (
            SELECT id FROM calendar_events WHERE task_id IN (SELECT id FROM arg196_tasks)
        )
    """)
    op.execute("DELETE FROM calendar_events WHERE task_id IN (SELECT id FROM arg196_tasks)")
    # The legacy room_id FK is still present in the database.
    op.execute(
        "UPDATE calendar_events SET room_id = NULL WHERE room_id IN (SELECT id FROM arg196_rooms)"
    )
    op.execute(
        "UPDATE journal_programs SET chat_room_id = NULL "
        "WHERE chat_room_id IN (SELECT id FROM arg196_rooms)"
    )
    op.execute(
        "UPDATE tasks SET source_task_id = NULL "
        "WHERE source_task_id IN (SELECT id FROM arg196_tasks)"
    )
    op.execute(
        "UPDATE users SET limbo_makeup_task_id = NULL "
        "WHERE limbo_makeup_task_id IN (SELECT id FROM arg196_tasks)"
    )
    # intake_stages.task_id is handled by its ON DELETE SET NULL FK.
    op.execute("""
        UPDATE survey_responses AS survey
        SET required_task_ids = COALESCE((
            SELECT jsonb_agg(item.value ORDER BY item.position)
            FROM jsonb_array_elements(survey.required_task_ids)
                 WITH ORDINALITY AS item(value, position)
            WHERE NOT EXISTS (SELECT 1 FROM arg196_tasks WHERE to_jsonb(id) = item.value)
        ), '[]'::jsonb)
        WHERE EXISTS (
            SELECT 1 FROM arg196_tasks WHERE survey.required_task_ids @> jsonb_build_array(id)
        )
    """)

    op.execute("""
        DELETE FROM message_refs WHERE kind = 'task' AND ref_id IN (SELECT id FROM arg196_tasks)
    """)

    # Delete link rows to shared media. The assets and storage objects can still
    # belong to other messages, tasks or features.
    for table in ("task_comments", "task_submission_media"):
        op.execute(
            f"DELETE FROM {table} WHERE submission_id IN (SELECT id FROM arg196_submissions)"
        )
    op.execute("DELETE FROM task_submissions WHERE id IN (SELECT id FROM arg196_submissions)")
    op.execute("DELETE FROM task_assignments WHERE id IN (SELECT id FROM arg196_assignments)")
    for table in ("task_media", "task_plans"):
        op.execute(f"DELETE FROM {table} WHERE task_id IN (SELECT id FROM arg196_tasks)")

    # A pair should never belong to a stream task, but old FKs did not enforce the type.
    op.execute("""
        UPDATE tasks SET pair_id = NULL WHERE pair_id IN (
            SELECT id FROM task_pairs WHERE task_id IN (SELECT id FROM arg196_tasks)
        )
    """)
    op.execute("""
        DELETE FROM task_pair_members WHERE task_id IN (SELECT id FROM arg196_tasks)
           OR pair_id IN (SELECT id FROM task_pairs WHERE task_id IN (SELECT id FROM arg196_tasks))
    """)
    op.execute("DELETE FROM task_pairs WHERE task_id IN (SELECT id FROM arg196_tasks)")

    for table in ("message_attachments", "message_reactions"):
        op.execute(f"DELETE FROM {table} WHERE message_id IN (SELECT id FROM arg196_messages)")
    op.execute("""
        DELETE FROM pinned_messages WHERE room_id IN (SELECT id FROM arg196_rooms)
           OR message_id IN (SELECT id FROM arg196_messages)
    """)
    op.execute("DELETE FROM room_members WHERE room_id IN (SELECT id FROM arg196_rooms)")
    op.execute("""
        UPDATE room_members SET last_read_message_id = NULL
        WHERE last_read_message_id IN (SELECT id FROM arg196_messages)
    """)
    for column in ("quoted_message_id", "thread_root_id"):
        op.execute(
            f"UPDATE messages SET {column} = NULL "
            f"WHERE {column} IN (SELECT id FROM arg196_messages)"
        )
    op.execute("DELETE FROM messages WHERE id IN (SELECT id FROM arg196_messages)")
    op.execute("DELETE FROM room_plans WHERE room_id IN (SELECT id FROM arg196_rooms)")
    # room_read_ranges and message_refs are removed by their cascading FKs.

    # The compatibility release reads tasks before reading the legacy nodes.
    # Take the exclusive locks in that order before dropping any stream table.
    op.execute("LOCK TABLE tasks, task_stream_nodes IN ACCESS EXCLUSIVE MODE")
    for table in STREAM_TABLES:
        op.drop_table(table)
    op.execute("DELETE FROM rooms WHERE id IN (SELECT id FROM arg196_rooms)")
    op.execute("DELETE FROM tasks WHERE id IN (SELECT id FROM arg196_tasks)")
    op.drop_constraint("task_type_valid", "tasks", type_="check")
    op.create_check_constraint(
        "task_type_valid", "tasks", "type IN ('common', 'individual', 'pair', 'structure')"
    )


def downgrade() -> None:
    op.drop_constraint("task_type_valid", "tasks", type_="check")
    op.create_table(
        "task_stream_texts",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("task_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["task_id"], ["tasks.id"], name=op.f("fk_task_stream_texts_task_id_tasks")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_task_stream_texts_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_task_stream_texts")),
        sa.UniqueConstraint("task_id", "user_id", "version", name="uq_task_stream_text"),
    )
    op.create_table(
        "task_streams",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("task_id", sa.BigInteger(), nullable=False),
        sa.Column("stage", sa.Integer(), server_default="0", nullable=False),
        sa.Column("depth", sa.Integer(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["task_id"], ["tasks.id"], name=op.f("fk_task_streams_task_id_tasks")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_task_streams")),
        sa.UniqueConstraint("task_id", name="uq_task_stream_task"),
    )
    op.create_table(
        "task_stream_nodes",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("task_id", sa.BigInteger(), nullable=False),
        sa.Column("round", sa.Integer(), nullable=False),
        sa.Column("parent_id", sa.BigInteger(), nullable=True),
        sa.Column("side", sa.Text(), nullable=True),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("room_id", sa.BigInteger(), nullable=True),
        sa.Column("phrase", sa.Text(), nullable=True),
        sa.Column("phrase_option_id", sa.BigInteger(), nullable=True),
        sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("approved_by", sa.BigInteger(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "side IN ('left', 'right')",
            name=op.f("ck_task_stream_nodes_task_stream_node_side_valid"),
        ),
        sa.ForeignKeyConstraint(
            ["approved_by"], ["users.id"], name=op.f("fk_task_stream_nodes_approved_by_users")
        ),
        sa.ForeignKeyConstraint(
            ["parent_id"],
            ["task_stream_nodes.id"],
            name=op.f("fk_task_stream_nodes_parent_id_task_stream_nodes"),
        ),
        sa.ForeignKeyConstraint(
            ["room_id"], ["rooms.id"], name=op.f("fk_task_stream_nodes_room_id_rooms")
        ),
        sa.ForeignKeyConstraint(
            ["task_id"], ["tasks.id"], name=op.f("fk_task_stream_nodes_task_id_tasks")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_task_stream_nodes")),
    )
    op.create_index("ix_task_stream_nodes_room", "task_stream_nodes", ["room_id"], unique=False)
    op.create_index("ix_task_stream_nodes_task", "task_stream_nodes", ["task_id"], unique=False)
    op.create_table(
        "task_stream_node_members",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("node_id", sa.BigInteger(), nullable=False),
        sa.Column("task_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ["node_id"],
            ["task_stream_nodes.id"],
            name=op.f("fk_task_stream_node_members_node_id_task_stream_nodes"),
        ),
        sa.ForeignKeyConstraint(
            ["task_id"], ["tasks.id"], name=op.f("fk_task_stream_node_members_task_id_tasks")
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_task_stream_node_members_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_task_stream_node_members")),
        sa.UniqueConstraint("node_id", "user_id", name="uq_task_stream_node_member"),
    )
    op.create_index(
        "ix_task_stream_node_members_user",
        "task_stream_node_members",
        ["task_id", "user_id"],
        unique=False,
    )
    op.create_table(
        "task_stream_options",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("node_id", sa.BigInteger(), nullable=False),
        sa.Column("author_id", sa.BigInteger(), nullable=False),
        sa.Column("text", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["author_id"], ["users.id"], name=op.f("fk_task_stream_options_author_id_users")
        ),
        sa.ForeignKeyConstraint(
            ["node_id"],
            ["task_stream_nodes.id"],
            name=op.f("fk_task_stream_options_node_id_task_stream_nodes"),
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_task_stream_options")),
    )
    op.create_index("ix_task_stream_options_node", "task_stream_options", ["node_id"], unique=False)
    op.create_table(
        "task_stream_votes",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("node_id", sa.BigInteger(), nullable=False),
        sa.Column("option_id", sa.BigInteger(), nullable=False),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["node_id"],
            ["task_stream_nodes.id"],
            name=op.f("fk_task_stream_votes_node_id_task_stream_nodes"),
        ),
        sa.ForeignKeyConstraint(
            ["option_id"],
            ["task_stream_options.id"],
            name=op.f("fk_task_stream_votes_option_id_task_stream_options"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_task_stream_votes_user_id_users")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_task_stream_votes")),
        sa.UniqueConstraint("node_id", "user_id", name="uq_task_stream_vote"),
    )
    op.create_check_constraint(
        "task_type_valid",
        "tasks",
        "type IN ('common', 'individual', 'pair', 'stream', 'structure')",
    )
