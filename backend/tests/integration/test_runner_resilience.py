"""Recovery behaviour of the durable runner under lost connections and damaged state.

Every test runs against a disposable database of its own.  Where an HTTP endpoint is
involved the API is a real ``uvicorn`` subprocess.  The ownership lock is always looked
up inside that database, so the session-wide API server of the other test modules can
keep holding its own lock in the configured database.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import text

from ota_sim.api import writes
from ota_sim.observation.contracts import ObservedSnapshot
from ota_sim.persistence.events import RestartReason
from ota_sim.persistence.pools import ApplicationPool
from ota_sim.runner.ownership import take_over
from ota_sim.runner.state import RunnerStatus
from ota_sim.runner.store import (
    TickRejected,
    _observations_from_rows,
    commit_next_tick,
    load_runtime,
    resume_session_transaction,
    start_session_transaction,
    store_delivery,
)

from . import support
from .support import DatabaseUrls, assert_error, connected, wait_for_ready
from .test_runner_db import (
    OWNERSHIP_LOCK_KEY,
    _assert_contiguous_ids,
    _event_ids,
    _events,
    all_session_rows,
    assert_checkpoint_tuple,
    semantic_state,
    session_state,
)

pytestmark = pytest.mark.integration

SPEED = 120
LOCK_KEY_HIGH = OWNERSHIP_LOCK_KEY >> 32
LOCK_KEY_LOW = OWNERSHIP_LOCK_KEY & 0xFFFFFFFF
TARGET_VERSION = "SYN-1.5.0"


# --------------------------------------------------------------------------------------
# Disposable database and common row readers
# --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def correction_urls(db_urls: DatabaseUrls, database_ready: DatabaseUrls) -> Iterator[DatabaseUrls]:
    """A database of its own, so no other module's API server can own these sessions."""

    database = support.derived_database_name(db_urls, "runner_resilience")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        support.bootstrap_session_database(urls)
        yield urls
    finally:
        support.drop_database(db_urls, database)


@pytest.fixture(autouse=True)
def correction_database(correction_urls: DatabaseUrls) -> Iterator[DatabaseUrls]:
    support.reset_database(correction_urls)
    yield correction_urls


def _run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


@contextlib.asynccontextmanager
async def _app_pool(urls: DatabaseUrls):
    pool = ApplicationPool(urls.app.render_as_string(hide_password=False))
    try:
        yield pool
    finally:
        await pool.dispose()


def _state(urls: DatabaseUrls, session_id: UUID) -> dict[str, Any]:
    async def scenario() -> dict[str, Any]:
        async with connected(urls.owner_dsn) as conn:
            return await session_state(conn, session_id)

    return _run(scenario())


def _states(urls: DatabaseUrls, session_ids: list[UUID]) -> dict[UUID, dict[str, Any]]:
    async def scenario() -> dict[UUID, dict[str, Any]]:
        async with connected(urls.owner_dsn) as conn:
            return {sid: await session_state(conn, sid) for sid in session_ids}

    return _run(scenario())


def _rows(urls: DatabaseUrls, session_id: UUID) -> dict[str, list[dict[str, Any]]]:
    async def scenario() -> dict[str, list[dict[str, Any]]]:
        async with connected(urls.owner_dsn) as conn:
            return await all_session_rows(conn, session_id)

    return _run(scenario())


def _semantic(urls: DatabaseUrls, session_id: UUID) -> dict[str, Any]:
    async def scenario() -> dict[str, Any]:
        async with connected(urls.owner_dsn) as conn:
            return await semantic_state(conn, session_id)

    return _run(scenario())


def _events_of(urls: DatabaseUrls, session_id: UUID) -> list[dict[str, Any]]:
    async def scenario() -> list[dict[str, Any]]:
        async with connected(urls.owner_dsn) as conn:
            return await _events(conn, session_id)

    return _run(scenario())


def _epoch(urls: DatabaseUrls) -> int:
    async def scenario() -> int:
        async with connected(urls.owner_dsn) as conn:
            return int(await conn.fetchval("SELECT epoch FROM runner.runner_ownership"))

    return _run(scenario())


def _execute(urls: DatabaseUrls, statement: str, *args: object) -> None:
    async def scenario() -> None:
        async with connected(urls.owner_dsn) as conn:
            await conn.execute(statement, *args)

    _run(scenario())


def _admin_execute(urls: DatabaseUrls, statement: str, *args: object) -> None:
    async def scenario() -> None:
        async with connected(urls.admin_dsn) as conn:
            await conn.execute(statement, *args)

    _run(scenario())


def _create_case_session(
    client: httpx.Client, case: str, *, code: str, speed: int | str = SPEED
) -> tuple[dict[str, Any], dict[str, Any]]:
    vehicle = support.create_vehicle(client, code=code)
    scenario = support.scenario_id_by_slug(client, case)
    return vehicle, support.create_session(client, vehicle["id"], scenario, speed=speed)


def _state_label(runner: dict[str, Any]) -> str:
    return f"{runner['runner_state']}/{runner['pause_reason']} at sim_ms={runner['sim_ms']}"


def _wait_for_running(
    urls: DatabaseUrls,
    session_ids: list[UUID],
    *,
    minimum_events: int = 0,
    timeout: float = 20.0,
) -> dict[UUID, dict[str, Any]]:
    deadline = time.monotonic() + timeout
    last: dict[UUID, dict[str, Any]] = {}
    while time.monotonic() < deadline:
        last = _states(urls, session_ids)
        if all(
            state["runner"]["runner_state"] == "RUNNING" and state["event_max"] >= minimum_events
            for state in last.values()
        ):
            return last
        time.sleep(0.03)
    raise AssertionError(
        f"sessions did not reach RUNNING with {minimum_events} events within {timeout}s: "
        f"{ {str(sid): _state_label(state['runner']) for sid, state in last.items()} }"
    )


def _wait_for_telemetry(
    urls: DatabaseUrls, session_ids: list[UUID], *, minimum: int, timeout: float = 20.0
) -> None:
    deadline = time.monotonic() + timeout
    last: dict[UUID, dict[str, Any]] = {}
    while time.monotonic() < deadline:
        last = _states(urls, session_ids)
        if all(state["telemetry_count"] >= minimum for state in last.values()):
            return
        time.sleep(0.03)
    raise AssertionError(
        f"sessions did not store {minimum} telemetry samples within {timeout}s: "
        f"{ {str(sid): state['telemetry_count'] for sid, state in last.items()} }"
    )


def _wait_for_all_finished(
    urls: DatabaseUrls, session_ids: list[UUID], *, timeout: float, context: str
) -> dict[UUID, dict[str, Any]]:
    deadline = time.monotonic() + timeout
    last: dict[UUID, dict[str, Any]] = {}
    while time.monotonic() < deadline:
        last = _states(urls, session_ids)
        for sid, state in last.items():
            runner = state["runner"]
            if runner["runner_state"] == "RESTART_PAUSED":
                raise AssertionError(
                    f"{context}: session {sid} was paused ({runner['pause_reason']}) "
                    f"instead of continuing: {_state_label(runner)}"
                )
            if runner["runner_state"] == "CANCELLED":
                raise AssertionError(
                    f"{context}: session {sid} was cancelled: {_state_label(runner)}"
                )
        if all(state["runner"]["runner_state"] == "FINISHED" for state in last.values()):
            return last
        time.sleep(0.05)
    raise AssertionError(
        f"{context}: sessions did not finish within {timeout}s: "
        f"{ {str(sid): _state_label(state['runner']) for sid, state in last.items()} }"
    )


def _wait_for_runner_progress(
    urls: DatabaseUrls,
    session_id: UUID,
    previous_sim_ms: int,
    *,
    timeout: float = 15.0,
    context: str = "",
) -> dict[str, Any]:
    """Wait until the session ticks past ``previous_sim_ms``; a pause is a failure."""

    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = _state(urls, session_id)
        runner = last["runner"]
        if runner["runner_state"] == "RESTART_PAUSED":
            raise AssertionError(
                f"{context}: session {session_id} was paused instead of continuing: "
                f"{_state_label(runner)}"
            )
        if runner["runner_state"] in {"FINISHED", "CANCELLED"}:
            return last
        if runner["sim_ms"] > previous_sim_ms:
            return last
        time.sleep(0.03)
    raise AssertionError(
        f"{context}: session {session_id} did not advance past sim_ms={previous_sim_ms} "
        f"within {timeout}s: {_state_label(last['runner'])}"
    )


