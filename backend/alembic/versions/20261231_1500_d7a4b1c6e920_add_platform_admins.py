"""Add global administrative assignments (ARG-260)."""

import sqlalchemy as sa

from alembic import op

revision = "d7a4b1c6e920"
down_revision = "e8f1c47a920b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "platform_admins",
        sa.Column("user_id", sa.BigInteger(), primary_key=True, autoincrement=False),
        sa.ForeignKeyConstraint(["user_id"], ["public.users.id"], ondelete="CASCADE"),
        schema="identity",
    )


def downgrade() -> None:
    op.drop_table("platform_admins", schema="identity")
