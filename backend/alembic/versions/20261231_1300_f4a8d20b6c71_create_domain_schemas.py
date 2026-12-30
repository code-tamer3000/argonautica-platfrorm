"""Create empty PostgreSQL namespaces for the domain migration (ARG-235)."""

import sqlalchemy as sa

from alembic import op

revision = "f4a8d20b6c71"
down_revision = "b196ca0d7e42"
branch_labels = None
depends_on = None

SCHEMAS = (
    "identity",
    "expeditions",
    "commerce",
    "tasks",
    "journal",
    "knowledge",
    "communications",
    "personal",
    "media",
    "club",
    "platform",
)


def upgrade() -> None:
    for schema in SCHEMAS:
        op.execute(sa.schema.CreateSchema(schema))


def downgrade() -> None:
    for schema in reversed(SCHEMAS):
        op.execute(sa.schema.DropSchema(schema))
