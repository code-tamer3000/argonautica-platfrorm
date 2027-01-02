"""Store scoped room tariffs alongside legacy links during expansion."""

import sqlalchemy as sa

from alembic import op

revision = "7ccb09af8241"
down_revision = "b5bca04e196f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "room_expedition_plans",
        sa.Column("room_id", sa.BigInteger(), primary_key=True),
        sa.Column("plan_id", sa.BigInteger(), primary_key=True),
        sa.Column("expedition_id", sa.BigInteger(), nullable=False),
        sa.ForeignKeyConstraint(
            ("room_id",), ("rooms.id",), ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ("plan_id", "expedition_id"), ("commerce.plans.id", "commerce.plans.expedition_id"),
        ),
    )


def downgrade() -> None:
    op.drop_table("room_expedition_plans")
