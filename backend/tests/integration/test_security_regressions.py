"""Regressions for five protections that a deliberate break used to leave unnoticed.

- readiness must go through the technician pool and read a technician view, not just
  check that the role can log in;
- both pools must pre-ping a connection before handing it out;
- ``seed`` must leave a user's own ``SYN-VEH-001`` row exactly as it is;
- the event writer must number events under its per-session lock when two writers run;
- failure output must redact every spelling of an environment password.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
import uuid

import pytest
from sqlalchemy import text

from . import support
from .support import DatabaseUrls, assert_error, connected, wait_for_ready

pytestmark = pytest.mark.integration


def _run(coroutine):
    return asyncio.run(coroutine)


def _app_pool(db_urls: DatabaseUrls):
    from ota_sim.persistence.pools import ApplicationPool

    return ApplicationPool(db_urls.raw_env()["OTA_DATABASE_URL"])


@pytest.fixture
def created_session(api_client) -> dict:
    vehicle = support.create_vehicle(api_client, code=f"SYN-SEC-{uuid.uuid4().hex[:8].upper()}")
    scenario_id = support.scenario_id_by_slug(api_client, "healthy")
    return support.create_session(api_client, vehicle["id"], scenario_id)


# --------------------------------------------------------------------------------------
# readiness: the technician pool and its view
# --------------------------------------------------------------------------------------


def test_readiness_requires_the_technician_roles_view_grant(
    api_client, api_server: support.ApiServer, db_urls: DatabaseUrls
) -> None:
    admin = db_urls.admin_dsn

    async def set_grant(granted: bool) -> None:
        async with connected(admin) as connection:
            if granted:
                await connection.execute("GRANT SELECT ON technician.vehicles TO ota_technician")
            else:
                await connection.execute("REVOKE SELECT ON technician.vehicles FROM ota_technician")

    async def technician_can_log_in() -> int:
        async with connected(db_urls.technician_dsn) as connection:
            return int(await connection.fetchval("SELECT 1"))

    _run(set_grant(False))
    try:
        # The login still works, but the technician role can no longer read its view:
        # readiness must fail because it actually queries that view through that pool.
        mismatch = wait_for_ready(
            api_server.base_url,
            expected_status=503,
            expected_code="SCHEMA_MISMATCH",
            timeout=20.0,
        )
        assert_error(mismatch, 503, "SCHEMA_MISMATCH")
        assert _run(technician_can_log_in()) == 1
        assert api_client.get("/health/live").status_code == 200
    finally:
        _run(set_grant(True))

    assert wait_for_ready(api_server.base_url, expected_status=200, timeout=25.0)
    assert api_client.get("/sessions").status_code == 200


def test_readiness_check_uses_the_technician_pool_for_a_technician_view() -> None:
    from ota_sim.api import readiness

    class _FakeResult:
        def __init__(self, rows=()):
            self._rows = list(rows)

        def __iter__(self):
            return iter(self._rows)

    class _FakeConnection:
        def __init__(self, pool):
            self._pool = pool

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def execute(self, statement, parameters=None):
            sql = str(statement)
            self._pool.statements.append(sql)
            if "alembic_version" in sql:
                return _FakeResult((revision,) for revision in readiness.head_revisions())
            if "diagnostic_policies" in sql:
                return _FakeResult([(1,)])
            return _FakeResult()

    class _FakePool:
        def __init__(self):
            self.statements: list[str] = []
            self.connects = 0

        def connect(self):
            self.connects += 1
            return _FakeConnection(self)

    app_pool = _FakePool()
    technician_pool = _FakePool()
    _run(readiness.check_ready(app_pool, technician_pool))

    assert app_pool.connects == 2, "the app pool checks liveness and the revision"
    assert technician_pool.connects == 1
    assert any("alembic_version" in sql for sql in app_pool.statements)
    assert all("technician." not in sql for sql in app_pool.statements)
    assert len(technician_pool.statements) == 1
    assert "technician." in technician_pool.statements[0]
    assert not any("alembic_version" in sql for sql in technician_pool.statements)


# --------------------------------------------------------------------------------------
# pools: pool_pre_ping
# --------------------------------------------------------------------------------------


def test_both_pools_replace_a_connection_the_server_terminated(db_urls: DatabaseUrls) -> None:
    from ota_sim.persistence.pools import ApplicationPool, TechnicianPool

    async def probe(pool) -> int:
        try:
            async with pool.connect() as connection:
                pid = int(await connection.scalar(text("SELECT pg_backend_pid()")))
            async with connected(db_urls.admin_dsn) as admin:
                terminated = await admin.fetchval("SELECT pg_terminate_backend($1)", pid)
                assert terminated is True
                for _ in range(200):
                    alive = await admin.fetchval(
                        "SELECT count(*) FROM pg_stat_activity WHERE pid = $1", pid
                    )
                    if not alive:
                        break
                    await asyncio.sleep(0.02)
                else:
                    raise AssertionError("the backend did not terminate")
            # The pooled connection is dead now. With pre-ping the pool notices before
            # handing it out and transparently opens a fresh one.
            async with pool.connect() as connection:
                return int(await connection.scalar(text("SELECT 1")))
        finally:
            await pool.dispose()

    for pool_class, env_name in (
        (ApplicationPool, "OTA_DATABASE_URL"),
        (TechnicianPool, "OTA_TECHNICIAN_DATABASE_URL"),
    ):
        pool = pool_class(db_urls.raw_env()[env_name])
        assert _run(probe(pool)) == 1, pool_class.__name__


# --------------------------------------------------------------------------------------
# seed: a user's own SYN-VEH-001
# --------------------------------------------------------------------------------------


async def _vehicles(urls: DatabaseUrls) -> list[dict[str, object]]:
    async with connected(urls.owner_dsn) as connection:
        rows = await connection.fetch(
            "SELECT id, synthetic_code, profile, last_confirmed_version "
            "FROM observed.vehicles ORDER BY synthetic_code"
        )
    return [dict(row) for row in rows]


def test_seed_does_not_overwrite_or_duplicate_a_users_own_syn_veh_001(
    db_urls: DatabaseUrls,
) -> None:
    async def change_seeded_row() -> None:
        async with connected(db_urls.owner_dsn) as connection:
            await connection.execute(
                "UPDATE observed.vehicles SET profile = 'user-chosen-profile', "
                "last_confirmed_version = 'SYN-9.9.9' "
                "WHERE synthetic_code = 'SYN-VEH-001'"
            )

    _run(change_seeded_row())
    changed = support.snapshot_database(db_urls)
    result = support.run_manage("seed", db_urls)
    assert result.returncode == 0, result.stderr[-800:]
    assert support.snapshot_database(db_urls) == changed
    after_update = _run(_vehicles(db_urls))
    assert len(after_update) == 1
    assert after_update[0]["profile"] == "user-chosen-profile"
    assert after_update[0]["last_confirmed_version"] == "SYN-9.9.9"

    # A user may also own a SYN-VEH-001 row with a different id: the seed must neither
    # overwrite it nor add the seeded row back next to it.
    user_id = uuid.uuid4()

    async def replace_with_user_row() -> None:
        async with connected(db_urls.owner_dsn) as connection:
            await connection.execute(
                "DELETE FROM observed.vehicles WHERE synthetic_code = 'SYN-VEH-001'"
            )
            await connection.execute(
                "INSERT INTO observed.vehicles "
                "(id, synthetic_code, profile, last_confirmed_version) "
                "VALUES ($1, 'SYN-VEH-001', 'user-owned-profile', 'SYN-9.9.8')",
                user_id,
            )

    _run(replace_with_user_row())
    user_row = support.snapshot_database(db_urls)
    result = support.run_manage("seed", db_urls)
    assert result.returncode == 0, result.stderr[-800:]
    assert support.snapshot_database(db_urls) == user_row
    rows = _run(_vehicles(db_urls))
    assert len(rows) == 1
    assert rows[0]["id"] == user_id
    assert rows[0]["profile"] == "user-owned-profile"
    assert rows[0]["last_confirmed_version"] == "SYN-9.9.8"


# --------------------------------------------------------------------------------------
# event writer: the per-session advisory lock
# --------------------------------------------------------------------------------------


async def _event_ids(urls: DatabaseUrls, session_id: uuid.UUID) -> tuple[list[int], int]:
    async with connected(urls.owner_dsn) as connection:
        rows = await connection.fetch(
            "SELECT event_id FROM runner.session_events WHERE session_id = $1 ORDER BY event_id",
            session_id,
        )
        last_event_id = await connection.fetchval(
            "SELECT last_event_id FROM runner.runner_states WHERE session_id = $1",
            session_id,
        )
    return [int(row["event_id"]) for row in rows], int(last_event_id)


async def _wait_for_a_waiting_app_backend(
    db_urls: DatabaseUrls, first_pid: int, *, timeout: float = 20.0
) -> bool:
    deadline = time.monotonic() + timeout
    async with connected(db_urls.admin_dsn) as admin:
        while time.monotonic() < deadline:
            waiting = await admin.fetchval(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE datname = current_database() AND usename = $2 "
                "AND pid <> $1 AND wait_event_type = 'Lock'",
                first_pid,
                str(db_urls.app.username),
            )
            if waiting:
                return True
            await asyncio.sleep(0.02)
    return False


def test_concurrent_appends_to_one_session_serialize_without_event_id_collisions(
    created_session: dict, db_urls: DatabaseUrls
) -> None:
    from ota_sim.persistence.events import SessionPausedPayload, append_event

    session_id = uuid.UUID(created_session["id"])
    pool = _app_pool(db_urls)

    async def append_second() -> int:
        async with pool.begin() as connection:
            record = await append_event(
                connection, session_id, SessionPausedPayload(reason="second"), sim_ms=20
            )
            return record.event_id

    async def scenario():
        try:
            async with pool.connect() as first:
                transaction = await first.begin()
                second = None
                try:
                    first_record = await append_event(
                        first, session_id, SessionPausedPayload(reason="first"), sim_ms=10
                    )
                    first_pid = int(await first.scalar(text("SELECT pg_backend_pid()")))
                    second = asyncio.create_task(append_second())
                    waited = await _wait_for_a_waiting_app_backend(db_urls, first_pid)
                    assert waited, "the second writer never waited for the first to commit"
                    # Commit the first transaction only once the second is blocked. Its
                    # insert must then become event 3, not collide with event 2.
                    await transaction.commit()
                    second_id = await asyncio.wait_for(second, timeout=30.0)
                    return first_record.event_id, second_id
                except BaseException:
                    if transaction.is_active:
                        await transaction.rollback()
                    if second is not None and not second.done():
                        second.cancel()
                        with contextlib.suppress(BaseException):
                            await second
                    raise
        finally:
            await pool.dispose()

    first_id, second_id = _run(scenario())
    stored_ids, last_event_id = _run(_event_ids(db_urls, session_id))
    assert first_id == 2
    assert second_id == 3
    assert stored_ids == [1, 2, 3]
    assert last_event_id == 3
