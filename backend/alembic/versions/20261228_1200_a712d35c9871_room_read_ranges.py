"""Store independently viewed messages without resetting existing read cursors."""
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision = "a712d35c9871"
down_revision = "f93b3aca2f96"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "room_read_ranges",
        sa.Column("user_id", sa.BigInteger(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("room_id", sa.BigInteger(), sa.ForeignKey("rooms.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("seen", postgresql.INT8MULTIRANGE(), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("room_read_ranges")
