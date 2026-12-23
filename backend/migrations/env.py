"""Alembic environment for the first OTA simulator schema revision."""

from __future__ import annotations

import asyncio
import os
import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context
from sqlalchemy import pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = None

# Concurrent `manage migrate` invocations serialize on this session-level advisory lock.
# Without it two migrations can race on CREATE SCHEMA / Alembic's version bookkeeping.
MIGRATION_ADVISORY_LOCK_KEY = 0x4F54415F4D494752


def _migration_url() -> str:
    url = config.attributes.get("migration_url") or os.environ.get("OTA_MIGRATION_DATABASE_URL")
    if not url:
        raise RuntimeError("OTA_MIGRATION_DATABASE_URL is not set")
    return str(url)


def run_migrations_offline() -> None:
    context.configure(
        url=_migration_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table="alembic_version",
        version_table_schema="runner",
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    # Alembic writes its version row before or during the first revision. The table lives
    # in `runner`, so that schema must exist before the version bookkeeping starts.
    connection.execute(text("CREATE SCHEMA IF NOT EXISTS runner"))
    connection.commit()
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        version_table="alembic_version",
        version_table_schema="runner",
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    engine = create_async_engine(_migration_url(), poolclass=pool.NullPool)
    try:
        async with engine.connect() as connection:
            # A session-level lock survives the commits inside Alembic. Closing this
            # NullPool connection releases it, including on failure.
            await connection.execute(
                text("SELECT pg_advisory_lock(:key)"),
                {"key": MIGRATION_ADVISORY_LOCK_KEY},
            )
            await connection.run_sync(do_run_migrations)
    finally:
        await engine.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