def _wait_for_all_progress(
    urls: DatabaseUrls,
    previous: dict[UUID, int],
    *,
    timeout: float = 20.0,
    context: str = "",
) -> dict[UUID, dict[str, Any]]:
    deadline = time.monotonic() + timeout
    last: dict[UUID, dict[str, Any]] = {}
    while time.monotonic() < deadline:
        last = _states(urls, list(previous))
        for sid, state in last.items():
            runner = state["runner"]
            if runner["runner_state"] == "RESTART_PAUSED":
                raise AssertionError(
                    f"{context}: session {sid} was paused instead of continuing: "
                    f"{_state_label(runner)}"
                )
        if all(
            state["runner"]["runner_state"] in {"FINISHED", "CANCELLED"}
            or state["runner"]["sim_ms"] > previous[sid]
            for sid, state in last.items()
        ):
            return last
        time.sleep(0.03)
    raise AssertionError(
        f"{context}: sessions did not advance after the loss: "
        f"{ {str(sid): _state_label(state['runner']) for sid, state in last.items()} }"
    )


def _wait_for_pause_after_resume(
    urls: DatabaseUrls,
    session_id: UUID,
    *,
    paused_sim_ms: int,
    timeout: float = 12.0,
) -> dict[str, Any]:
    """A resumed unreadable session ends paused, never running ahead of its second."""

    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = _state(urls, session_id)
        runner = last["runner"]
        if (
            runner["runner_state"] == "RESTART_PAUSED"
            and runner["pause_reason"] == "STATE_UNREADABLE"
        ):
            return last
        if runner["runner_state"] == "FINISHED":
            raise AssertionError(
                f"session {session_id} finished after it was resumed from unreadable state"
            )
        if runner["sim_ms"] > paused_sim_ms:
            raise AssertionError(
                f"session {session_id} kept running after it was resumed from unreadable state: "
                f"{_state_label(runner)}"
            )
        time.sleep(0.03)
    raise AssertionError(
        f"session {session_id} did not end RESTART_PAUSED/STATE_UNREADABLE within {timeout}s: "
        f"{_state_label(last['runner'])}"
    )


# --------------------------------------------------------------------------------------
# Database helpers for the ownership lock, role connections and backends
# --------------------------------------------------------------------------------------


async def _lock_pids(urls: DatabaseUrls) -> list[int]:
    async with connected(urls.owner_dsn) as conn:
        rows = await conn.fetch(
            "SELECT l.pid FROM pg_locks AS l JOIN pg_stat_activity AS a ON a.pid = l.pid "
            "WHERE l.locktype = 'advisory' AND l.objsubid = 1 AND l.granted "
            "AND l.classid::bigint = $1 AND l.objid::bigint = $2 "
            "AND a.datname = current_database()",
            LOCK_KEY_HIGH,
            LOCK_KEY_LOW,
        )
        return [int(row["pid"]) for row in rows]


def _lock_holder_pid(urls: DatabaseUrls) -> int:
    pids = _run(_lock_pids(urls))
    assert len(pids) == 1, (
        f"expected exactly one ownership-lock backend in this database, saw {pids}"
    )
    return pids[0]


async def _terminate_backend(urls: DatabaseUrls, pid: int) -> bool:
    async with connected(urls.admin_dsn) as conn:
        return bool(await conn.fetchval("SELECT pg_terminate_backend($1)", pid))


def _terminate(urls: DatabaseUrls, pid: int) -> bool:
    return bool(_run(_terminate_backend(urls, pid)))


