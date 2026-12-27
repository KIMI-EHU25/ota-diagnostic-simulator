"""ENV-05: empty database to head twice, idempotent seed, preserved history, clean commands."""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import uuid

import httpx
import pytest

from . import support
from .support import DatabaseUrls, connected

pytestmark = pytest.mark.integration

ALEMBIC_HEAD = "0005_comparisons"


def _run(coroutine):
    return asyncio.run(coroutine)


def _lines(result: subprocess.CompletedProcess[str]) -> list[str]:
    return [line for line in (result.stdout + "\n" + result.stderr).splitlines() if line.strip()]


def _passwords(urls: DatabaseUrls) -> list[str]:
    return [
        value
        for value in (urls.owner.password, urls.app.password, urls.technician.password)
        if value
    ]


def _assert_clean_success(
    result: subprocess.CompletedProcess[str], urls: DatabaseUrls, command: str
) -> str:
    assert result.returncode == 0, (
        f"manage {command} exited {result.returncode}: {(result.stderr or result.stdout)[-1000:]}"
    )
    lines = _lines(result)
    assert len(lines) == 1, f"manage {command} did not print exactly one clear line: {lines}"
    output = result.stdout + result.stderr
    assert "Traceback" not in output
    for password in _passwords(urls):
        assert password not in output
    return lines[0]


async def _insert_history(urls: DatabaseUrls) -> dict[str, str]:
    """Add a user-created vehicle and a complete unstarted session, as the owner."""

    async with connected(urls.owner_dsn) as connection:
        vehicle_id = await connection.fetchval(
            "INSERT INTO observed.vehicles (synthetic_code, profile, last_confirmed_version) "
            "VALUES ('SYN-MIGRATE-KEEP', 'synthetic-sedan-lr-v1', 'SYN-1.4.0') RETURNING id"
        )
        policy_hash = await connection.fetchval("SELECT hash FROM observed.diagnostic_policies")
        scenario_id = await connection.fetchval(
            "SELECT id FROM private.scenario_presets WHERE slug = 'healthy'"
        )
        session_id = await connection.fetchval(
            "INSERT INTO runner.update_sessions "
            "(vehicle_id, starting_version, target_version, policy_hash, engine_version) "
            "VALUES ($1, 'SYN-1.4.0', 'SYN-1.5.0', $2, '0.1.0') RETURNING id",
            vehicle_id,
            policy_hash,
        )
        await connection.execute(
            "INSERT INTO runner.runner_states (session_id) VALUES ($1)", session_id
        )
        await connection.execute(
            "INSERT INTO observed.session_summaries (session_id) VALUES ($1)", session_id
        )
        await connection.execute(
            "INSERT INTO private.simulation_configs "
            "(session_id, scenario_preset_id, seed, config, config_schema_version) "
            "VALUES ($1, $2, 42, '{}', 1)",
            session_id,
            scenario_id,
        )
        await connection.execute(
            "INSERT INTO private.session_truth (session_id, installed_version) "
            "VALUES ($1, 'SYN-1.4.0')",
            session_id,
        )
        await connection.execute(
            "INSERT INTO runner.session_events "
            "(session_id, event_id, sim_ms, event_type, visibility, schema_version, payload) "
            "VALUES ($1, 1, 0, 'SESSION_CREATED', 'ADMIN', 1, $2::jsonb)",
            session_id,
            json.dumps(
                {
                    "vehicle_id": str(vehicle_id),
                    "starting_version": "SYN-1.4.0",
                    "target_version": "SYN-1.5.0",
                }
            ),
        )
        return {"vehicle_id": str(vehicle_id), "session_id": str(session_id)}


async def _counts(urls: DatabaseUrls) -> dict[str, int]:
    async with connected(urls.owner_dsn) as connection:
        return {
            "policies": await connection.fetchval(
                "SELECT count(*) FROM observed.diagnostic_policies"
            ),
            "presets": await connection.fetchval("SELECT count(*) FROM private.scenario_presets"),
            "vehicles": await connection.fetchval("SELECT count(*) FROM observed.vehicles"),
            "sessions": await connection.fetchval("SELECT count(*) FROM runner.update_sessions"),
            "events": await connection.fetchval("SELECT count(*) FROM runner.session_events"),
            "comparisons": await connection.fetchval("SELECT count(*) FROM runner.comparisons"),
            "comparison_sessions": await connection.fetchval(
                "SELECT count(*) FROM runner.comparison_sessions"
            ),
        }


