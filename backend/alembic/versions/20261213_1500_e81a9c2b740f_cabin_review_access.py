"""Grant read-only cabin review within a participant's intake."""
import sqlalchemy as sa

from alembic import op

revision = "e81a9c2b740f"
down_revision = "d70e925b531f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("users", sa.Column(
        "can_view_cabin_entries", sa.Boolean(), nullable=False, server_default=sa.false(),
    ))


def downgrade() -> None:
    op.drop_column("users", "can_view_cabin_entries")
