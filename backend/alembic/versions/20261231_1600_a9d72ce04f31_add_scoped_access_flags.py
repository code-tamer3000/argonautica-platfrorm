"""Store the existing navigator and Cabin review grants per expedition (ARG-261)."""

import sqlalchemy as sa

from alembic import op

revision = "a9d72ce04f31"
down_revision = "d7a4b1c6e920"
branch_labels = None
depends_on = None

SCHEMA = "expeditions"


def upgrade() -> None:
    op.add_column(
        "admins",
        sa.Column("is_navigator", sa.Boolean(), nullable=False, server_default=sa.false()),
        schema=SCHEMA,
    )
    op.add_column(
        "memberships",
        sa.Column(
            "can_view_cabin_entries", sa.Boolean(), nullable=False, server_default=sa.false()
        ),
        schema=SCHEMA,
    )


def downgrade() -> None:
    op.drop_column("memberships", "can_view_cabin_entries", schema=SCHEMA)
    op.drop_column("admins", "is_navigator", schema=SCHEMA)
