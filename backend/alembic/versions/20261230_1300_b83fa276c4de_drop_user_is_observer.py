"""Drop the unused observer flag after the first ARG-195 release."""

import sqlalchemy as sa

from alembic import op

revision = "b83fa276c4de"
down_revision = "df37a48d2b19"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Staging already dropped the column under df37a48d2b19.
    op.execute("ALTER TABLE users DROP COLUMN IF EXISTS is_observer")


def downgrade() -> None:
    op.add_column(
        "users",
        sa.Column("is_observer", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
