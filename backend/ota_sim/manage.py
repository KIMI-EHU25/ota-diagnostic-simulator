"""Database administration commands for the OTA Diagnostic Simulator.

Usage: ``python -m ota_sim.manage {bootstrap,migrate,seed}``

Every command prints one clear line on success or failure, never prints a password or
connection URL, and exits non-zero on failure.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path
from typing import Any

from sqlalchemy import pool, text
from sqlalchemy.engine import URL, make_url
from sqlalchemy.ext.asyncio import create_async_engine

from ota_sim.diagnostics.policy import load_policy_v1
from ota_sim.simulation.scenarios import ALL_CORE_CASE_VARIANTS, core_case_label, core_config

REPO_ROOT = Path(__file__).resolve().parents[2]
ALEMBIC_INI = REPO_ROOT / "alembic.ini"

ROLE_OWNER = "ota_owner"
ROLE_APP = "ota_app"
ROLE_TECHNICIAN = "ota_technician"
ROLES = (ROLE_OWNER, ROLE_APP, ROLE_TECHNICIAN)

BOOTSTRAP_URL_ENV = "OTA_BOOTSTRAP_DATABASE_URL"
MIGRATION_URL_ENV = "OTA_MIGRATION_DATABASE_URL"
APP_URL_ENV = "OTA_DATABASE_URL"
TECHNICIAN_URL_ENV = "OTA_TECHNICIAN_DATABASE_URL"
URL_ENV_NAMES = (BOOTSTRAP_URL_ENV, MIGRATION_URL_ENV, APP_URL_ENV, TECHNICIAN_URL_ENV)

# Fixed namespace for the deterministic IDs of seeded rows. A second seed must conflict
# instead of creating a second copy, even when several seeds run at the same time.
SEED_NAMESPACE = uuid.uuid5(uuid.NAMESPACE_URL, "https://ota-diagnostic-simulator.invalid/seed")

USAGE = "usage: python -m ota_sim.manage {bootstrap,migrate,seed}"

# Concurrent bootstraps serialize on this session-level advisory lock (released when the
# administrative connection closes), so role and database creation cannot race.
BOOTSTRAP_ADVISORY_LOCK_KEY = 0x4F54415F424F4F54

COMMANDS = ("bootstrap", "migrate", "seed")


class ManageError(RuntimeError):
    """A deterministic, secret-free message for the operator."""


def _quote_ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _quote_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _redact(message: str) -> str:
    """Remove every password and URL supplied by the environment from a message."""

    secrets: list[str] = []
    for env_name in URL_ENV_NAMES:
        raw = os.environ.get(env_name)
        if not raw:
            continue
        secrets.append(raw)
        try:
            parsed = make_url(raw)
        except Exception:
            continue
        if parsed.password:
            secrets.append(parsed.password)
    for secret in sorted({item for item in secrets if item}, key=len, reverse=True):
        message = message.replace(secret, "***")
    return message


def _failure_line(command: str, exc: BaseException) -> str:
    detail = str(exc) if isinstance(exc, ManageError) else f"{type(exc).__name__}: {exc}"
    detail = _redact(" ".join(detail.split()))
    if len(detail) > 300:
        detail = detail[:297] + "..."
    return f"{command} failed: {detail or type(exc).__name__}"


def _required_url(env_name: str) -> URL:
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        raise ManageError(f"{env_name} is not set")
    try:
        url = make_url(raw)
    except Exception:
        raise ManageError(f"{env_name} is not a valid PostgreSQL URL") from None
    if url.drivername != "postgresql+asyncpg":
        raise ManageError(f"{env_name} must use the postgresql+asyncpg:// scheme")
    if not url.username:
        raise ManageError(f"{env_name} must name a role")
    if not url.password:
        raise ManageError(f"{env_name} must include the role password")
    if not url.database:
        raise ManageError(f"{env_name} must name a database")
    return url


def _role_password(url: URL) -> str:
    password = url.password
    if not password:
        raise ManageError("database URL is missing a password")
    return str(password)


def _role_urls() -> tuple[URL, URL, URL, URL]:
    """Return the bootstrap, owner and application URLs and validate their roles."""

    bootstrap = _required_url(BOOTSTRAP_URL_ENV)
    expected = (
        (MIGRATION_URL_ENV, ROLE_OWNER),
        (APP_URL_ENV, ROLE_APP),
        (TECHNICIAN_URL_ENV, ROLE_TECHNICIAN),
    )
    urls: dict[str, URL] = {}
    for env_name, role in expected:
        url = _required_url(env_name)
        if url.username != role:
            raise ManageError(f"{env_name} must use role {role}")
        urls[env_name] = url

    owner = urls[MIGRATION_URL_ENV]
    app = urls[APP_URL_ENV]
    technician = urls[TECHNICIAN_URL_ENV]
    for other in (app, technician):
        if (other.host, other.port, other.database) != (owner.host, owner.port, owner.database):
            raise ManageError(
                "OTA_DATABASE_URL, OTA_TECHNICIAN_DATABASE_URL and "
                "OTA_MIGRATION_DATABASE_URL must target the same database"
            )
    return bootstrap, owner, app, technician


async def _bootstrap() -> str:
    bootstrap_url, owner_url, app_url, tech_url = _role_urls()
    database = owner_url.database
    if not database:
        raise ManageError(f"{MIGRATION_URL_ENV} must name a database")
    role_passwords = {
        ROLE_OWNER: _role_password(owner_url),
        ROLE_APP: _role_password(app_url),
        ROLE_TECHNICIAN: _role_password(tech_url),
    }

    engine = create_async_engine(
        bootstrap_url,
        isolation_level="AUTOCOMMIT",
        poolclass=pool.NullPool,
    )
    try:
        async with engine.connect() as connection:
            await connection.execute(
                text("SELECT pg_advisory_lock(:key)"),
                {"key": BOOTSTRAP_ADVISORY_LOCK_KEY},
            )
            existing = set(
                (await connection.execute(text("SELECT rolname FROM pg_roles"))).scalars()
            )
            for role in ROLES:
                identifier = _quote_ident(role)
                password = _quote_literal(role_passwords[role])
                attributes = (
                    "LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT "
                    f"PASSWORD {password}"
                )
                if role in existing:
                    await connection.execute(text(f"ALTER ROLE {identifier} WITH {attributes}"))
                else:
                    await connection.execute(text(f"CREATE ROLE {identifier} WITH {attributes}"))

            database_exists = bool(
                (
                    await connection.execute(
                        text("SELECT 1 FROM pg_database WHERE datname = :name"),
                        {"name": database},
                    )
                ).scalar()
            )
            quoted_db = _quote_ident(database)
            quoted_owner = _quote_ident(ROLE_OWNER)
            if database_exists:
                await connection.execute(
                    text(f"ALTER DATABASE {quoted_db} OWNER TO {quoted_owner}")
                )
            else:
                await connection.execute(text(f"CREATE DATABASE {quoted_db} OWNER {quoted_owner}"))

            quoted_app = _quote_ident(ROLE_APP)
            quoted_tech = _quote_ident(ROLE_TECHNICIAN)
            await connection.execute(text(f"REVOKE ALL ON DATABASE {quoted_db} FROM PUBLIC"))
            await connection.execute(
                text(f"REVOKE ALL ON DATABASE {quoted_db} FROM {quoted_app}, {quoted_tech}")
            )
            await connection.execute(
                text(
                    f"GRANT CONNECT ON DATABASE {quoted_db} "
                    f"TO {quoted_owner}, {quoted_app}, {quoted_tech}"
                )
            )
    finally:
        await engine.dispose()
    return f"bootstrap: roles {', '.join(ROLES)} and database {database} are ready"


def _seed_rows() -> list[tuple[str, dict[str, Any]]]:
    policy = load_policy_v1()
    rows: list[tuple[str, dict[str, Any]]] = [
        (
            """
            INSERT INTO observed.diagnostic_policies (hash, version, canonical_json)
            VALUES (:hash, :version, :canonical_json)
            ON CONFLICT DO NOTHING
            """,
            {
                "hash": policy.policy_hash,
                "version": policy.version,
                "canonical_json": policy.canonical_json(),
            },
        )
    ]
    for case in ALL_CORE_CASE_VARIANTS:
        config = json.loads(core_config(case).model_dump_json())
        rows.append(
            (
                """
                INSERT INTO private.scenario_presets (id, slug, version, title, config)
                VALUES (:id, :slug, 1, :title, CAST(:config AS jsonb))
                ON CONFLICT DO NOTHING
                """,
                {
                    "id": uuid.uuid5(SEED_NAMESPACE, f"scenario-preset/{case}/1"),
                    "slug": case,
                    "title": core_case_label(case),
                    "config": json.dumps(config),
                },
            )
        )
    rows.append(
        (
            """
            INSERT INTO observed.vehicles
                (id, synthetic_code, profile, last_confirmed_version)
            VALUES (:id, 'SYN-VEH-001', 'synthetic-sedan-lr-v1', 'SYN-1.4.0')
            ON CONFLICT DO NOTHING
            """,
            {"id": uuid.uuid5(SEED_NAMESPACE, "vehicle/SYN-VEH-001")},
        )
    )
    return rows


async def _seed() -> str:
    migration_url = _required_url(MIGRATION_URL_ENV)
    if migration_url.username != ROLE_OWNER:
        raise ManageError(f"{MIGRATION_URL_ENV} must use role {ROLE_OWNER}")
    rows = _seed_rows()
    engine = create_async_engine(migration_url, poolclass=pool.NullPool)
    try:
        async with engine.begin() as connection:
            for statement, parameters in rows:
                await connection.execute(text(statement), parameters)
    finally:
        await engine.dispose()
    return "seed: default policy, five version-1 scenario presets and SYN-VEH-001 are present"


def _migrate() -> str:
    from alembic import command
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    migration_url = _required_url(MIGRATION_URL_ENV)
    if migration_url.username != ROLE_OWNER:
        raise ManageError(f"{MIGRATION_URL_ENV} must use role {ROLE_OWNER}")
    if not ALEMBIC_INI.is_file():
        raise ManageError(f"alembic configuration not found: {ALEMBIC_INI.name}")
    config = Config(str(ALEMBIC_INI))
    config.attributes["migration_url"] = migration_url.render_as_string(hide_password=False)
    command.upgrade(config, "head")
    head = ScriptDirectory.from_config(config).get_current_head()
    return f"migrate: head {head}"


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if arguments in (["-h"], ["--help"]):
        print(USAGE)
        return 0
    if len(arguments) != 1 or arguments[0] not in COMMANDS:
        print(USAGE, file=sys.stderr)
        return 2
    command = arguments[0]
    try:
        if command == "bootstrap":
            line = asyncio.run(_bootstrap())
        elif command == "migrate":
            line = _migrate()
        else:
            line = asyncio.run(_seed())
    except KeyboardInterrupt:
        print(f"{command} interrupted", file=sys.stderr)
        return 130
    except Exception as exc:
        print(_failure_line(command, exc), file=sys.stderr)
        return 1
    print(line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
