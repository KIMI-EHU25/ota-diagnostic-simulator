"""A function created later in any schema is closed to PUBLIC, the app and technician.

PostgreSQL ignores a per-schema revoke of the default EXECUTE right: PUBLIC's function
right is a database-wide default. The new revision changes that global default for
functions created by ``ota_owner``; these tests create a real function in every schema,
including ``public``, and also cover the upgrade from ``0001_initial`` with data.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import uuid

import asyncpg
import pytest

from . import support
from .support import DatabaseUrls, connected

pytestmark = pytest.mark.integration

SCHEMAS = ("private", "runner", "observed", "technician", "public")
HEAD = "0005_comparisons"


def _run(coroutine):
    return asyncio.run(coroutine)


def _alembic(urls: DatabaseUrls, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *arguments],
        cwd=support.REPO_ROOT,
        env=support.manage_env(urls),
        capture_output=True,
        text=True,
        timeout=120,
    )


async def _version(urls: DatabaseUrls) -> str:
    async with connected(urls.owner_dsn) as connection:
        return str(await connection.fetchval("SELECT version_num FROM runner.alembic_version"))


async def _ownership_epoch(urls: DatabaseUrls) -> int:
    async with connected(urls.owner_dsn) as connection:
        return int(await connection.fetchval("SELECT epoch FROM runner.runner_ownership"))


async def _create_function(urls: DatabaseUrls, schema: str, name: str) -> None:
    async with connected(urls.owner_dsn) as connection:
        await connection.execute(
            f"CREATE FUNCTION {schema}.{name}() RETURNS integer LANGUAGE sql AS $$ SELECT 1 $$"
        )


async def _create_functions(urls: DatabaseUrls, names: list[tuple[str, str]]) -> None:
    for schema, name in names:
        await _create_function(urls, schema, name)


async def _drop_functions(urls: DatabaseUrls, names: list[tuple[str, str]]) -> None:
    async with connected(urls.owner_dsn) as connection:
        for schema, name in names:
            await connection.execute(f"DROP FUNCTION IF EXISTS {schema}.{name}()")


async def _inspect_functions(
    urls: DatabaseUrls, names: list[tuple[str, str]]
) -> dict[tuple[str, str], dict[str, object]]:
    async with connected(urls.owner_dsn) as connection:
        rows = await connection.fetch(
            """
            SELECT n.nspname AS schema_name,
                   p.proname AS function_name,
                   has_function_privilege('ota_technician', p.oid, 'EXECUTE')
                       AS technician_execute,
                   has_function_privilege('ota_app', p.oid, 'EXECUTE') AS app_execute,
                   (
                       SELECT count(*)
                       FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) AS a
                       WHERE a.grantee = 0
                   ) AS public_execute_grants
            FROM pg_proc AS p
            JOIN pg_namespace AS n ON n.oid = p.pronamespace
            WHERE p.proname = ANY($1::text[])
            """,
            [name for _, name in names],
        )
    return {
        (str(row["schema_name"]), str(row["function_name"])): {
            "technician_execute": row["technician_execute"],
            "app_execute": row["app_execute"],
            "public_execute_grants": int(row["public_execute_grants"]),
        }
        for row in rows
    }


async def _denied_executions(
    urls: DatabaseUrls, names: list[tuple[str, str]]
) -> dict[str, str | None]:
    outcomes: dict[str, str | None] = {}
    for label, dsn in (("technician", urls.technician_dsn), ("app", urls.app_dsn)):
        async with connected(dsn) as connection:
            for schema, name in names:
                try:
                    await connection.fetchval(f"SELECT {schema}.{name}()")
                except asyncpg.PostgresError as exc:
                    outcomes[f"{label}:{schema}"] = type(exc).__name__
                else:
                    outcomes[f"{label}:{schema}"] = None
    return outcomes


async def _insert_user_vehicle(urls: DatabaseUrls, code: str) -> None:
    async with connected(urls.owner_dsn) as connection:
        await connection.execute(
            "INSERT INTO observed.vehicles (synthetic_code, profile, last_confirmed_version) "
            "VALUES ($1, 'user-profile', 'SYN-1.4.0')",
            code,
        )


def _assert_closed(privileges: dict[tuple[str, str], dict[str, object]]) -> None:
    for (schema, name), row in privileges.items():
        assert row["technician_execute"] is False, (schema, name)
        assert row["app_execute"] is False, (schema, name)
        assert row["public_execute_grants"] == 0, (schema, name)


def _assert_denied(denied: dict[str, str | None]) -> None:
    expected = {
        f"{label}:{schema}": "InsufficientPrivilegeError"
        for label in ("technician", "app")
        for schema in SCHEMAS
    }
    assert denied == expected


def test_a_function_created_later_in_each_schema_is_closed_to_public_and_both_roles(
    db_urls: DatabaseUrls,
) -> None:
    token = uuid.uuid4().hex[:10]
    names = [(schema, f"zz_security_probe_{token}") for schema in SCHEMAS]

    async def scenario():
        try:
            await _create_functions(db_urls, names)
            return await _inspect_functions(db_urls, names), await _denied_executions(
                db_urls, names
            )
        finally:
            await _drop_functions(db_urls, names)

    privileges, denied = _run(scenario())
    assert set(privileges) == set(names)
    _assert_closed(privileges)
    _assert_denied(denied)


def test_upgrade_from_0001_with_data_applies_the_global_function_default(
    db_urls: DatabaseUrls,
) -> None:
    database = support.derived_database_name(db_urls, "fnupgrade")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    token = uuid.uuid4().hex[:10]
    old = ("technician", f"zz_before_upgrade_{token}")
    new_names = [(schema, f"zz_after_upgrade_{token}") for schema in SCHEMAS]
    try:
        result = support.run_manage("bootstrap", urls)
        assert result.returncode == 0, result.stderr[-800:]
        result = _alembic(urls, "upgrade", "0001_initial")
        assert result.returncode == 0, (result.stdout + result.stderr)[-1200:]
        assert _run(_version(urls)) == "0001_initial"

        # Seed and a user-created row so the upgrade crosses real data.
        result = support.run_manage("seed", urls)
        assert result.returncode == 0, result.stderr[-800:]
        _run(_insert_user_vehicle(urls, "SYN-UPGRADE-KEEP"))
        before = support.snapshot_database(urls)

        # Before the fix: a function created later in technician is executable by the
        # technician role, even though 0001 tried to revoke function rights per schema.
        _run(_create_function(urls, *old))
        old_before = _run(_inspect_functions(urls, [old]))
        assert old_before[old]["technician_execute"] is True
        assert old_before[old]["public_execute_grants"] > 0

        result = support.run_manage("migrate", urls)
        assert result.returncode == 0, result.stderr[-800:]
        assert _run(_version(urls)) == HEAD
        # The later revisions add the single ownership row and the two empty comparison
        # tables: every earlier row is unchanged, and the ownership row is at epoch 0.
        after = support.snapshot_database(urls)
        ownership = after.pop("runner.runner_ownership", "")
        assert ownership.startswith("1:"), ownership
        comparisons = after.pop("runner.comparisons", "")
        comparison_sessions = after.pop("runner.comparison_sessions", "")
        assert comparisons.startswith("0:"), comparisons
        assert comparison_sessions.startswith("0:"), comparison_sessions
        assert after == before
        assert _run(_ownership_epoch(urls)) == 0

        # The revision changes the default only: an existing function keeps its ACL.
        old_after = _run(_inspect_functions(urls, [old]))
        assert old_after[old]["technician_execute"] is True

        # A function created after the revision, in every schema, is closed.
        _run(_create_functions(urls, new_names))
        privileges = _run(_inspect_functions(urls, new_names))
        denied = _run(_denied_executions(urls, new_names))
        assert set(privileges) == set(new_names)
        _assert_closed(privileges)
        _assert_denied(denied)
    finally:
        support.drop_database(db_urls, database)
