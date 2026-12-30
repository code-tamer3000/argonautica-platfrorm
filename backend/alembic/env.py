"""Alembic env — async-режим.

URL и метаданные берём из приложения: `settings.database_url` и `Base.metadata`
(после `import app.models`, чтобы все таблицы попали в metadata).
"""
import asyncio
from logging.config import fileConfig
from typing import Any

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

import app.models  # noqa: F401  — наполняет Base.metadata всеми таблицами
from alembic import context
from app.core.config import settings
from app.db.base import Base

config = context.config
# Подставляем URL из окружения (не хранится в alembic.ini).
config.set_main_option("sqlalchemy.url", settings.database_url)

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata
model_schemas = {table.schema for table in target_metadata.tables.values()}
version_table_schema = "public"


def include_name(
    name: str | None,
    type_: str,
    parent_names: dict[str, Any],
) -> bool:
    # Alembic represents the connection's default schema as None.
    if type_ == "schema":
        return name is None or name in model_schemas
    if type_ == "table":
        return parent_names["schema_qualified_table_name"] in target_metadata.tables
    return True


def run_migrations_offline() -> None:
    context.configure(
        url=settings.database_url,
        target_metadata=target_metadata,
        version_table_schema=version_table_schema,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        include_schemas=True,
        include_name=include_name,
        target_metadata=target_metadata,
        version_table_schema=version_table_schema,
        compare_type=True,        # ловить смену типа колонки
        compare_server_default=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_online() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    asyncio.run(run_migrations_online())
