"""Record the first ARG-195 release without changing the user schema.

Staging already recorded this revision when it dropped the observer column.
Keep the revision ID so Alembic can upgrade that database. Environments
applying it for the first time retain the column for the previous release.
"""

revision = "df37a48d2b19"
down_revision = "c73d5b8a1124"
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