async def _read_versions(urls: DatabaseUrls) -> list[str]:
    async with connected(urls.owner_dsn) as connection:
        return [
            row["version_num"]
            for row in await connection.fetch("SELECT version_num FROM runner.alembic_version")
        ]


def test_fresh_database_migrates_twice_seeds_twice_and_preserves_history(
    db_urls: DatabaseUrls,
) -> None:
    database = support.derived_database_name(db_urls, "migration")
    assert database.endswith("_test")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        # Bootstrap twice: the roles and the empty database exist exactly once.
        first_bootstrap = support.run_manage("bootstrap", urls)
        line = _assert_clean_success(first_bootstrap, urls, "bootstrap")
        assert database in line
        second_bootstrap = support.run_manage("bootstrap", urls)
        _assert_clean_success(second_bootstrap, urls, "bootstrap")

        async def inspect_empty() -> tuple[str, str | None]:
            async with connected(urls.admin_dsn) as connection:
                owner = await connection.fetchval(
                    "SELECT pg_get_userbyid(datdba) FROM pg_database "
                    "WHERE datname = current_database()"
                )
                version_table = await connection.fetchval(
                    "SELECT to_regclass('runner.alembic_version')::text"
                )
                return str(owner), version_table

        owner, version_table = _run(inspect_empty())
        assert owner == "ota_owner"
        assert version_table is None, "a fresh database must be empty before migrate"

        # Empty database -> head, and again to head: the second run changes nothing.
        _assert_clean_success(support.run_manage("migrate", urls), urls, "migrate")
        after_first_migrate = support.snapshot_database(urls, include_alembic=True)
        _assert_clean_success(support.run_manage("migrate", urls), urls, "migrate")
        assert support.snapshot_database(urls, include_alembic=True) == after_first_migrate
        assert _run(_read_versions(urls)) == [ALEMBIC_HEAD]

        # First seed and second seed: one seed set, no change on the second run.
        _assert_clean_success(support.run_manage("seed", urls), urls, "seed")
        after_first_seed = support.snapshot_database(urls, include_alembic=True)
        _assert_clean_success(support.run_manage("seed", urls), urls, "seed")
        assert support.snapshot_database(urls, include_alembic=True) == after_first_seed
        assert _run(_counts(urls)) == {
            "policies": 2,
            "presets": 5,
            "vehicles": 1,
            "sessions": 0,
            "events": 0,
            "comparisons": 0,
            "comparison_sessions": 0,
        }

        # User history: migrate and seed must preserve it and never replace it.
        history = _run(_insert_history(urls))
        before_reseed = support.snapshot_database(urls, include_alembic=True)
        _assert_clean_success(support.run_manage("migrate", urls), urls, "migrate")
        assert support.snapshot_database(urls, include_alembic=True) == before_reseed
        _assert_clean_success(support.run_manage("seed", urls), urls, "seed")
        assert support.snapshot_database(urls, include_alembic=True) == before_reseed
        assert _run(_counts(urls)) == {
            "policies": 2,
            "presets": 5,
            "vehicles": 2,
            "sessions": 1,
            "events": 1,
            "comparisons": 0,
            "comparison_sessions": 0,
        }

        async def history_rows() -> dict[str, object]:
            async with connected(urls.owner_dsn) as connection:
                return {
                    "vehicle": await connection.fetchval(
                        "SELECT synthetic_code FROM observed.vehicles "
                        "WHERE synthetic_code = 'SYN-MIGRATE-KEEP'"
                    ),
                    "session": await connection.fetchval(
                        "SELECT vehicle_id::text FROM runner.update_sessions WHERE id = $1",
                        uuid.UUID(history["session_id"]),
                    ),
                    "version": await connection.fetchval(
                        "SELECT version_num FROM runner.alembic_version"
                    ),
                }

        rows = _run(history_rows())
        assert rows == {
            "vehicle": "SYN-MIGRATE-KEEP",
            "session": history["vehicle_id"],
            "version": ALEMBIC_HEAD,
        }
    finally:
        support.drop_database(db_urls, database)


