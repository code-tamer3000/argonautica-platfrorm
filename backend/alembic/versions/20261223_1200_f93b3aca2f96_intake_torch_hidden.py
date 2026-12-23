"""Allow hiding the Grotto for an intake."""
import sqlalchemy as sa

from alembic import op

revision = "f93b3aca2f96"
down_revision = "e81a9c2b740f"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("intakes", sa.Column(
        "torch_hidden", sa.Boolean(), nullable=False, server_default=sa.false(),
    ))


def downgrade() -> None:
    op.drop_column("intakes", "torch_hidden")
