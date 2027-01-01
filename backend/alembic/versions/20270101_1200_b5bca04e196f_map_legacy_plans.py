"""Map a legacy tariff to its copy in each expedition (ARG-267)."""

import sqlalchemy as sa

from alembic import op

revision = "b5bca04e196f"
down_revision = "c62bb7329da5"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("plans", sa.Column("legacy_plan_id", sa.BigInteger()), schema="commerce")
    op.create_unique_constraint(
        "uq_plans_expedition_legacy_plan",
        "plans",
        ["expedition_id", "legacy_plan_id"],
        schema="commerce",
    )


def downgrade() -> None:
    op.drop_constraint(
        "uq_plans_expedition_legacy_plan", "plans", schema="commerce", type_="unique"
    )
    op.drop_column("plans", "legacy_plan_id", schema="commerce")
