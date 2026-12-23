"""Runner start/resume rules, stale state recovery and the single-owner lock."""

from __future__ import annotations

import asyncio
import concurrent.futures
import threading
import time
import uuid

import httpx
import pytest

from . import support
from .support import DatabaseUrls, assert_error, connected, wait_for_ready

pytestmark = pytest.mark.integration


def _run(coroutine):
    return asyncio.run(coroutine)


def _fresh_urls(db_urls: DatabaseUrls, purpose: str) -> DatabaseUrls:
    database = support.derived_database_name(db_urls, purpose)
    support.drop_database(db_urls, database)
    urls = db_urls.with_database(database)
    for command in ("bootstrap", "migrate", "seed"):
        result = support.run_manage(command, urls)
        assert result.returncode == 0, (command, result.stderr[-800:])
    return urls


def _drop(db_urls: DatabaseUrls, urls: DatabaseUrls) -> None:
    support.drop_database(db_urls, str(urls.owner.database))


def _session(client: httpx.Client, session_id: str) -> dict:
    response = client.get(f"/sessions/{session_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _wait(client: httpx.Client, session_id: str, state: str, *, timeout: float = 12.0) -> dict:
    deadline = time.monotonic() + timeout
    current: dict = {}
    while time.monotonic() < deadline:
        current = _session(client, session_id)
        if current["runner_state"] == state:
            return current
        time.sleep(0.05)
    raise AssertionError(f"session did not reach {state}: {current}")


def _event_counts(urls: DatabaseUrls, session_id: str) -> dict[str, int]:
    async def query() -> dict[str, int]:
        async with connected(urls.owner_dsn) as connection:
            rows = await connection.fetch(
                "SELECT event_type, count(*)::int AS n FROM runner.session_events "
                "WHERE session_id = $1 GROUP BY event_type",
                uuid.UUID(session_id),
            )
            return {str(row["event_type"]): int(row["n"]) for row in rows}

    return _run(query())


def _sql(urls: DatabaseUrls, statement: str, *args: object) -> None:
    async def run() -> None:
        async with connected(urls.owner_dsn) as connection:
            await connection.execute(statement, *args)

    _run(run())


def _create_running(client: httpx.Client, *, speed: int | str = 1) -> tuple[str, dict]:
    vehicle = support.create_vehicle(client)
    scenario = support.scenario_id_by_slug(client, "healthy")
    session = support.create_session(client, vehicle["id"], scenario, speed=speed)
    response = client.post(f"/sessions/{session['id']}/start")
    assert response.status_code == 200, response.text
    return session["id"], response.json()


def test_start_and_resume_follow_the_runner_lifecycle_rules(
    db_urls: DatabaseUrls, tmp_path
) -> None:
    urls = _fresh_urls(db_urls, "runner_api_rules")
    server = support.start_api_server(urls, tmp_path / "runner-api.log")
    try:
        client = httpx.Client(base_url=server.api_url, timeout=30.0)
        vehicle = support.create_vehicle(client)
        scenario = support.scenario_id_by_slug(client, "healthy")
        created = support.create_session(client, vehicle["id"], scenario, speed=1)
        session_id = created["id"]

        # CREATED: resume is refused, start is accepted once.
        assert_error(client.post(f"/sessions/{session_id}/resume"), 409, "CONFLICT")
        assert _session(client, session_id)["runner_state"] == "CREATED"
        first = client.post(f"/sessions/{session_id}/start")
        assert first.status_code == 200, first.text
        assert first.json()["runner_state"] in {"RUNNING", "FINISHED"}
        assert first.json()["sim_ms"] >= 0
        second = client.post(f"/sessions/{session_id}/start")
        assert second.status_code == 200, second.text
        running = _wait(client, session_id, "RUNNING", timeout=5.0)
        assert running["runner_state"] == "RUNNING"
        started_again = client.post(f"/sessions/{session_id}/resume")
        assert started_again.status_code == 200, started_again.text
        counts = _event_counts(urls, session_id)
        assert counts.get("SESSION_STARTED") == 1
        assert counts.get("SESSION_RESUMED", 0) == 0
        assert counts.get("SESSION_FINISHED", 0) == 0

        # A paused row set by SQL: start is 409, resume is 200 once and RUNNING is a no-op.
        _sql(
            urls,
            "UPDATE runner.runner_states SET runner_state = 'OPERATOR_PAUSED', "
            "pause_reason = 'TEST_PAUSE' WHERE session_id = $1",
            uuid.UUID(session_id),
        )
        _wait(client, session_id, "OPERATOR_PAUSED")
        assert_error(client.post(f"/sessions/{session_id}/start"), 409, "CONFLICT")
        resumed = client.post(f"/sessions/{session_id}/resume")
        assert resumed.status_code == 200, resumed.text
        _wait(client, session_id, "RUNNING", timeout=5.0)
        repeated = client.post(f"/sessions/{session_id}/resume")
        assert repeated.status_code == 200, repeated.text
        counts = _event_counts(urls, session_id)
        assert counts.get("SESSION_STARTED") == 1
        assert counts.get("SESSION_RESUMED") == 1

        # A terminal row allows neither start nor resume and adds no event.
        _sql(
            urls,
            "UPDATE runner.runner_states SET runner_state = 'FINISHED', finished_at = now(), "
            "stop_reason = 'TEST_FINISH' WHERE session_id = $1",
            uuid.UUID(session_id),
        )
        _wait(client, session_id, "FINISHED")
        before = _event_counts(urls, session_id)
        assert_error(client.post(f"/sessions/{session_id}/start"), 409, "CONFLICT")
        assert_error(client.post(f"/sessions/{session_id}/resume"), 409, "CONFLICT")
        assert _event_counts(urls, session_id) == before

        # Unknown session is 404; a cancelled row is terminal too.
        assert_error(client.post(f"/sessions/{uuid.uuid4()}/start"), 404, "NOT_FOUND")
        assert_error(client.post(f"/sessions/{uuid.uuid4()}/resume"), 404, "NOT_FOUND")
        cancelled = support.create_session(
            client, vehicle["id"], scenario, target_version="SYN-1.6.0", speed=1
        )
        _sql(
            urls,
            "UPDATE runner.runner_states SET runner_state = 'CANCELLED', finished_at = now() "
            "WHERE session_id = $1",
            uuid.UUID(cancelled["id"]),
        )
        assert_error(client.post(f"/sessions/{cancelled['id']}/resume"), 409, "CONFLICT")
        assert_error(client.post(f"/sessions/{cancelled['id']}/start"), 409, "CONFLICT")
    finally:
        server.stop()
        _drop(db_urls, urls)


def test_concurrent_starts_create_one_start_event_and_one_task(
    db_urls: DatabaseUrls, tmp_path
) -> None:
    urls = _fresh_urls(db_urls, "runner_api_concurrent")
    server = support.start_api_server(urls, tmp_path / "runner-api-concurrent.log")
    try:
        client = httpx.Client(base_url=server.api_url, timeout=30.0)
        vehicle = support.create_vehicle(client)
        scenario = support.scenario_id_by_slug(client, "actual_stall")
        session = support.create_session(client, vehicle["id"], scenario, speed=1)
        session_id = session["id"]
        workers = 6
        barrier = threading.Barrier(workers)

        def start(_: int) -> httpx.Response:
            barrier.wait(timeout=15)
            return httpx.post(f"{server.api_url}/sessions/{session_id}/start", timeout=30.0)

        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            responses = list(pool.map(start, range(workers)))
        assert all(response.status_code == 200 for response in responses), [
            (response.status_code, response.text[:200]) for response in responses
        ]
        counts = _event_counts(urls, session_id)
        assert counts.get("SESSION_STARTED") == 1, counts
        # The supervisor has one task for this session; no second task is started by
        # the duplicate requests. A second unrelated start event would be visible.
        state = _session(client, session_id)
        assert state["runner_state"] in {"RUNNING", "FINISHED"}
        if state["runner_state"] == "RUNNING":
            assert state["last_event_id"] >= 3
    finally:
        server.stop()
        _drop(db_urls, urls)


def test_resume_of_an_unreadable_checkpoint_stops_with_state_unreadable(
    db_urls: DatabaseUrls, tmp_path
) -> None:
    urls = _fresh_urls(db_urls, "runner_api_unreadable")
    server = support.start_api_server(urls, tmp_path / "runner-api-unreadable.log")
    try:
        client = httpx.Client(base_url=server.api_url, timeout=30.0)
        vehicle = support.create_vehicle(client)
        scenario = support.scenario_id_by_slug(client, "healthy")
        session = support.create_session(client, vehicle["id"], scenario, speed=1)
        session_id = session["id"]
        response = client.post(f"/sessions/{session_id}/start")
        assert response.status_code == 200, response.text
        _wait(client, session_id, "RUNNING", timeout=5.0)
        # Pause the row and make its checkpoint schema unknown.
        _sql(
            urls,
            "UPDATE runner.runner_states SET runner_state = 'RESTART_PAUSED', "
            "pause_reason = 'TEST_PAUSE' WHERE session_id = $1",
            uuid.UUID(session_id),
        )
        _wait(client, session_id, "RESTART_PAUSED")
        _sql(
            urls,
            "UPDATE private.session_checkpoints SET state_schema_version = 99 "
            "WHERE session_id = $1",
            uuid.UUID(session_id),
        )
        resumed = client.post(f"/sessions/{session_id}/resume")
        assert resumed.status_code == 200, resumed.text
        paused = _wait(client, session_id, "RESTART_PAUSED", timeout=8.0)
        assert paused["pause_reason"] == "STATE_UNREADABLE"
        events = _event_counts(urls, session_id)
        assert events.get("RESTART_PAUSED", 0) >= 1

        # At least one RESTART_PAUSED reason is STATE_UNREADABLE.
        async def reasons() -> list[str]:
            async with connected(urls.owner_dsn) as connection:
                rows = await connection.fetch(
                    "SELECT payload->>'reason' AS reason FROM runner.session_events "
                    "WHERE session_id = $1 AND event_type = 'RESTART_PAUSED'",
                    uuid.UUID(session_id),
                )
                return [str(row["reason"]) for row in rows]

        assert "STATE_UNREADABLE" in _run(reasons())
        # A retry of resume behaves the same way; it never claims the corrupt checkpoint.
        again = client.post(f"/sessions/{session_id}/resume")
        assert again.status_code == 200, again.text
        awaitable = _wait(client, session_id, "RESTART_PAUSED", timeout=8.0)
        assert awaitable["pause_reason"] == "STATE_UNREADABLE"
    finally:
        server.stop()
        _drop(db_urls, urls)


@pytest.mark.runner_process
def test_a_second_owner_fails_on_the_lock_without_taking_over(
    db_urls: DatabaseUrls, tmp_path
) -> None:
    urls = _fresh_urls(db_urls, "runner_api_second_owner")
    first = support.start_api_server(urls, tmp_path / "first-owner.log")
    second = None
    try:
        client = httpx.Client(base_url=first.api_url, timeout=30.0)
        session_id, _ = _create_running(client, speed=1)

        async def ownership() -> tuple[int, str, dict]:
            async with connected(urls.owner_dsn) as connection:
                epoch = int(await connection.fetchval("SELECT epoch FROM runner.runner_ownership"))
                state = dict(
                    await connection.fetchrow(
                        "SELECT runner_state, sim_ms, last_event_id, owner_epoch "
                        "FROM runner.runner_states WHERE session_id = $1",
                        uuid.UUID(session_id),
                    )
                )
                events = await connection.fetchval(
                    "SELECT count(*) FROM runner.session_events WHERE session_id = $1",
                    uuid.UUID(session_id),
                )
                return epoch, str(state["runner_state"]), {"state": state, "events": int(events)}

        before_epoch, before_state, before = _run(ownership())
        assert before_state in {"RUNNING", "FINISHED"}
        second = support.start_api_server(
            urls, tmp_path / "second-owner.log", wait_ready=False, timeout=45.0
        )
        deadline = time.monotonic() + 35.0
        while second.process is not None and second.process.poll() is None:
            if time.monotonic() > deadline:
                raise AssertionError("the second owner did not end after the lock timeout")
            time.sleep(0.2)
        returncode = second.process.returncode
        log = second.read_log()
        assert returncode != 0
        assert "another owner holds the database ownership lock" in log
        # The first owner still owns the database and no takeover event appeared.
        assert wait_for_ready(first.base_url, expected_status=200, timeout=20.0).status_code == 200
        after_epoch, _, after = _run(ownership())
        assert after_epoch == before_epoch
        events = _event_counts(urls, session_id)
        assert events.get("RESTART_PAUSED", 0) == 0
        # The running session changed only through its own virtual ticks, never by the
        # rejected second owner. A second owner would have added a restart event.
        assert after["events"] >= before["events"]
        assert _session(client, session_id)["runner_state"] in {"RUNNING", "FINISHED"}
    finally:
        if second is not None:
            second.stop()
        first.stop()
        _drop(db_urls, urls)


def test_resume_rejects_other_policy_hash_or_inconsistent_checkpoint_cursor(
    db_urls: DatabaseUrls, tmp_path
) -> None:
    urls = _fresh_urls(db_urls, "runner_api_unreadable_checks")
    server = support.start_api_server(urls, tmp_path / "runner-api-unreadable-checks.log")
    try:
        client = httpx.Client(base_url=server.api_url, timeout=30.0)
        scenario = support.scenario_id_by_slug(client, "healthy")
        fake_policy = "f" * 64
        _sql(
            urls,
            "INSERT INTO observed.diagnostic_policies (hash, version, canonical_json) "
            "VALUES ($1, 'other', '{}')",
            fake_policy,
        )
        corruptions = (
            (
                "unknown-policy",
                "UPDATE runner.update_sessions SET policy_hash = $1 WHERE id = $2",
                (fake_policy,),
            ),
            (
                "checkpoint-clock",
                "UPDATE private.session_checkpoints SET sim_ms = sim_ms + 1000 "
                "WHERE session_id = $1",
                (),
            ),
            (
                "event-cursor-ahead",
                "UPDATE private.session_checkpoints SET last_event_id = last_event_id + 5 "
                "WHERE session_id = $1",
                (),
            ),
            (
                "source-cursor-ahead",
                "UPDATE private.session_checkpoints SET last_source_sequence = 999999 "
                "WHERE session_id = $1",
                (),
            ),
        )
        for index, (name, statement, _extra) in enumerate(corruptions):
            vehicle = support.create_vehicle(client, code=f"SYN-CORRUPT-{index}")
            session = support.create_session(client, vehicle["id"], scenario, speed=1)
            session_id = session["id"]
            started = client.post(f"/sessions/{session_id}/start")
            assert started.status_code == 200, (name, started.text)
            _wait(client, session_id, "RUNNING", timeout=5.0)
            _sql(
                urls,
                "UPDATE runner.runner_states SET runner_state = 'RESTART_PAUSED', "
                "pause_reason = 'TEST_PAUSE' WHERE session_id = $1",
                uuid.UUID(session_id),
            )
            _wait(client, session_id, "RESTART_PAUSED")
            if name == "unknown-policy":
                _sql(urls, statement, fake_policy, uuid.UUID(session_id))
            else:
                _sql(urls, statement, uuid.UUID(session_id))
            resumed = client.post(f"/sessions/{session_id}/resume")
            assert resumed.status_code == 200, (name, resumed.text)
            paused = _wait(client, session_id, "RESTART_PAUSED", timeout=8.0)
            assert paused["pause_reason"] == "STATE_UNREADABLE", (name, paused)

            async def last_reason(sid: uuid.UUID) -> str | None:
                async with connected(urls.owner_dsn) as connection:
                    value = await connection.fetchval(
                        "SELECT payload->>'reason' FROM runner.session_events "
                        "WHERE session_id = $1 AND event_type = 'RESTART_PAUSED' "
                        "ORDER BY event_id DESC LIMIT 1",
                        sid,
                    )
                    return None if value is None else str(value)

            assert _run(last_reason(uuid.UUID(session_id))) == "STATE_UNREADABLE", name
    finally:
        server.stop()
        _drop(db_urls, urls)


def test_runner_pools_have_the_required_sizes_and_connection_health_settings(
    db_urls: DatabaseUrls,
) -> None:
    from sqlalchemy import text

    from ota_sim.persistence.pools import (
        APPLICATION_POOL_SIZE,
        TECHNICIAN_POOL_SIZE,
        ApplicationPool,
        TechnicianPool,
        create_lock_engine,
    )

    app_pool = ApplicationPool(db_urls.raw_env()["OTA_DATABASE_URL"])
    technician_pool = TechnicianPool(db_urls.raw_env()["OTA_TECHNICIAN_DATABASE_URL"])
    lock_engine = create_lock_engine(db_urls.raw_env()["OTA_DATABASE_URL"])

    async def show() -> dict[str, str]:
        result: dict[str, str] = {}
        async with app_pool.connect() as conn:
            result["client_connection_check_interval"] = str(
                (await conn.execute(text("SHOW client_connection_check_interval"))).scalar_one()
            )
        async with technician_pool.connect() as conn:
            result["technician_check"] = str(
                (await conn.execute(text("SHOW client_connection_check_interval"))).scalar_one()
            )
        async with lock_engine.connect() as conn:
            for setting in (
                "client_connection_check_interval",
                "tcp_keepalives_idle",
                "tcp_keepalives_interval",
                "tcp_keepalives_count",
            ):
                result[setting] = str((await conn.execute(text(f"SHOW {setting}"))).scalar_one())
        return result

    try:
        assert APPLICATION_POOL_SIZE == 10
        assert TECHNICIAN_POOL_SIZE == 3
        assert app_pool.engine.pool.size() == 10, app_pool.engine.pool.size()
        assert app_pool.engine.pool._max_overflow == 0
        assert technician_pool.engine.pool.size() == 3
        assert technician_pool.engine.pool._max_overflow == 0
        assert lock_engine.pool.__class__.__name__ == "NullPool"
        settings = _run(show())
        assert settings["client_connection_check_interval"] == "1s"
        assert settings["technician_check"] == "1s"
        assert settings["tcp_keepalives_idle"] == "5"
        assert settings["tcp_keepalives_interval"] == "2"
        assert settings["tcp_keepalives_count"] == "3"
    finally:
        _run(app_pool.dispose())
        _run(technician_pool.dispose())
        _run(lock_engine.dispose())


def test_two_non_connection_errors_pause_only_that_session_with_reason(
    db_urls: DatabaseUrls, tmp_path
) -> None:
    urls = _fresh_urls(db_urls, "runner_api_session_error")
    server = support.start_api_server(urls, tmp_path / "runner-api-session-error.log")
    trigger_installed = False
    try:
        client = httpx.Client(base_url=server.api_url, timeout=30.0)
        scenario = support.scenario_id_by_slug(client, "healthy")
        bystander_vehicle = support.create_vehicle(client, code="SYN-BYSTANDER")
        bystander = support.create_session(
            client, bystander_vehicle["id"], scenario, speed="instant"
        )
        assert client.post(f"/sessions/{bystander['id']}/start").status_code == 200
        affected_vehicle = support.create_vehicle(client, code="SYN-AFFECTED")
        affected = support.create_session(client, affected_vehicle["id"], scenario, speed=120)
        assert client.post(f"/sessions/{affected['id']}/start").status_code == 200
        _wait(client, affected["id"], "RUNNING", timeout=5.0)

        _sql(
            urls,
            "CREATE OR REPLACE FUNCTION private.runner_test_fail_telemetry() "
            "RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN "
            f"IF NEW.session_id = '{affected['id']}'::uuid THEN "
            "RAISE EXCEPTION 'runner_test_tick_failure'; END IF; RETURN NEW; END $$",
        )
        _sql(
            urls,
            "CREATE TRIGGER runner_test_fail_telemetry BEFORE INSERT ON "
            "observed.telemetry_samples FOR EACH ROW EXECUTE FUNCTION "
            "private.runner_test_fail_telemetry()",
        )
        trigger_installed = True
        paused = _wait(client, affected["id"], "RESTART_PAUSED", timeout=15.0)
        assert paused["pause_reason"] == "SESSION_ERROR"
        bystander_done = _wait(client, bystander["id"], "FINISHED", timeout=20.0)
        assert bystander_done["observed_outcome"] == "COMPLETED"

        async def last_restart_reason() -> str | None:
            async with connected(urls.owner_dsn) as connection:
                value = await connection.fetchval(
                    "SELECT payload->>'reason' FROM runner.session_events "
                    "WHERE session_id = $1 AND event_type = 'RESTART_PAUSED' "
                    "ORDER BY event_id DESC LIMIT 1",
                    uuid.UUID(affected["id"]),
                )
                return None if value is None else str(value)

        assert _run(last_restart_reason()) == "SESSION_ERROR"
        assert _event_counts(urls, affected["id"]).get("RESTART_PAUSED") == 1
        assert _event_counts(urls, bystander["id"]).get("RESTART_PAUSED", 0) == 0

        # No partial tick: the event ids are contiguous and the checkpoint agrees
        # with the paused runner clock.
        async def invariants() -> None:
            async with connected(urls.owner_dsn) as connection:
                sid = uuid.UUID(affected["id"])
                runner = await connection.fetchrow(
                    "SELECT sim_ms, last_event_id FROM runner.runner_states WHERE session_id = $1",
                    sid,
                )
                checkpoint = await connection.fetchrow(
                    "SELECT sim_ms, last_event_id FROM private.session_checkpoints "
                    "WHERE session_id = $1",
                    sid,
                )
                stats = await connection.fetchrow(
                    "SELECT count(*)::int AS n, max(event_id) AS m FROM runner.session_events "
                    "WHERE session_id = $1",
                    sid,
                )
                assert checkpoint["sim_ms"] == runner["sim_ms"]
                assert checkpoint["last_event_id"] <= runner["last_event_id"]
                assert stats["n"] == stats["m"]
                assert runner["last_event_id"] == stats["m"]

        _run(invariants())
        _sql(urls, "DROP TRIGGER runner_test_fail_telemetry ON observed.telemetry_samples")
        _sql(urls, "DROP FUNCTION private.runner_test_fail_telemetry()")
        trigger_installed = False
        resumed = client.post(f"/sessions/{affected['id']}/resume")
        assert resumed.status_code == 200, resumed.text
        finished = _wait(client, affected["id"], "FINISHED", timeout=25.0)
        assert finished["observed_outcome"] == "COMPLETED"
        events = _event_counts(urls, affected["id"])
        assert events.get("SESSION_RESUMED") == 1
        assert events.get("SESSION_FINISHED") == 1
    finally:
        if trigger_installed:
            _sql(
                urls,
                "DROP TRIGGER IF EXISTS runner_test_fail_telemetry ON observed.telemetry_samples",
            )
            _sql(urls, "DROP FUNCTION IF EXISTS private.runner_test_fail_telemetry()")
        server.stop()
        _drop(db_urls, urls)
