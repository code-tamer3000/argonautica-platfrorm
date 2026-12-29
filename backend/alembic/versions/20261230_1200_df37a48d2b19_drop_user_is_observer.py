"""Drop the unused observer flag after all processes run the ARG-195 cleanup."""

import sqlalchemy as sa

from alembic import op

revision = "df37a48d2b19"
down_revision = "c73d5b8a1124"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.drop_column("users", "is_observer")


def downgrade() -> None:
    op.add_column(
        "users",
        sa.Column("is_observer", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
