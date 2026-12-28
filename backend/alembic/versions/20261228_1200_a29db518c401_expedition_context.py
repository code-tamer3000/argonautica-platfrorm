"""Expedition display names and per-login selection."""
import sqlalchemy as sa

from alembic import op

revision = "a29db518c401"
down_revision = "f93b3aca2f96"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("intakes", sa.Column("name", sa.Text()))
    op.add_column("users", sa.Column("last_expedition_id", sa.BigInteger()))
    op.create_table(
        "expedition_sessions",
        sa.Column("sid", sa.Text(), primary_key=True),
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("intake_id", sa.BigInteger(), sa.ForeignKey("intakes.id", ondelete="SET NULL")),
        sa.Column("revision", sa.Text(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("users", "last_expedition_id")
    op.drop_table("expedition_sessions")
    op.drop_column("intakes", "name")
