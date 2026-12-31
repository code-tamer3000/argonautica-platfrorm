"""Verify the database layout after CI upgrades the legacy revision."""

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

DOMAIN_SCHEMAS = {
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
}


async def test_domain_schemas_and_public_version_table(session: AsyncSession) -> None:
    schemas = await session.scalars(
        sa.text("SELECT nspname FROM pg_namespace WHERE has_schema_privilege(oid, 'USAGE')")
    )
    assert DOMAIN_SCHEMAS <= set(schemas)

    version_schemas = await session.scalars(
        sa.text("SELECT schemaname FROM pg_tables WHERE tablename = 'alembic_version'")
    )
    assert list(version_schemas) == ["public"]