def test_history_survives_server_restart_reseed_and_migration(
    db_urls: DatabaseUrls, tmp_path
) -> None:
    database = support.derived_database_name(db_urls, "restart")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        for command in ("bootstrap", "migrate", "seed"):
            _assert_clean_success(support.run_manage(command, urls), urls, command)
        history = _run(_insert_history(urls))
        session_id = history["session_id"]

        first = support.start_api_server(urls, tmp_path / "restart-first.log")
        try:
            ready = first.api_url + "/health/ready"
            assert httpx.get(ready, timeout=20.0).json() == {"status": "ready"}
            sessions = httpx.get(first.api_url + "/sessions", timeout=20.0).json()["items"]
            assert [item["id"] for item in sessions] == [session_id]
            first_session = sessions[0]
            first_vehicles = httpx.get(first.api_url + "/vehicles", timeout=20.0).json()["items"]
            assert sorted(item["synthetic_code"] for item in first_vehicles) == [
                "SYN-MIGRATE-KEEP",
                "SYN-VEH-001",
            ]
            assert len(httpx.get(first.api_url + "/scenarios", timeout=20.0).json()["items"]) == 5
        finally:
            first.stop()

        before = support.snapshot_database(urls, include_alembic=True)
        for command in ("migrate", "seed"):
            _assert_clean_success(support.run_manage(command, urls), urls, command)
        assert support.snapshot_database(urls, include_alembic=True) == before

        second = support.start_api_server(urls, tmp_path / "restart-second.log")
        try:
            assert httpx.get(second.api_url + "/health/ready", timeout=20.0).json() == {
                "status": "ready"
            }
            after = httpx.get(second.api_url + "/sessions", timeout=20.0).json()["items"]
            assert after == [first_session], "session history changed across the restart"
            assert httpx.get(second.api_url + "/sessions/" + session_id, timeout=20.0).json() == (
                first_session
            )
            vehicles = httpx.get(second.api_url + "/vehicles", timeout=20.0).json()["items"]
            assert len(vehicles) == 2, "seed duplicated a vehicle across the restart"
            assert len(httpx.get(second.api_url + "/scenarios", timeout=20.0).json()["items"]) == 5
        finally:
            second.stop()

        assert _run(_counts(urls)) == {
            "policies": 2,
            "presets": 5,
            "vehicles": 2,
            "sessions": 1,
            "events": 1,
            "comparisons": 0,
            "comparison_sessions": 0,
        }
    finally:
        support.drop_database(db_urls, database)


def test_manage_failures_are_one_clean_line_without_passwords(db_urls: DatabaseUrls) -> None:
    passwords = _passwords(db_urls)

    def assert_failure(name: str, result: subprocess.CompletedProcess[str], expected: str) -> None:
        assert result.returncode != 0, f"{name} unexpectedly succeeded: {result.stdout}"
        lines = _lines(result)
        assert len(lines) == 1, f"{name} did not print exactly one clear line: {lines}"
        output = result.stdout + result.stderr
        assert expected in output, (name, output)
        assert "Traceback" not in output, (name, output)
        for password in passwords:
            assert password not in output, f"{name} leaked a password"

    assert_failure(
        "unknown command",
        support.run_manage("not-a-command", db_urls),
        "usage:",
    )

    for variable, command in (
        ("OTA_MIGRATION_DATABASE_URL", "migrate"),
        ("OTA_BOOTSTRAP_DATABASE_URL", "bootstrap"),
        ("OTA_DATABASE_URL", "bootstrap"),
        ("OTA_TECHNICIAN_DATABASE_URL", "bootstrap"),
    ):
        env = support.manage_env(db_urls)
        env.pop(variable)
        result = subprocess.run(
            [sys.executable, "-m", "ota_sim.manage", command],
            cwd=support.REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert_failure(f"missing {variable}", result, variable)

    wrong_role = support.run_manage(
        "migrate",
        db_urls,
        extra_env={"OTA_MIGRATION_DATABASE_URL": db_urls.raw_env()["OTA_DATABASE_URL"]},
    )
    assert_failure("migrate as the application role", wrong_role, "ota_owner")

    wrong_seed_role = support.run_manage(
        "seed",
        db_urls,
        extra_env={"OTA_MIGRATION_DATABASE_URL": db_urls.raw_env()["OTA_DATABASE_URL"]},
    )
    assert_failure("seed as the application role", wrong_seed_role, "ota_owner")