async def _wait_backend_gone(urls: DatabaseUrls, pid: int, *, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        async with connected(urls.admin_dsn) as conn:
            present = await conn.fetchval("SELECT 1 FROM pg_stat_activity WHERE pid = $1", pid)
        if present is None:
            return
        await asyncio.sleep(0.01)
    raise AssertionError(f"backend {pid} was still listed after {timeout}s")


async def _application_login_works(urls: DatabaseUrls) -> bool:
    try:
        async with connected(urls.app_dsn, timeout=5.0) as conn:
            return bool(await conn.fetchval("SELECT 1") == 1)
    except Exception:
        return False


async def _cut_application_connections(
    urls: DatabaseUrls, lock_pid: int, *, refused_seconds: float
) -> None:
    """End every application backend except the lock holder, and refuse new ones.

    The role limit is lifted again in ``finally``.  The lock backend is never touched.
    """

    async with connected(urls.admin_dsn) as conn:
        await conn.execute("ALTER ROLE ota_app CONNECTION LIMIT 1")
        try:
            rows = await conn.fetch(
                "SELECT pid FROM pg_stat_activity WHERE usename = 'ota_app' "
                "AND datname = current_database()"
            )
            for row in rows:
                pid = int(row["pid"])
                if pid != lock_pid:
                    await conn.fetchval("SELECT pg_terminate_backend($1)", pid)
            # A terminated backend needs a moment to leave pg_stat_activity.  Wait
            # until only the ownership lock connection remains in this database.
            deadline = time.monotonic() + 3.0
            while True:
                remaining = await conn.fetch(
                    "SELECT pid FROM pg_stat_activity WHERE usename = 'ota_app' "
                    "AND datname = current_database()"
                )
                remaining_pids = sorted(int(row["pid"]) for row in remaining)
                if remaining_pids == [lock_pid]:
                    break
                assert lock_pid in remaining_pids, (
                    f"the ownership lock backend {lock_pid} disappeared during the cut: "
                    f"{remaining_pids}"
                )
                assert time.monotonic() < deadline, (
                    f"application connections survived the cut: {remaining_pids}"
                )
                await asyncio.sleep(0.005)
            # The role limit is real while the lock holder lives: a new login is refused.
            assert not await _application_login_works(urls), (
                "a new ota_app connection was accepted during the refused window"
            )
            await asyncio.sleep(refused_seconds)
        finally:
            await conn.execute("ALTER ROLE ota_app CONNECTION LIMIT -1")
    assert await _application_login_works(urls), (
        "ota_app could not log in again after the connection limit was lifted"
    )


# --------------------------------------------------------------------------------------
# Short loss of connections
# --------------------------------------------------------------------------------------


INFLIGHT_SLEEP_DDL = """
CREATE TABLE IF NOT EXISTS private.ota_test_delay (
    session_id uuid PRIMARY KEY
);
GRANT SELECT ON private.ota_test_delay TO ota_app;
CREATE OR REPLACE FUNCTION private.ota_test_delay_commit() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM private.ota_test_delay WHERE session_id = NEW.session_id) THEN
        PERFORM pg_sleep(30);
    END IF;
    RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS ota_test_delay_commit ON private.session_checkpoints;
CREATE CONSTRAINT TRIGGER ota_test_delay_commit
AFTER UPDATE ON private.session_checkpoints
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW EXECUTE FUNCTION private.ota_test_delay_commit();
"""

DROP_INFLIGHT_SLEEP_DDL = """
DROP TRIGGER IF EXISTS ota_test_delay_commit ON private.session_checkpoints;
DROP FUNCTION IF EXISTS private.ota_test_delay_commit();
DROP TABLE IF EXISTS private.ota_test_delay;
"""


async def _wait_sleeping_commit(urls: DatabaseUrls, *, timeout: float = 25.0) -> int:
    """The pid of the application backend sleeping inside its COMMIT."""

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        async with connected(urls.admin_dsn) as conn:
            row = await conn.fetchrow(
                "SELECT pid FROM pg_stat_activity WHERE datname = current_database() "
                "AND usename = 'ota_app' AND state = 'active' AND wait_event = 'PgSleep' "
                "AND ltrim(query) LIKE 'COMMIT%'"
            )
        if row is not None:
            return int(row["pid"])
        await asyncio.sleep(0.01)
    raise AssertionError(f"no application backend slept inside COMMIT within {timeout}s")


async def _run_references(urls: DatabaseUrls, session_ids: list[UUID]) -> None:
    """Tick the reference sessions to their end with the real store code, in-process."""

    async with _app_pool(urls) as pool, connected(urls.owner_dsn) as owner:
        epoch = int(await owner.fetchval("SELECT epoch FROM runner.runner_ownership"))

        async def run_one(session_id: UUID) -> None:
            loaded = await start_session_transaction(pool, session_id=session_id, owner_epoch=epoch)
            runtime = loaded.runtime
            assert runtime is not None
            while True:
                written = await commit_next_tick(pool, runtime)
                if written.finished:
                    return

        await asyncio.gather(*(run_one(session_id) for session_id in session_ids))


def test_short_connection_loss_and_cut_connections_do_not_pause_running_sessions(
    correction_urls: DatabaseUrls, tmp_path: Path
) -> None:
    urls = correction_urls
    log_path = tmp_path / "connection-loss.log"
    server = support.start_api_server(urls, log_path)
    client = httpx.Client(base_url=server.api_url, timeout=30.0)
    delay_installed = False
    role_limit_changed = False
    try:
        _execute(urls, INFLIGHT_SLEEP_DDL)
        delay_installed = True

        # A session whose COMMIT is cut twice at the same simulated second: the first
        # error must not count, and the retry at the same second must not either.
        inflight_vehicle, inflight = _create_case_session(
            client, "actual_stall", code="SYN-LOSS-INFLIGHT"
        )
        inflight_id = UUID(inflight["id"])
        reference_ids: dict[str, str] = {
            "inflight": support.create_session(
                client,
                inflight_vehicle["id"],
                support.scenario_id_by_slug(client, "actual_stall"),
                speed=SPEED,
            )["id"]
        }

        loss_ids: dict[str, UUID] = {}
        for case, code in (
            ("healthy", "SYN-LOSS-HEALTHY"),
            ("actual_stall", "SYN-LOSS-STALL"),
            ("stale_display", "SYN-LOSS-STALE"),
        ):
            vehicle, session = _create_case_session(client, case, code=code)
            loss_ids[case] = UUID(session["id"])
            reference_ids[case] = support.create_session(
                client,
                vehicle["id"],
                support.scenario_id_by_slug(client, case),
                speed=SPEED,
            )["id"]

        for session_id in [inflight_id, *loss_ids.values()]:
            response = client.post(f"/sessions/{session_id}/start")
            assert response.status_code == 200, response.text
        # Arm the commit delay only after the t=0 start transaction has returned: the
        # start transaction writes the checkpoint with an UPDATE as well.
        _execute(
            urls,
            "INSERT INTO private.ota_test_delay (session_id) VALUES ($1)",
            inflight_id,
        )

        # First cut: the next tick sleeps inside COMMIT and its backend is terminated.
        first_pid = _run(_wait_sleeping_commit(urls))
        first_sim = _state(urls, inflight_id)["runner"]["sim_ms"]
        assert _terminate(urls, first_pid) is True
        _run(_wait_backend_gone(urls, first_pid))
        # Second cut: the retry at the very same second sleeps in COMMIT and is cut too.
        second_pid = _run(_wait_sleeping_commit(urls))
        assert second_pid != first_pid
        assert _state(urls, inflight_id)["runner"]["sim_ms"] == first_sim
        assert _terminate(urls, second_pid) is True
        _run(_wait_backend_gone(urls, second_pid))
        _execute(
            urls,
            "DELETE FROM private.ota_test_delay WHERE session_id = $1",
            inflight_id,
        )
        after_kill = _state(urls, inflight_id)["runner"]
        assert after_kill["runner_state"] == "RUNNING", after_kill
        _wait_for_runner_progress(
            urls,
            inflight_id,
            after_kill["sim_ms"],
            timeout=15.0,
            context="after a connection was cut inside COMMIT twice at one second",
        )

        # Short refusal of new connections while the ownership lock connection lives.
        # Four windows: a window can end between two of a session's ticks, so every
        # length of the reproduced range is tried and every miss is retried.
        running_ids = [inflight_id, *loss_ids.values()]
        lock_pid = _lock_holder_pid(urls)
        for refused_seconds in (0.2, 0.15, 0.1, 0.05):
            before = {sid: _state(urls, sid)["runner"]["sim_ms"] for sid in running_ids}
            role_limit_changed = True
            _run(_cut_application_connections(urls, lock_pid, refused_seconds=refused_seconds))
            role_limit_changed = False
            assert _lock_holder_pid(urls) == lock_pid, (
                "the ownership lock connection was lost during the connection cut"
            )
            _wait_for_all_progress(
                urls,
                before,
                timeout=20.0,
                context=f"after {refused_seconds}s without new application connections",
            )

        finished = _wait_for_all_finished(
            urls,
            running_ids,
            timeout=60.0,
            context="after the short connection losses",
        )
        for sid in running_ids:
            events = _events_of(urls, sid)
            kinds = [event["event_type"] for event in events]
            assert "RESTART_PAUSED" not in kinds, (
                f"session {sid} recorded a restart pause after the connection loss: {kinds}"
            )
            assert kinds.count("SESSION_STARTED") == 1
            _assert_contiguous_ids(_event_ids_sync(urls, sid), context="after loss")
        assert finished[inflight_id]["summary"]["observed_outcome"] == "FAILED"
        assert finished[loss_ids["healthy"]]["summary"]["observed_outcome"] == "COMPLETED"
        assert finished[loss_ids["actual_stall"]]["summary"]["observed_outcome"] == "FAILED"
        assert finished[loss_ids["stale_display"]]["summary"]["observed_outcome"] == "COMPLETED"

        # Stop the server, then run the same four sessions without any loss.  Every
        # row they finish with must equal the uninterrupted run, event for event.
        server.stop()
        reference_uuids = [UUID(reference_ids[key]) for key in sorted(reference_ids)]
        _run(_run_references(urls, reference_uuids))
        loss_by_key = {
            "inflight": inflight_id,
            "healthy": loss_ids["healthy"],
            "actual_stall": loss_ids["actual_stall"],
            "stale_display": loss_ids["stale_display"],
        }
        for key, loss_id in loss_by_key.items():
            reference_id = UUID(reference_ids[key])
            assert _semantic(urls, loss_id) == _semantic(urls, reference_id), (
                f"{key}: the run that survived the connection loss differs from the "
                "uninterrupted reference"
            )

        log = log_path.read_text(encoding="utf-8", errors="replace")
        assert "Task exception was never retrieved" not in log, log[-2000:]
        assert "runner: task failed" not in log, log[-2000:]
        assert "runner: takeover failed" not in log, log[-2000:]
    finally:
        if role_limit_changed:
            with contextlib.suppress(Exception):
                _admin_execute(urls, "ALTER ROLE ota_app CONNECTION LIMIT -1")
        client.close()
        server.stop()
        if delay_installed:
            with contextlib.suppress(Exception):
                _execute(urls, DROP_INFLIGHT_SLEEP_DDL)


def _event_ids_sync(urls: DatabaseUrls, session_id: UUID) -> list[int]:
    async def scenario() -> list[int]:
        async with connected(urls.owner_dsn) as conn:
            return await _event_ids(conn, session_id)

    return _run(scenario())


# --------------------------------------------------------------------------------------
# Readiness must confirm ownership at the time of the answer
# --------------------------------------------------------------------------------------


def _health_ready(base_url: str, *, timeout: float = 10.0) -> httpx.Response:
    return httpx.get(base_url.rstrip("/") + "/api/v1/health/ready", timeout=timeout)


def test_readiness_never_answers_200_once_the_ownership_lock_backend_is_gone(
    correction_urls: DatabaseUrls, tmp_path: Path
) -> None:
    urls = correction_urls
    server = support.start_api_server(urls, tmp_path / "readiness-ownership.log")
    client = httpx.Client(base_url=server.api_url, timeout=30.0)
    try:
        assert wait_for_ready(server.base_url, expected_status=200, timeout=20.0)
        attempts = 0
        confirmed_503 = 0
        stale: tuple[int, httpx.Response, list[int]] | None = None
        while attempts < 8 and confirmed_503 < 3:
            attempts += 1
            assert (
                wait_for_ready(server.base_url, expected_status=200, timeout=25.0).status_code
                == 200
            )
            # Keep both pools and the lock connection warm before the cut.
            for _ in range(2):
                assert client.get("/scenarios").status_code == 200
                assert client.get("/sessions").status_code == 200
            assert client.get("/health/ready").status_code == 200
            lock_pid = _lock_holder_pid(urls)
            assert _terminate(urls, lock_pid) is True
            outcome = _run(_wait_old_lock_gone(urls, lock_pid))
            if outcome == "reacquired":
                # Ownership was taken again before the cut could be observed as a gap.
                continue
            response = _health_ready(server.base_url)
            lock_after = _run(_lock_pids(urls))
            if response.status_code == 200:
                if not lock_after:
                    stale = (lock_pid, response, lock_after)
                    break
                # A new lock holder exists; the 200 is not known to be stale.
                continue
            assert response.status_code == 503, (
                f"/health/ready answered {response.status_code} while ownership was gone: "
                f"{response.text[:400]}"
            )
            assert_error(response, 503, "DATABASE_UNAVAILABLE")
            confirmed_503 += 1
            assert (
                wait_for_ready(server.base_url, expected_status=200, timeout=25.0).status_code
                == 200
            )
            new_pids = _run(_lock_pids(urls))
            assert len(new_pids) == 1, f"ownership was not taken again: {new_pids}"
            assert client.get("/sessions").status_code == 200
        if stale is not None:
            lock_pid, response, lock_after = stale
            raise AssertionError(
                "GET /health/ready answered 200 after the ownership-lock backend "
                f"{lock_pid} was gone and while no backend held the lock "
                f"(lock pids after the answer: {lock_after}): {response.text[:300]}"
            )
        assert confirmed_503 >= 3, (
            f"only {confirmed_503} of {attempts} ownership-loss checks freshly returned "
            "503; the others raced with reacquisition"
        )
    finally:
        client.close()
        server.stop()


async def _wait_old_lock_gone(urls: DatabaseUrls, old_pid: int) -> str:
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        pids = await _lock_pids(urls)
        if not pids:
            return "gone"
        if old_pid not in pids:
            return "reacquired"
        await asyncio.sleep(0.005)
    raise AssertionError(f"the ownership-holder backend {old_pid} was still listed")


# --------------------------------------------------------------------------------------
# Damaged event cursor: one session is taken out; everyone else continues
# --------------------------------------------------------------------------------------


def _wait_ready_response(base_url: str, *, timeout: float) -> httpx.Response | None:
    deadline = time.monotonic() + timeout
    last: httpx.Response | None = None
    while time.monotonic() < deadline:
        try:
            last = _health_ready(base_url)
            if last.status_code == 200:
                return last
        except httpx.HTTPError:
            last = None
        time.sleep(0.1)
    return last


def test_a_damaged_event_cursor_takes_out_only_that_session_and_resume_keeps_it_out(
    correction_urls: DatabaseUrls, tmp_path: Path
) -> None:
    urls = correction_urls
    first_log = tmp_path / "before-damage.log"
    second_log = tmp_path / "after-damage.log"
    server_a = support.start_api_server(urls, first_log)
    server_b: support.ApiServer | None = None
    client_a = httpx.Client(base_url=server_a.api_url, timeout=30.0)
    client_b: httpx.Client | None = None
    try:
        _, damaged = _create_case_session(client_a, "healthy", code="SYN-DAMAGED")
        _, healthy = _create_case_session(client_a, "healthy", code="SYN-HEALTHY")
        _, paused_damaged = _create_case_session(
            client_a, "stale_display", code="SYN-PAUSED-DAMAGED"
        )
        damaged_id = UUID(damaged["id"])
        healthy_id = UUID(healthy["id"])
        paused_id = UUID(paused_damaged["id"])
        for session_id in (damaged_id, healthy_id, paused_id):
            response = client_a.post(f"/sessions/{session_id}/start")
            assert response.status_code == 200, response.text
        _wait_for_running(urls, [damaged_id, healthy_id, paused_id], minimum_events=5, timeout=20.0)

        # Graceful stop: the three rows stay RUNNING, so the next server must handle them.
        server_a.stop()
        for session_id in (damaged_id, healthy_id, paused_id):
            assert _state(urls, session_id)["runner"]["runner_state"] == "RUNNING"

        _execute(
            urls,
            "UPDATE runner.runner_states SET last_event_id = 1 WHERE session_id = $1",
            damaged_id,
        )
        _execute(
            urls,
            "UPDATE runner.runner_states SET runner_state = 'RESTART_PAUSED', "
            "pause_reason = 'BACKEND_RESTART', last_event_id = 1 WHERE session_id = $1",
            paused_id,
        )
        old_epoch = _epoch(urls)
        damaged_before = _rows(urls, damaged_id)
        healthy_before = _rows(urls, healthy_id)
        paused_before = _rows(urls, paused_id)
        for session_id in (damaged_id, paused_id):
            state = _state(urls, session_id)
            assert state["runner"]["last_event_id"] == 1
            assert state["event_max"] >= 2, "the damaged cursor must be below the highest id"

        server_b = support.start_api_server(urls, second_log, wait_ready=False, timeout=45.0)
        ready = _wait_ready_response(server_b.base_url, timeout=10.0)
        if ready is None or ready.status_code != 200:
            raise AssertionError(
                "the new owner never became ready after one RUNNING session had a "
                "damaged event cursor (last_event_id=1); last /health/ready="
                f"{None if ready is None else (ready.status_code, ready.text[:200])}; "
                f"epoch {old_epoch}->{_epoch(urls)}; server log:\n"
                f"{second_log.read_text(encoding='utf-8', errors='replace')[-2500:]}"
            )
        client_b = httpx.Client(base_url=server_b.api_url, timeout=30.0)
        new_epoch = _epoch(urls)
        assert new_epoch == old_epoch + 1

        # The damaged RUNNING session is paused as unreadable without changing anything
        # else: no event number is written into a log whose numbers do not fit.
        damaged_after = _rows(urls, damaged_id)
        expected_damaged = json.loads(json.dumps(damaged_before))
        expected_damaged["runner"][0]["runner_state"] = "RESTART_PAUSED"
        expected_damaged["runner"][0]["pause_reason"] = "STATE_UNREADABLE"
        assert damaged_after == expected_damaged, (
            "the damaged session changed beyond runner_state and pause_reason"
        )
        assert damaged_after["runner"][0]["last_event_id"] == 1
        assert damaged_after["runner"][0]["owner_epoch"] == old_epoch
        assert "RESTART_PAUSED" not in [event["event_type"] for event in damaged_after["events"]]

        # A healthy RUNNING session is taken over normally, with one pause event.
        healthy_after = _rows(urls, healthy_id)
        healthy_runner = healthy_after["runner"][0]
        healthy_paused_sim = healthy_before["runner"][0]["sim_ms"]
        assert healthy_runner["runner_state"] == "RESTART_PAUSED"
        assert healthy_runner["pause_reason"] == "BACKEND_RESTART"
        assert healthy_runner["owner_epoch"] == new_epoch
        assert healthy_runner["sim_ms"] == healthy_paused_sim
        assert healthy_runner["last_event_id"] == (healthy_before["runner"][0]["last_event_id"] + 1)
        for table in (
            "checkpoint",
            "telemetry",
            "findings",
            "transitions",
            "summary",
            "truth",
            "config",
            "session",
        ):
            assert healthy_after[table] == healthy_before[table], table
        assert healthy_after["events"][:-1] == healthy_before["events"]
        takeover_event = healthy_after["events"][-1]
        assert takeover_event["event_type"] == "RESTART_PAUSED"
        assert takeover_event["sim_ms"] == healthy_paused_sim
        assert takeover_event["payload"] == {
            "reason": "BACKEND_RESTART",
            "previous_state": "RUNNING",
        }
        _assert_contiguous_ids(
            [event["event_id"] for event in healthy_after["events"]],
            context="healthy takeover",
        )
        assert _rows(urls, paused_id) == paused_before, (
            "a session that was already paused changed during the takeover"
        )
        assert client_b.get("/health/ready").status_code == 200
        assert client_b.get("/sessions").status_code == 200

        # Resuming the cursor-damaged paused session is a normal 200 and returns it to
        # RESTART_PAUSED/STATE_UNREADABLE, still with no new event and no other change.
        response = client_b.post(f"/sessions/{paused_id}/resume")
        assert response.status_code == 200, response.text
        _wait_for_pause_after_resume(
            urls,
            paused_id,
            paused_sim_ms=paused_before["runner"][0]["sim_ms"],
        )
        expected_paused = json.loads(json.dumps(paused_before))
        expected_paused["runner"][0]["pause_reason"] = "STATE_UNREADABLE"
        paused_after = _rows(urls, paused_id)
        assert paused_after == expected_paused, (
            "resuming the damaged paused session wrote an event or changed its rows"
        )
        assert len(paused_after["events"]) == len(paused_before["events"])
        assert paused_after["runner"][0]["last_event_id"] == 1

        # The RUNNING damaged session takes the same route, with the same outcome.
        response = client_b.post(f"/sessions/{damaged_id}/resume")
        assert response.status_code == 200, response.text
        _wait_for_pause_after_resume(
            urls,
            damaged_id,
            paused_sim_ms=damaged_before["runner"][0]["sim_ms"],
        )
        assert _rows(urls, damaged_id) == expected_damaged, (
            "resuming the damaged RUNNING session wrote an event or changed its rows"
        )
        assert client_b.get("/health/ready").status_code == 200

        # A healthy paused session still resumes and advances normally.
        response = client_b.post(f"/sessions/{healthy_id}/resume")
        assert response.status_code == 200, response.text
        _wait_for_runner_progress(
            urls,
            healthy_id,
            healthy_paused_sim,
            timeout=20.0,
            context="after resuming the healthy session a damaged session was paused",
        )
    finally:
        if client_b is not None:
            client_b.close()
        client_a.close()
        if server_b is not None:
            server_b.stop()
        server_a.stop()


# --------------------------------------------------------------------------------------
# A missing report and the audit rows of the delivery function
# --------------------------------------------------------------------------------------


async def _remove_one_report_and_store_audit_rows(
    urls: DatabaseUrls, missing_id: UUID, audit_id: UUID
) -> None:
    async with _app_pool(urls) as pool, connected(urls.owner_dsn) as owner:
        deleted = await owner.fetchval(
            "DELETE FROM observed.telemetry_samples WHERE session_id = $1 "
            "AND source_sequence = (SELECT min(source_sequence) "
            "FROM observed.telemetry_samples WHERE session_id = $1) "
            "RETURNING source_sequence",
            missing_id,
        )
        assert deleted is not None, "no telemetry row was removed from the missing session"

        rows = await owner.fetch(
            "SELECT * FROM observed.telemetry_samples WHERE session_id = $1 "
            "ORDER BY delivered_sim_ms, source_sequence, source_sim_ms",
            audit_id,
        )
        vehicle = await owner.fetchrow(
            "SELECT v.synthetic_code, v.profile FROM runner.update_sessions AS s "
            "JOIN observed.vehicles AS v ON v.id = s.vehicle_id WHERE s.id = $1",
            audit_id,
        )
        assert vehicle is not None
        snapshots = _observations_from_rows(
            list(rows), code=vehicle["synthetic_code"], profile=vehicle["profile"]
        )
        latest: ObservedSnapshot = snapshots[-1]
        accepted_sequence = latest.source_sequence
        accepted_source_sim_ms = latest.source_sim_ms
        paused_sim_ms = int(
            await owner.fetchval(
                "SELECT sim_ms FROM runner.runner_states WHERE session_id = $1",
                audit_id,
            )
        )
        late = latest.model_copy(
            update={
                "source_sequence": 999_999,
                "source_sim_ms": 1_000,
                "delivered_sim_ms": paused_sim_ms,
            }
        )
        async with pool.begin() as conn:
            duplicate_outcome = await store_delivery(
                conn,
                audit_id,
                latest,
                last_accepted_sequence=accepted_sequence,
                last_accepted_source_sim_ms=accepted_source_sim_ms,
            )
            late_outcome = await store_delivery(
                conn,
                audit_id,
                late,
                last_accepted_sequence=accepted_sequence,
                last_accepted_source_sim_ms=accepted_source_sim_ms,
            )
        assert duplicate_outcome == "duplicate", duplicate_outcome
        assert late_outcome == "late", late_outcome


def test_a_missing_report_is_state_unreadable_but_late_and_repeated_audit_rows_are_not(
    correction_urls: DatabaseUrls, tmp_path: Path
) -> None:
    urls = correction_urls
    server = support.start_api_server(urls, tmp_path / "missing-report.log")
    client = httpx.Client(base_url=server.api_url, timeout=30.0)
    try:
        _, missing = _create_case_session(client, "healthy", code="SYN-MISSING-REPORT")
        _, audit = _create_case_session(client, "actual_stall", code="SYN-AUDIT-ROWS")
        missing_id = UUID(missing["id"])
        audit_id = UUID(audit["id"])
        for session_id in (missing_id, audit_id):
            response = client.post(f"/sessions/{session_id}/start")
            assert response.status_code == 200, response.text
        _wait_for_running(urls, [missing_id, audit_id], timeout=15.0)
        _wait_for_telemetry(urls, [missing_id, audit_id], minimum=6, timeout=20.0)

        # Pause both rows; the next tick of each task is rejected and nothing more is
        # stored by the runner until the explicit resume.
        for session_id in (missing_id, audit_id):
            _execute(
                urls,
                "UPDATE runner.runner_states SET runner_state = 'RESTART_PAUSED', "
                "pause_reason = 'TEST_PAUSE' WHERE session_id = $1",
                session_id,
            )
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            paused_states = _states(urls, [missing_id, audit_id])
            if all(
                state["runner"]["runner_state"] == "RESTART_PAUSED"
                for state in paused_states.values()
            ):
                break
            time.sleep(0.03)
        else:
            raise AssertionError("the two sessions did not show the SQL pause")

        _run(_remove_one_report_and_store_audit_rows(urls, missing_id, audit_id))
        missing_before = _state(urls, missing_id)
        audit_before = _state(urls, audit_id)
        missing_memory_count = missing_before["checkpoint"]["delivery_state"]["delivered_count"]
        audit_memory_count = audit_before["checkpoint"]["delivery_state"]["delivered_count"]
        assert missing_before["telemetry_count"] == missing_memory_count - 1
        assert audit_before["telemetry_count"] == audit_memory_count + 1, (
            "the late audit row must be stored without being counted as accepted"
        )
        assert audit_before["summary"]["duplicate_count"] == 1
        assert audit_before["summary"]["late_count"] == 1

        missing_paused_sim = missing_before["runner"]["sim_ms"]
        response = client.post(f"/sessions/{missing_id}/resume")
        assert response.status_code == 200, response.text
        response = client.post(f"/sessions/{audit_id}/resume")
        assert response.status_code == 200, response.text

        # The session with one accepted report missing is taken out as unreadable...
        missing_after = _wait_for_pause_after_resume(
            urls, missing_id, paused_sim_ms=missing_paused_sim, timeout=12.0
        )
        missing_events = _events_of(urls, missing_id)
        assert [event["event_type"] for event in missing_events[-2:]] == [
            "SESSION_RESUMED",
            "RESTART_PAUSED",
        ], [event["event_type"] for event in missing_events[-4:]]
        assert missing_events[-1]["payload"]["reason"] == "STATE_UNREADABLE"
        assert missing_events[-1]["sim_ms"] == missing_paused_sim
        assert missing_after["event_count"] == missing_before["event_count"] + 2
        assert missing_after["runner"]["sim_ms"] == missing_paused_sim
        assert missing_after["checkpoint"] == missing_before["checkpoint"]
        assert missing_after["telemetry_count"] == missing_before["telemetry_count"]
        assert missing_after["runner"]["pause_reason"] == "STATE_UNREADABLE"

        # ... while the session that only received a repeated and a late audit report
        # loads normally and runs to its finish.
        audit_final = _wait_for_all_finished(
            urls, [audit_id], timeout=35.0, context="after late and repeated audit rows"
        )[audit_id]
        audit_events = _events_of(urls, audit_id)
        audit_kinds = [event["event_type"] for event in audit_events]
        assert "RESTART_PAUSED" not in audit_kinds
        assert audit_kinds.count("SESSION_RESUMED") == 1
        assert audit_kinds.count("SESSION_FINISHED") == 1
        assert audit_final["runner"]["stop_reason"] == "TRANSFER_TIMEOUT"
        assert audit_final["summary"]["observed_outcome"] == "FAILED"
        assert audit_final["summary"]["duplicate_count"] == 1
        assert audit_final["summary"]["late_count"] == 1
        assert audit_final["runner"]["sim_ms"] == 740_000
        assert_checkpoint_tuple(audit_final)
        _assert_contiguous_ids(
            [event["event_id"] for event in audit_events], context="audit rows final"
        )
    finally:
        client.close()
        server.stop()


# --------------------------------------------------------------------------------------
# start on a session whose stored configuration or policy cannot be read
# --------------------------------------------------------------------------------------


def test_start_of_a_session_with_unreadable_configuration_is_a_safe_conflict(
    correction_urls: DatabaseUrls, tmp_path: Path
) -> None:
    urls = correction_urls
    server = support.start_api_server(urls, tmp_path / "start-unreadable.log")
    client = httpx.Client(base_url=server.api_url, timeout=30.0)
    try:
        scenario = support.scenario_id_by_slug(client, "healthy")

        # (a) The session's simulation configuration row is gone.
        vehicle = support.create_vehicle(client, code="SYN-START-NOCONFIG")
        session = support.create_session(client, vehicle["id"], scenario, speed=SPEED)
        session_id = UUID(session["id"])
        _execute(
            urls,
            "DELETE FROM private.simulation_configs WHERE session_id = $1",
            session_id,
        )
        before = support.snapshot_database(urls)
        response = client.post(f"/sessions/{session_id}/start")
        assert_error(response, 409, "CONFLICT")
        assert support.snapshot_database(urls) == before, (
            "a refused start stored or changed database rows"
        )
        state = _state(urls, session_id)
        assert state["runner"]["runner_state"] == "CREATED"
        assert state["runner"]["sim_ms"] == 0
        assert state["event_count"] == state["event_max"] == 1
        assert state["checkpoint"] is None
        assert state["telemetry_count"] == 0
        assert state["finding_count"] == 0
        assert [event["event_type"] for event in _events_of(urls, session_id)] == [
            "SESSION_CREATED"
        ]

        # (b) The session points at another policy hash than the loaded policy.
        vehicle = support.create_vehicle(client, code="SYN-START-POLICY")
        session = support.create_session(client, vehicle["id"], scenario, speed=SPEED)
        session_id = UUID(session["id"])
        other_policy = "f" * 64
        _execute(
            urls,
            "INSERT INTO observed.diagnostic_policies (hash, version, canonical_json) "
            "VALUES ($1, 'other', '{}')",
            other_policy,
        )
        _execute(
            urls,
            "UPDATE runner.update_sessions SET policy_hash = $1 WHERE id = $2",
            other_policy,
            session_id,
        )
        before = support.snapshot_database(urls)
        response = client.post(f"/sessions/{session_id}/start")
        assert_error(response, 409, "CONFLICT")
        assert support.snapshot_database(urls) == before, (
            "a refused start stored or changed database rows"
        )
        state = _state(urls, session_id)
        assert state["runner"]["runner_state"] == "CREATED"
        assert state["runner"]["sim_ms"] == 0
        assert state["event_count"] == state["event_max"] == 1
        assert state["checkpoint"] is None
        assert state["telemetry_count"] == 0
        assert state["finding_count"] == 0
        assert [event["event_type"] for event in _events_of(urls, session_id)] == [
            "SESSION_CREATED"
        ]
    finally:
        client.close()
        server.stop()


# --------------------------------------------------------------------------------------
# Safe operator log lines for a runner pause and for a failed takeover
# --------------------------------------------------------------------------------------


def _wait_log_lines(
    log_path: Path,
    predicate: Callable[[str], bool],
    *,
    timeout: float = 10.0,
) -> list[str]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if log_path.exists():
            lines = [
                line
                for line in log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                if predicate(line)
            ]
            if lines:
                return lines
        time.sleep(0.05)
    return []


def test_runner_logs_reason_kind_and_sqlstate_without_sql_or_messages(
    correction_urls: DatabaseUrls, tmp_path: Path
) -> None:
    urls = correction_urls
    first_log = tmp_path / "session-error.log"
    second_log = tmp_path / "takeover-failure.log"
    server_a = support.start_api_server(urls, first_log)
    client_a = httpx.Client(base_url=server_a.api_url, timeout=30.0)
    server_b: support.ApiServer | None = None
    installed: list[str] = []
    try:
        # --- a non-connection tick error: two failures at the same second pause the session
        _, affected = _create_case_session(client_a, "healthy", code="SYN-LOG-SESSION")
        session_id = UUID(affected["id"])
        response = client_a.post(f"/sessions/{session_id}/start")
        assert response.status_code == 200, response.text
        _wait_for_running(urls, [session_id], timeout=15.0)
        sim_marker = uuid4().hex
        _execute(
            urls,
            f"""
CREATE OR REPLACE FUNCTION private.ota_test_fail_telemetry() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.session_id = TG_ARGV[0]::uuid THEN
        RAISE EXCEPTION '%', TG_ARGV[1] USING ERRCODE = 'P0001';
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS ota_test_fail_telemetry ON observed.telemetry_samples;
CREATE TRIGGER ota_test_fail_telemetry BEFORE INSERT ON observed.telemetry_samples
FOR EACH ROW EXECUTE FUNCTION private.ota_test_fail_telemetry(
    '{session_id}', 'tick-message-{sim_marker}');
""",
        )
        installed.append("telemetry")
        deadline = time.monotonic() + 20.0
        paused: dict[str, Any] = {}
        while time.monotonic() < deadline:
            paused = _state(urls, session_id)
            runner = paused["runner"]
            if (
                runner["runner_state"] == "RESTART_PAUSED"
                and runner["pause_reason"] == "SESSION_ERROR"
            ):
                break
            time.sleep(0.03)
        else:
            raise AssertionError(
                f"the trigger did not pause the session: {_state_label(paused['runner'])}"
            )
        paused_sim_ms = paused["runner"]["sim_ms"]
        pause_lines = _wait_log_lines(
            first_log,
            lambda line: str(session_id) in line and "reason=SESSION_ERROR" in line,
            timeout=8.0,
        )
        assert pause_lines, (
            "no runner log line names the session and its SESSION_ERROR pause; log tail:\n"
            f"{first_log.read_text(encoding='utf-8', errors='replace')[-2500:]}"
        )
        pause_line = pause_lines[0]
        pattern = re.compile(
            rf"^runner: paused session_id={re.escape(str(session_id))} sim_ms=(\d+) "
            r"reason=SESSION_ERROR error=(\S+) sqlstate=(\S+)$"
        )
        match = pattern.match(pause_line)
        assert match is not None, f"unexpected pause log line: {pause_line!r}"
        assert int(match.group(1)) == paused_sim_ms, pause_line
        assert match.group(2) not in {"none", "None"}, pause_line
        assert "Error" in match.group(2) or "Exception" in match.group(2), pause_line
        assert match.group(3) == "P0001", pause_line
        assert len(pause_lines) == 1, pause_lines
        first_text = first_log.read_text(encoding="utf-8", errors="replace")
        for forbidden in (
            sim_marker,
            "tick-message",
            "ota_test_fail_telemetry",
            "UPDATE ",
            "INSERT ",
            "SELECT ",
            "DELETE ",
            "Traceback",
            "asyncpg",
        ):
            assert forbidden not in first_text, f"log leaked {forbidden!r}"
        _execute(
            urls, "DROP TRIGGER IF EXISTS ota_test_fail_telemetry ON observed.telemetry_samples"
        )
        installed.remove("telemetry")

        # --- a takeover that fails while writing one session's pause event
        _, running = _create_case_session(client_a, "stale_display", code="SYN-LOG-TAKEOVER")
        running_id = UUID(running["id"])
        response = client_a.post(f"/sessions/{running_id}/start")
        assert response.status_code == 200, response.text
        _wait_for_running(urls, [running_id], minimum_events=3, timeout=15.0)
        takeover_marker = uuid4().hex
        _execute(
            urls,
            f"""
CREATE OR REPLACE FUNCTION private.ota_test_fail_restart_event() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.event_type = 'RESTART_PAUSED' AND NEW.session_id = TG_ARGV[0]::uuid THEN
        RAISE EXCEPTION '%', TG_ARGV[1] USING ERRCODE = 'P0001';
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS ota_test_fail_restart_event ON runner.session_events;
CREATE TRIGGER ota_test_fail_restart_event BEFORE INSERT ON runner.session_events
FOR EACH ROW EXECUTE FUNCTION private.ota_test_fail_restart_event(
    '{running_id}', 'takeover-message-{takeover_marker}');
""",
        )
        installed.append("restart-event")
        running_before = _state(urls, running_id)["runner"]
        running_sim_ms = int(running_before["sim_ms"])

        # A real hard kill: the running row stays RUNNING for the next owner.
        assert server_a.process is not None
        server_a.process.kill()
        server_a.process.wait(timeout=15)
        server_a.stop()

        server_b = support.start_api_server(urls, second_log, wait_ready=False, timeout=45.0)
        failed_lines = _wait_log_lines(
            second_log,
            lambda line: str(running_id) in line and "takeover failed" in line,
            timeout=12.0,
        )
        assert failed_lines, (
            "no runner log line names the session and the failed takeover; log:\n"
            f"{second_log.read_text(encoding='utf-8', errors='replace')[-2500:]}"
        )
        failed_pattern = re.compile(
            rf"^runner: takeover failed session_id={re.escape(str(running_id))} "
            r"sim_ms=(\d+) reason=BACKEND_RESTART error=(\S+) sqlstate=(\S+)$"
        )
        failed_match = failed_pattern.match(failed_lines[0])
        assert failed_match is not None, f"unexpected takeover log line: {failed_lines[0]!r}"
        failed_sim_ms = int(failed_match.group(1))
        # One tick may have committed between reading the row and the SIGKILL; the
        # failed takeover logs the last committed second it actually saw.
        assert failed_sim_ms >= running_sim_ms, failed_lines[0]
        assert failed_match.group(2) not in {"none", "None"}, failed_lines[0]
        assert "Error" in failed_match.group(2) or "Exception" in failed_match.group(2), (
            failed_lines[0]
        )
        assert failed_match.group(3) == "P0001", failed_lines[0]

        # Removing the injected failure lets the next attempt take over and become ready.
        _execute(
            urls, "DROP TRIGGER IF EXISTS ota_test_fail_restart_event ON runner.session_events"
        )
        installed.remove("restart-event")
        assert wait_for_ready(server_b.base_url, expected_status=200, timeout=25.0)
        takeover_state = _state(urls, running_id)["runner"]
        assert takeover_state["runner_state"] == "RESTART_PAUSED"
        assert takeover_state["pause_reason"] == "BACKEND_RESTART"
        assert takeover_state["sim_ms"] == failed_sim_ms
        pause_after_takeover = _wait_log_lines(
            second_log,
            lambda line: (
                f"runner: paused session_id={running_id}" in line
                and "reason=BACKEND_RESTART" in line
                and "error=none" in line
            ),
            timeout=5.0,
        )
        assert pause_after_takeover, (
            "the successful takeover pause was not logged with the session and second"
        )
        second_text = second_log.read_text(encoding="utf-8", errors="replace")
        for forbidden in (
            takeover_marker,
            "takeover-message",
            "ota_test_fail_restart_event",
            "UPDATE ",
            "INSERT ",
            "SELECT ",
            "DELETE ",
            "Traceback",
            "asyncpg",
        ):
            assert forbidden not in second_text, f"log leaked {forbidden!r}"
    finally:
        if "telemetry" in installed:
            with contextlib.suppress(Exception):
                _execute(
                    urls,
                    "DROP TRIGGER IF EXISTS ota_test_fail_telemetry ON observed.telemetry_samples",
                )
        if "restart-event" in installed:
            with contextlib.suppress(Exception):
                _execute(
                    urls,
                    "DROP TRIGGER IF EXISTS ota_test_fail_restart_event ON runner.session_events",
                )
        with contextlib.suppress(Exception):
            _execute(urls, "DROP FUNCTION IF EXISTS private.ota_test_fail_telemetry()")
        with contextlib.suppress(Exception):
            _execute(urls, "DROP FUNCTION IF EXISTS private.ota_test_fail_restart_event()")
        client_a.close()
        if server_b is not None:
            server_b.stop()
        server_a.stop()


# --------------------------------------------------------------------------------------
# The old epoch is fenced out of the first statement of a tick at the same second
# --------------------------------------------------------------------------------------


def test_an_old_epoch_tick_is_rejected_after_the_new_owner_resumed_at_the_same_second(
    correction_urls: DatabaseUrls,
) -> None:
    urls = correction_urls

    async def scenario() -> None:
        async with _app_pool(urls) as pool, connected(urls.owner_dsn) as owner:
            epoch = int(await owner.fetchval("SELECT epoch FROM runner.runner_ownership"))
            async with pool.connect() as conn:
                vehicle_id = (
                    await conn.execute(
                        text("SELECT id FROM observed.vehicles WHERE synthetic_code = :code"),
                        {"code": "SYN-VEH-001"},
                    )
                ).scalar_one()
                scenario_id = (
                    await conn.execute(
                        text("SELECT id FROM private.scenario_presets WHERE slug = :slug"),
                        {"slug": "healthy"},
                    )
                ).scalar_one()
            session_id = await writes.create_session(
                pool,
                vehicle_id=vehicle_id,
                scenario_id=scenario_id,
                target_version=TARGET_VERSION,
                seed=42,
                speed=SPEED,
            )
            loaded = await start_session_transaction(pool, session_id=session_id, owner_epoch=epoch)
            old_runtime = loaded.runtime
            assert old_runtime is not None
            for _ in range(5):
                await commit_next_tick(pool, old_runtime)
            paused_sim_ms = old_runtime.runner.sim_ms
            assert paused_sim_ms == 5_000

            # A new owner takes over and resumes the session at the same second.
            new_epoch = await take_over(pool, RestartReason.BACKEND_RESTART)
            assert new_epoch == epoch + 1
            paused = await session_state(owner, session_id)
            assert paused["runner"]["runner_state"] == "RESTART_PAUSED"
            assert paused["runner"]["pause_reason"] == "BACKEND_RESTART"
            resumed = await resume_session_transaction(
                pool, session_id=session_id, owner_epoch=new_epoch
            )
            assert resumed.state is RunnerStatus.RUNNING
            assert resumed.owner_epoch == new_epoch
            assert resumed.sim_ms == paused_sim_ms

            # The new owner has not ticked yet: only the epoch fences the old runtime's
            # first tick, because the clock and the state still match the row exactly.
            before = await all_session_rows(owner, session_id)
            with pytest.raises(TickRejected):
                await commit_next_tick(pool, old_runtime)
            assert await all_session_rows(owner, session_id) == before, (
                "the rejected old-epoch tick changed database rows"
            )
            # The runtime loaded under the new epoch ticks at the same second normally.
            loaded_new = await load_runtime(pool, session_id, expected_epoch=new_epoch)
            assert loaded_new.runtime is not None
            written = await commit_next_tick(pool, loaded_new.runtime)
            assert written.finished is False
            after = await session_state(owner, session_id)
            assert after["runner"]["sim_ms"] == paused_sim_ms + 1_000
            assert after["runner"]["runner_state"] == "RUNNING"
            assert after["runner"]["last_event_id"] == after["event_max"]
            assert after["checkpoint"]["last_event_id"] == after["event_max"]
            _assert_contiguous_ids(
                await _event_ids(owner, session_id), context="same-second old epoch"
            )

    _run(scenario())


# --------------------------------------------------------------------------------------
# A connection cut before the tick's runner-row update (inside the tick transaction)
# --------------------------------------------------------------------------------------

PRECOMMIT_CUT_DDL = """
CREATE TABLE IF NOT EXISTS private.ota_test_precommit_delay (
    session_id uuid PRIMARY KEY
);
GRANT SELECT ON private.ota_test_precommit_delay TO ota_app;
CREATE OR REPLACE FUNCTION private.ota_test_precommit_delay_insert() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.source_sequence > 1 AND EXISTS (
        SELECT 1 FROM private.ota_test_precommit_delay WHERE session_id = NEW.session_id
    ) THEN
        PERFORM pg_sleep(30);
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS ota_test_precommit_delay ON observed.telemetry_samples;
CREATE TRIGGER ota_test_precommit_delay
BEFORE INSERT ON observed.telemetry_samples
FOR EACH ROW EXECUTE FUNCTION private.ota_test_precommit_delay_insert();
"""

DROP_PRECOMMIT_CUT_DDL = """
DROP TRIGGER IF EXISTS ota_test_precommit_delay ON observed.telemetry_samples;
DROP FUNCTION IF EXISTS private.ota_test_precommit_delay_insert();
DROP TABLE IF EXISTS private.ota_test_precommit_delay;
"""


async def _wait_sleeping_telemetry_insert(urls: DatabaseUrls, *, timeout: float = 25.0) -> int:
    """The pid of an application backend sleeping inside the telemetry INSERT."""

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        async with connected(urls.admin_dsn) as conn:
            row = await conn.fetchrow(
                "SELECT pid FROM pg_stat_activity WHERE datname = current_database() "
                "AND usename = 'ota_app' AND state = 'active' AND wait_event = 'PgSleep' "
                "AND ltrim(query) ILIKE 'INSERT INTO observed.telemetry_samples%'"
            )
        if row is not None:
            return int(row["pid"])
        await asyncio.sleep(0.01)
    raise AssertionError("no application backend slept inside the telemetry INSERT")


def test_a_cut_query_before_the_tick_update_is_not_a_session_error(
    correction_urls: DatabaseUrls, tmp_path: Path
) -> None:
    """A broken connection before the runner-row update must go on, not count twice.

    The in-flight COMMIT cut of point 1 has already advanced the in-memory cursor, so
    its read-back resets the retry counter even if the connection-state test is
    removed. Here the connection dies while a query inside the tick transaction
    sleeps: the in-memory cursor is still the previous second, so treating the broken
    connection as an ordinary error would count the same second twice and pause with
    SESSION_ERROR. This is the case that makes an always-false connection_invalidated
    removal fail.
    """

    urls = correction_urls
    log_path = tmp_path / "precommit-cut.log"
    server = support.start_api_server(urls, log_path)
    client = httpx.Client(base_url=server.api_url, timeout=30.0)
    installed = False
    try:
        _execute(urls, PRECOMMIT_CUT_DDL)
        installed = True
        vehicle, session = _create_case_session(client, "healthy", code="SYN-LOSS-PRECOMMIT")
        session_id = UUID(session["id"])
        reference_id = support.create_session(
            client,
            vehicle["id"],
            support.scenario_id_by_slug(client, "healthy"),
            speed=SPEED,
        )["id"]
        _execute(
            urls,
            "INSERT INTO private.ota_test_precommit_delay (session_id) VALUES ($1)",
            session_id,
        )
        response = client.post(f"/sessions/{session_id}/start")
        assert response.status_code == 200, response.text
        _wait_for_running(urls, [session_id], minimum_events=3)

        first_pid = _run(_wait_sleeping_telemetry_insert(urls))
        first_sim = _state(urls, session_id)["runner"]["sim_ms"]
        assert _terminate(urls, first_pid) is True
        _run(_wait_backend_gone(urls, first_pid))

        second_pid = _run(_wait_sleeping_telemetry_insert(urls))
        assert second_pid != first_pid
        assert _state(urls, session_id)["runner"]["sim_ms"] == first_sim
        assert _terminate(urls, second_pid) is True
        _run(_wait_backend_gone(urls, second_pid))

        _execute(
            urls,
            "DELETE FROM private.ota_test_precommit_delay WHERE session_id = $1",
            session_id,
        )
        continued = _state(urls, session_id)["runner"]
        assert continued["runner_state"] == "RUNNING", continued
        _wait_for_runner_progress(
            urls,
            session_id,
            first_sim,
            timeout=20.0,
            context="after a telemetry query was cut twice at one simulated second",
        )
        finished = _wait_for_all_finished(
            urls, [session_id], timeout=60.0, context="after a pre-update connection cut"
        )
        assert finished[session_id]["summary"]["observed_outcome"] == "COMPLETED"
        kinds = [event["event_type"] for event in _events_of(urls, session_id)]
        assert "RESTART_PAUSED" not in kinds
        assert "runner: paused" not in log_path.read_text(encoding="utf-8", errors="replace")

        server.stop()
        _run(_run_references(urls, [UUID(reference_id)]))
        assert _semantic(urls, session_id) == _semantic(urls, UUID(reference_id))
        log = log_path.read_text(encoding="utf-8", errors="replace")
        assert "Task exception was never retrieved" not in log
        assert "runner: task failed" not in log
    finally:
        client.close()
        server.stop()
        if installed:
            with contextlib.suppress(Exception):
                _execute(urls, DROP_PRECOMMIT_CUT_DDL)


# --------------------------------------------------------------------------------------
# Cancellation must pass through the transaction opening and end the task
# --------------------------------------------------------------------------------------


def _waiting_for_pool_connection(pool: ApplicationPool) -> int:
    """How many callers are queued for a pooled connection right now."""

    queue = getattr(pool.engine.pool._pool, "_queue", None)
    return len(getattr(queue, "_getters", ()))


def test_a_cancelled_task_ends_and_returns_all_ten_pool_connections(
    correction_urls: DatabaseUrls, tmp_path: Path
) -> None:
    from ota_sim.persistence.pools import TechnicianPool
    from ota_sim.runner.db import app_transaction
    from ota_sim.runner.service import RunnerSupervisor

    urls = correction_urls
    server = support.start_api_server(urls, tmp_path / "cancel-create.log")
    client = httpx.Client(base_url=server.api_url, timeout=30.0)
    try:
        _, session = _create_case_session(client, "healthy", code="SYN-CANCEL-POOL", speed=1)
        session_id = UUID(session["id"])
    finally:
        client.close()
        server.stop()

    async def scenario() -> None:
        app_pool = ApplicationPool(urls.app.render_as_string(hide_password=False))
        technician_pool = TechnicianPool(urls.technician.render_as_string(hide_password=False))
        supervisor = RunnerSupervisor(app_pool, technician_pool)
        held = contextlib.AsyncExitStack()
        held_open = False
        cancel_waiter: asyncio.Task[None] | None = None
        await supervisor.start()
        try:
            deadline = time.monotonic() + 10.0
            while not supervisor.ready:
                assert time.monotonic() < deadline, "supervisor did not become ready"
                await asyncio.sleep(0.02)
            await supervisor.start_session(session_id)
            task = supervisor._tasks[session_id]
            started = time.monotonic()
            for _ in range(10):
                await held.enter_async_context(app_pool.begin())
            held_open = True
            deadline = time.monotonic() + 8.0
            while time.monotonic() < deadline:
                # speed 1: wait past one tick so the waiter is the session task, not
                # just the supervisor's one-second sweep.
                if _waiting_for_pool_connection(app_pool) and time.monotonic() - started >= 1.2:
                    break
                await asyncio.sleep(0.02)
            else:
                raise AssertionError("the session task never waited for a pool connection")

            cancel_waiter = asyncio.create_task(supervisor._cancel_task(session_id))
            await asyncio.sleep(0.05)
            await held.aclose()
            held_open = False
            try:
                await asyncio.wait_for(asyncio.shield(cancel_waiter), timeout=8.0)
            except TimeoutError:
                raise AssertionError(
                    "a cancelled task that waited for a pool connection did not end within 8 s"
                ) from None
            assert task.done() and task.cancelled(), "the cancelled task did not end"
            async with connected(urls.owner_dsn) as conn:
                cancelled_state = await session_state(conn, session_id)
            assert cancelled_state["runner"]["runner_state"] == "RUNNING"

            await supervisor.stop()
            # No task may run now, so every connection must be back in the pool.
            assert app_pool.engine.pool.checkedout() == 0
            assert app_pool.engine.pool.size() == 10

            # The direct opening reproduces the reported result: cancellation, not a
            # ConnectionLayerError, and the held connection comes back to the pool.
            for _ in range(10):
                await held.enter_async_context(app_pool.begin())
            held_open = True

            async def open_transaction() -> None:
                async with app_transaction(app_pool):
                    pass

            direct = asyncio.create_task(open_transaction())
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if _waiting_for_pool_connection(app_pool):
                    break
                await asyncio.sleep(0.01)
            else:
                raise AssertionError("opening a transaction did not wait for a connection")
            direct.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(direct), timeout=3.0)
            await held.aclose()
            held_open = False
            assert app_pool.engine.pool.checkedout() == 0
            assert app_pool.engine.pool.size() == 10
        finally:
            if held_open:
                await held.aclose()
            if cancel_waiter is not None and not cancel_waiter.done():
                cancel_waiter.cancel()
                with contextlib.suppress(BaseException):
                    await cancel_waiter
            await supervisor.stop()
            await app_pool.dispose()
            await technician_pool.dispose()

    _run(scenario())
