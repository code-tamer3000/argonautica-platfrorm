"""Add expedition memberships and independent profiles (ARG-236)."""

import sqlalchemy as sa

from alembic import op

revision = "e8f1c47a920b"
down_revision = "f4a8d20b6c71"
branch_labels = None
depends_on = None

SCHEMA = "expeditions"


def upgrade() -> None:
    op.create_table(
        "memberships",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("expedition_id", sa.BigInteger(), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.ForeignKeyConstraint(["user_id"], ["public.users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["expedition_id"], ["public.intakes.id"], ondelete="CASCADE"),
        sa.UniqueConstraint("user_id", "expedition_id", name="uq_memberships_user_expedition"),
        schema=SCHEMA,
    )
    op.create_table(
        "admins",
        sa.Column("membership_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.ForeignKeyConstraint(
            ["membership_id"], ["expeditions.memberships.id"], ondelete="CASCADE"
        ),
        schema=SCHEMA,
    )
    op.create_table(
        "participants",
        sa.Column("membership_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.Column("enrolled_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(
            ["membership_id"], ["expeditions.memberships.id"], ondelete="CASCADE"
        ),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_table("participants", schema=SCHEMA)
    op.drop_table("admins", schema=SCHEMA)
    op.drop_table("memberships", schema=SCHEMA)
