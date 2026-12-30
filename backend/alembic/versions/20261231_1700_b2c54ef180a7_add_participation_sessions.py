"""Add the session context for the participation model (ARG-262)."""

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "b2c54ef180a7"
down_revision = "a9d72ce04f31"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "expedition_sessions",
        sa.Column("sid", sa.Text(), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), nullable=False),
        sa.Column("expedition_id", sa.BigInteger(), nullable=True),
        sa.Column("revision", sa.Text(), nullable=False),
        sa.Column("access_snapshot", postgresql.JSONB(), nullable=False),
        sa.ForeignKeyConstraint(["user_id"], ["public.users.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["expedition_id"], ["public.intakes.id"], ondelete="SET NULL"),
        schema="identity",
    )


def downgrade() -> None:
    op.drop_table("expedition_sessions", schema="identity")
