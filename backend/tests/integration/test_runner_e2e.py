"""Runner checks through real uvicorn processes and the public HTTP API.

The start/resume rules are exercised with a real server. The restart comparison
kills a server with ``SIGKILL`` while its session is running and a finding is open,
lets a second server take over, resumes from the public API, and compares every
semantic row with an uninterrupted run of the same scenario. A second server started
while the first still owns the lock must wait and exit without changing anything.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from . import support
from .support import DatabaseUrls, connected
from .test_runner_db import (
    OWNERSHIP_LOCK_KEY,
    TARGET_VERSION,
    _assert_contiguous_ids,
    _event_ids,
    _events,
    _without_restart_pair,
    all_session_rows,
    assert_checkpoint_tuple,
    semantic_state,
    session_state,
)

pytestmark = pytest.mark.integration


# --------------------------------------------------------------------------------------
# A disposable database and synchronous wrappers around the async row readers
# --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def e2e_urls(db_urls: DatabaseUrls, database_ready: DatabaseUrls) -> Iterator[DatabaseUrls]:
    database = support.derived_database_name(db_urls, "runner_e2e")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        support.bootstrap_session_database(urls)
        yield urls
    finally:
        support.drop_database(db_urls, database)


@pytest.fixture(autouse=True)
def e2e_database(e2e_urls: DatabaseUrls) -> Iterator[DatabaseUrls]:
    support.reset_database(e2e_urls)
    yield e2e_urls


@pytest.fixture
def e2e_server(e2e_urls: DatabaseUrls, tmp_path: Path) -> Iterator[support.ApiServer]:
    server = support.start_api_server(e2e_urls, tmp_path / "api.log")
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def e2e_client(e2e_server: support.ApiServer) -> Iterator[httpx.Client]:
    with httpx.Client(base_url=e2e_server.api_url, timeout=30.0) as client:
        yield client


def _run(value: Any) -> Any:
    return asyncio.run(value)


def _state(urls: DatabaseUrls, session_id: UUID) -> dict[str, Any]:
    async def scenario() -> dict[str, Any]:
        async with connected(urls.owner_dsn) as conn:
            return await session_state(conn, session_id)

    return _run(scenario())


def _semantic(urls: DatabaseUrls, session_id: UUID) -> dict[str, Any]:
    async def scenario() -> dict[str, Any]:
        async with connected(urls.owner_dsn) as conn:
            return await semantic_state(conn, session_id)

    return _run(scenario())


def _rows(urls: DatabaseUrls, session_id: UUID) -> dict[str, list[dict[str, Any]]]:
    async def scenario() -> dict[str, list[dict[str, Any]]]:
        async with connected(urls.owner_dsn) as conn:
            return await all_session_rows(conn, session_id)

    return _run(scenario())


def _runner_row(urls: DatabaseUrls, session_id: UUID) -> dict[str, Any]:
    """The complete runner state row, including the wall-clock columns."""

    return _rows(urls, session_id)["runner"][0]


def _events_of(urls: DatabaseUrls, session_id: UUID) -> list[dict[str, Any]]:
    async def scenario() -> list[dict[str, Any]]:
        async with connected(urls.owner_dsn) as conn:
            return await _events(conn, session_id)

    return _run(scenario())


def _event_ids_of(urls: DatabaseUrls, session_id: UUID) -> list[int]:
    async def scenario() -> list[int]:
        async with connected(urls.owner_dsn) as conn:
            return await _event_ids(conn, session_id)

    return _run(scenario())


def _execute(urls: DatabaseUrls, sql: str, *args: Any) -> None:
    async def scenario() -> None:
        async with connected(urls.owner_dsn) as conn:
            await conn.execute(sql, *args)

    _run(scenario())


def _epoch(urls: DatabaseUrls) -> int:
    async def scenario() -> int:
        async with connected(urls.owner_dsn) as conn:
            return int(await conn.fetchval("SELECT epoch FROM runner.runner_ownership"))

    return _run(scenario())


def _advisory_lock_is_free(urls: DatabaseUrls) -> bool:
    """Try the runner's lock on a short-lived connection; release it again at once."""

    async def scenario() -> bool:
        async with connected(urls.owner_dsn) as conn:
            got = bool(await conn.fetchval("SELECT pg_try_advisory_lock($1)", OWNERSHIP_LOCK_KEY))
            if got:
                await conn.fetchval("SELECT pg_advisory_unlock($1)", OWNERSHIP_LOCK_KEY)
            return got

    return _run(scenario())


def _assert_next_tick_a_second_later(rows: list[dict[str, Any]], written: dict[str, Any]) -> None:
    """At 1x nothing follows ``written`` in the log before a second has passed."""

    since = datetime.fromisoformat(written["recorded_at"])
    later = [
        (datetime.fromisoformat(row["recorded_at"]) - since).total_seconds()
        for row in rows
        if row["event_id"] > written["event_id"]
    ]
    assert all(seconds > 0.9 for seconds in later), later


def _event_types(events: list[dict[str, Any]]) -> list[str]:
    return [event["event_type"] for event in events]


def _wait_for_session(
    client: httpx.Client,
    session_id: str,
    predicate: Callable[[dict[str, Any]], bool],
    *,
    timeout: float = 45.0,
    interval: float = 0.02,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        response = client.get(f"/sessions/{session_id}")
        assert response.status_code == 200, response.text[:300]
        last = response.json()
        if predicate(last):
            return last
        time.sleep(interval)
    raise AssertionError(f"session {session_id} did not reach the expected state; last={last}")


# --------------------------------------------------------------------------------------
# Start and resume rules enforced by the public API
# --------------------------------------------------------------------------------------


def test_start_and_resume_rules_for_created_running_and_paused_sessions(
    e2e_urls: DatabaseUrls, e2e_client: httpx.Client, e2e_server: support.ApiServer
) -> None:
    vehicle = support.seeded_vehicle(e2e_client)
    scenario = support.scenario_id_by_slug(e2e_client, "actual_stall")

    created = support.create_session(e2e_client, vehicle["id"], scenario, speed=1)
    created_id = UUID(created["id"])
    assert created["runner_state"] == "CREATED"
    assert created["last_event_id"] == 1

    # CREATED cannot be resumed: nothing was started yet.
    refused = e2e_client.post(f"/sessions/{created['id']}/resume")
    support.assert_error(refused, 409, "CONFLICT")
    state = _state(e2e_urls, created_id)
    assert state["runner"]["runner_state"] == "CREATED"
    assert state["event_max"] == 1 and state["event_count"] == 1

    # The first start is accepted and creates t=0 in the same transaction.
    started = e2e_client.post(f"/sessions/{created['id']}/start")
    assert started.status_code == 200, started.text[:300]
    started_body = started.json()
    assert started_body["runner_state"] == "RUNNING"
    assert started_body["started_at"] is not None
    started_state = _state(e2e_urls, created_id)
    assert started_state["runner"]["runner_state"] == "RUNNING"
    started_at = _runner_row(e2e_urls, created_id)["started_at"]
    assert started_at is not None
    assert_checkpoint_tuple(started_state)
    events = _events_of(e2e_urls, created_id)
    assert _event_types(events)[:4] == [
        "SESSION_CREATED",
        "SESSION_STARTED",
        "TELEMETRY_RECEIVED",
        "ASSESSMENT_CHANGED",
    ]
    # The start wrote these three and nothing else: rows of one transaction have the same
    # time.  On a busy computer the first tick, a second later, may be there already.
    rows = _rows(e2e_urls, created_id)["events"]
    start_time = rows[1]["recorded_at"]
    assert [row["event_id"] for row in rows if row["recorded_at"] == start_time] == [2, 3, 4]
    assert [row["event_id"] for row in rows if row["sim_ms"] == 0] == [1, 2, 3, 4]
    _assert_next_tick_a_second_later(rows, rows[3])

    # A second start and a resume while RUNNING are both 200 and write nothing:
    # no second start event, no resume event, the start time is unchanged.
    again = e2e_client.post(f"/sessions/{created['id']}/start")
    assert again.status_code == 200, again.text[:300]
    assert again.json()["runner_state"] == "RUNNING"
    resumed = e2e_client.post(f"/sessions/{created['id']}/resume")
    assert resumed.status_code == 200, resumed.text[:300]
    assert resumed.json()["runner_state"] == "RUNNING"
    events = _events_of(e2e_urls, created_id)
    kinds = _event_types(events)
    assert kinds.count("SESSION_STARTED") == 1
    assert "SESSION_RESUMED" not in kinds
    assert _runner_row(e2e_urls, created_id)["started_at"] == started_at
    _assert_contiguous_ids([event["event_id"] for event in events], context="running start/resume")

    # A session paused by SQL (after it was started, so its checkpoint exists) can be
    # resumed; start stays a conflict on the paused row.
    paused_restart = support.create_session(e2e_client, vehicle["id"], scenario, speed=1)
    paused_restart_id = UUID(paused_restart["id"])
    assert e2e_client.post(f"/sessions/{paused_restart['id']}/start").status_code == 200
    _execute(
        e2e_urls,
        "UPDATE runner.runner_states SET runner_state = 'RESTART_PAUSED', "
        "pause_reason = 'BACKEND_RESTART' WHERE session_id = $1",
        paused_restart_id,
    )
    paused_state = _state(e2e_urls, paused_restart_id)
    paused_sim = paused_state["runner"]["sim_ms"]
    paused_rows = _rows(e2e_urls, paused_restart_id)
    paused_started_at = paused_rows["runner"][0]["started_at"]
    assert paused_started_at is not None
    refused = e2e_client.post(f"/sessions/{paused_restart['id']}/start")
    support.assert_error(refused, 409, "CONFLICT")
    assert _rows(e2e_urls, paused_restart_id) == paused_rows
    resumed = e2e_client.post(f"/sessions/{paused_restart['id']}/resume")
    assert resumed.status_code == 200, resumed.text[:300]
    resumed_body = resumed.json()
    assert resumed_body["runner_state"] == "RUNNING"
    assert resumed_body["sim_ms"] >= paused_sim
    after_resume = _state(e2e_urls, paused_restart_id)
    assert after_resume["runner"]["runner_state"] == "RUNNING"
    assert after_resume["runner"]["pause_reason"] is None
    assert _runner_row(e2e_urls, paused_restart_id)["started_at"] == paused_started_at
    resumed_events = _events_of(e2e_urls, paused_restart_id)
    resume_events = [e for e in resumed_events if e["event_type"] == "SESSION_RESUMED"]
    assert len(resume_events) == 1
    assert resume_events[0]["sim_ms"] == paused_sim
    # It comes right after what was there at the pause, and the resume wrote nothing else.
    # The next tick, a second later, may be there already.
    rows = _rows(e2e_urls, paused_restart_id)["events"]
    resume_row = rows[len(paused_rows["events"])]
    assert resume_row["event_type"] == "SESSION_RESUMED"
    assert [r for r in rows if r["recorded_at"] == resume_row["recorded_at"]] == [resume_row]
    _assert_next_tick_a_second_later(rows, resume_row)
    _assert_contiguous_ids([event["event_id"] for event in resumed_events], context="paused resume")
    # Resuming the now RUNNING session again stays 200 with no new event.
    again = e2e_client.post(f"/sessions/{paused_restart['id']}/resume")
    assert again.status_code == 200, again.text[:300]
    assert _event_types(_events_of(e2e_urls, paused_restart_id)).count("SESSION_RESUMED") == 1

    # The operator-paused row resumes the same way.
    paused_operator = support.create_session(e2e_client, vehicle["id"], scenario, speed=1)
    paused_operator_id = UUID(paused_operator["id"])
    assert e2e_client.post(f"/sessions/{paused_operator['id']}/start").status_code == 200
    _execute(
        e2e_urls,
        "UPDATE runner.runner_states SET runner_state = 'OPERATOR_PAUSED', "
        "pause_reason = 'OPERATOR' WHERE session_id = $1",
        paused_operator_id,
    )
    assert e2e_client.post(f"/sessions/{paused_operator['id']}/start").status_code == 409
    resumed = e2e_client.post(f"/sessions/{paused_operator['id']}/resume")
    assert resumed.status_code == 200, resumed.text[:300]
    assert resumed.json()["runner_state"] == "RUNNING"
    operator_events = _events_of(e2e_urls, paused_operator_id)
    assert _event_types(operator_events).count("SESSION_RESUMED") == 1
    assert _state(e2e_urls, paused_operator_id)["runner"]["runner_state"] == "RUNNING"


def test_start_and_resume_refuse_terminal_sessions_and_unknown_ids(
    e2e_urls: DatabaseUrls, e2e_client: httpx.Client
) -> None:
    vehicle = support.seeded_vehicle(e2e_client)
    scenario = support.scenario_id_by_slug(e2e_client, "healthy")

    finished = support.create_session(e2e_client, vehicle["id"], scenario, speed=1)
    finished_id = UUID(finished["id"])
    _execute(
        e2e_urls,
        "UPDATE runner.runner_states SET runner_state = 'FINISHED', stop_reason = 'COMPLETED', "
        "finished_at = now() WHERE session_id = $1",
        finished_id,
    )
    finished_rows = _rows(e2e_urls, finished_id)
    for action in ("start", "resume"):
        support.assert_error(
            e2e_client.post(f"/sessions/{finished['id']}/{action}"), 409, "CONFLICT"
        )
    assert _rows(e2e_urls, finished_id) == finished_rows

    cancelled = support.create_session(e2e_client, vehicle["id"], scenario, speed=1)
    cancelled_id = UUID(cancelled["id"])
    _execute(
        e2e_urls,
        "UPDATE runner.runner_states SET runner_state = 'CANCELLED', stop_reason = 'CANCELLED', "
        "finished_at = now() WHERE session_id = $1",
        cancelled_id,
    )
    cancelled_rows = _rows(e2e_urls, cancelled_id)
    for action in ("start", "resume"):
        support.assert_error(
            e2e_client.post(f"/sessions/{cancelled['id']}/{action}"), 409, "CONFLICT"
        )
    assert _rows(e2e_urls, cancelled_id) == cancelled_rows

    unknown = uuid4()
    for action in ("start", "resume"):
        support.assert_error(e2e_client.post(f"/sessions/{unknown}/{action}"), 404, "NOT_FOUND")
    assert _rows(e2e_urls, finished_id) == finished_rows
    assert _rows(e2e_urls, cancelled_id) == cancelled_rows


def test_concurrent_starts_of_one_created_session_record_a_single_start_event(
    e2e_urls: DatabaseUrls, e2e_client: httpx.Client, e2e_server: support.ApiServer
) -> None:
    vehicle = support.seeded_vehicle(e2e_client)
    scenario = support.scenario_id_by_slug(e2e_client, "healthy")
    session = support.create_session(e2e_client, vehicle["id"], scenario, speed=1)
    session_id = session["id"]

    def call(_: int) -> httpx.Response:
        return httpx.post(f"{e2e_server.api_url}/sessions/{session_id}/start", timeout=30.0)

    before_start = time.monotonic()
    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(call, range(8)))
    assert [response.status_code for response in responses] == [200] * 8, [
        response.text[:200] for response in responses
    ]
    bodies = [response.json() for response in responses]
    assert all(body["runner_state"] == "RUNNING" for body in bodies)
    start_times = {body["started_at"] for body in bodies}
    assert len(start_times) == 1 and None not in start_times

    events = _events_of(e2e_urls, UUID(session_id))
    kinds = _event_types(events)
    assert kinds.count("SESSION_CREATED") == 1
    assert kinds.count("SESSION_STARTED") == 1
    _assert_contiguous_ids([event["event_id"] for event in events], context="concurrent starts")
    start_event = next(event for event in events if event["event_type"] == "SESSION_STARTED")
    assert events.index(start_event) == 1

    # One task: the one-second playback advances roughly one tick per second and
    # never runs away or writes a second event for the same second.
    after = _wait_for_session(e2e_client, session_id, lambda body: body["sim_ms"] >= 1000)
    assert after["runner_state"] == "RUNNING"
    # Never ahead of the real time, however long this computer needed to look.
    assert after["sim_ms"] <= (time.monotonic() - before_start) * 1000
    final_state = _state(e2e_urls, UUID(session_id))
    assert_checkpoint_tuple(final_state)
    final_events = _events_of(e2e_urls, UUID(session_id))
    _assert_contiguous_ids(
        [event["event_id"] for event in final_events], context="concurrent starts ticked"
    )
    sims = [
        event["sim_ms"] for event in final_events if event["event_type"] == "TELEMETRY_RECEIVED"
    ]
    assert len(sims) == len(set(sims)), f"two telemetry events for one second: {sims}"
    assert _event_types(final_events).count("SESSION_STARTED") == 1


# --------------------------------------------------------------------------------------
# A second real server while the first still owns the database lock
# --------------------------------------------------------------------------------------


def test_a_second_uvicorn_waits_on_the_owner_lock_and_exits_without_changes(
    e2e_urls: DatabaseUrls, tmp_path: Path
) -> None:
    first = support.start_api_server(e2e_urls, tmp_path / "first.log")
    second: support.ApiServer | None = None
    try:
        with httpx.Client(base_url=first.api_url, timeout=30.0) as client:
            vehicle = support.seeded_vehicle(client)
            scenario = support.scenario_id_by_slug(client, "actual_stall")
            running = support.create_session(client, vehicle["id"], scenario, speed=1)
            running_id = UUID(running["id"])
            assert client.post(f"/sessions/{running['id']}/start").status_code == 200
            _wait_for_session(client, running["id"], lambda body: body["sim_ms"] >= 1000)
            paused = support.create_session(client, vehicle["id"], scenario, speed=1)
            paused_id = UUID(paused["id"])
            _execute(
                e2e_urls,
                "UPDATE runner.runner_states SET runner_state = 'OPERATOR_PAUSED', "
                "pause_reason = 'OPERATOR' WHERE session_id = $1",
                paused_id,
            )
            paused_rows = _rows(e2e_urls, paused_id)
            epoch_before = _epoch(e2e_urls)
            sim_before = _state(e2e_urls, running_id)["runner"]["sim_ms"]
            events_before = _events_of(e2e_urls, running_id)
            assert "RESTART_PAUSED" not in _event_types(events_before)
            assert _advisory_lock_is_free(e2e_urls) is False, "the first server lost its lock"

            second = support.start_api_server(
                e2e_urls, tmp_path / "second.log", wait_ready=False, timeout=45.0
            )
            deadline = time.monotonic() + 40.0
            polled_ready = 0
            while second.process is not None and second.process.poll() is None:
                assert time.monotonic() < deadline, "the second server did not exit in time"
                assert _epoch(e2e_urls) == epoch_before, "the second owner raised the epoch"
                assert client.get("/health/ready").status_code == 200
                assert client.get(f"/sessions/{running['id']}").json()["runner_state"] == (
                    "RUNNING"
                )
                with contextlib.suppress(httpx.HTTPError):
                    ready = httpx.get(second.api_url + "/health/ready", timeout=5.0)
                    assert ready.status_code == 503, ready.text[:200]
                    polled_ready += 1
                time.sleep(0.5)
            assert second.process is not None
            assert second.process.poll() == 2, (
                f"second server exited with {second.process.poll()}: {second.read_log()[-800:]}"
            )
            log = second.read_log()
            assert "another owner holds the database ownership lock" in log
            assert "without changes" in log
            assert polled_ready > 0

            # Nothing the second server could see or write changed: the epoch, the
            # running session, its events and the paused bystander are all untouched
            # by it, and the first server is still ready and advancing.
            assert _epoch(e2e_urls) == epoch_before
            assert _rows(e2e_urls, paused_id) == paused_rows
            after = _state(e2e_urls, running_id)
            assert after["runner"]["runner_state"] == "RUNNING"
            assert after["runner"]["owner_epoch"] == epoch_before
            after_events = _events_of(e2e_urls, running_id)
            assert "RESTART_PAUSED" not in _event_types(after_events)
            assert _event_types(after_events).count("SESSION_STARTED") == 1
            assert after["runner"]["sim_ms"] > sim_before
            assert client.get("/health/ready").status_code == 200
            _assert_contiguous_ids(
                [event["event_id"] for event in after_events], context="second owner"
            )
        first.stop()
        # The first owner's lock connection died with its process; the lock is free.
        assert _advisory_lock_is_free(e2e_urls) is True
    finally:
        if second is not None:
            second.stop()
        first.stop()


# --------------------------------------------------------------------------------------
# A real kill -9, a takeover, a resume, and the uninterrupted reference
# --------------------------------------------------------------------------------------


def test_a_killed_owner_takeover_resumes_to_the_uninterrupted_final_state(
    e2e_urls: DatabaseUrls, tmp_path: Path
) -> None:
    first = support.start_api_server(e2e_urls, tmp_path / "run-first.log")
    second: support.ApiServer | None = None
    try:
        with httpx.Client(base_url=first.api_url, timeout=30.0) as client:
            vehicle = support.seeded_vehicle(client)
            scenario = support.scenario_id_by_slug(client, "actual_stall")
            main = support.create_session(client, vehicle["id"], scenario, speed=60)
            main_id = UUID(main["id"])
            paused = support.create_session(client, vehicle["id"], scenario, speed=60)
            paused_id = UUID(paused["id"])
            _execute(
                e2e_urls,
                "UPDATE runner.runner_states SET runner_state = 'RESTART_PAUSED', "
                "pause_reason = 'BACKEND_RESTART' WHERE session_id = $1",
                paused_id,
            )
            terminal = support.create_session(client, vehicle["id"], scenario, speed=60)
            terminal_id = UUID(terminal["id"])
            _execute(
                e2e_urls,
                "UPDATE runner.runner_states SET runner_state = 'FINISHED', "
                "stop_reason = 'COMPLETED', finished_at = now() WHERE session_id = $1",
                terminal_id,
            )
            bystanders = {
                paused_id: _rows(e2e_urls, paused_id),
                terminal_id: _rows(e2e_urls, terminal_id),
            }
            epoch_before = _epoch(e2e_urls)

            started = client.post(f"/sessions/{main['id']}/start")
            assert started.status_code == 200, started.text[:300]
            running = _wait_for_session(
                client, main["id"], lambda body: body["sim_ms"] >= 560000, timeout=40.0
            )
            assert running["runner_state"] == "RUNNING"
            # The finding is OPEN at this point; the run is not terminal yet.
            open_state = _state(e2e_urls, main_id)
            assert open_state["finding_count"] == 1
            assert open_state["runner"]["sim_ms"] < 740000
            findings = _run(_findings(e2e_urls, main_id))
            assert len(findings) == 1 and findings[0]["status"] == "OPEN"

            # kill -9: the server gets no chance to pause, flush or unlock anything.
            first.process.kill()
            first.process.wait(timeout=15)
            first.stop()
            left = _state(e2e_urls, main_id)
            assert left["runner"]["runner_state"] == "RUNNING", left["runner"]
            assert left["runner"]["sim_ms"] >= 560000
            assert left["runner"]["sim_ms"] < 740000
            assert_checkpoint_tuple(left)
            paused_at = left["runner"]["sim_ms"]
            left_events = _events_of(e2e_urls, main_id)
            _assert_contiguous_ids([event["event_id"] for event in left_events], context="kill")
            assert "RESTART_PAUSED" not in _event_types(left_events)
            assert left["finding_count"] == 1

        # The new owner takes over: one epoch, one RESTART_PAUSED event with a reason.
        second = support.start_api_server(e2e_urls, tmp_path / "run-second.log")
        epoch_after = _epoch(e2e_urls)
        assert epoch_after == epoch_before + 1
        paused_state = _state(e2e_urls, main_id)
        assert paused_state["runner"]["runner_state"] == "RESTART_PAUSED"
        assert paused_state["runner"]["pause_reason"] == "BACKEND_RESTART"
        assert paused_state["runner"]["owner_epoch"] == epoch_after
        assert paused_state["runner"]["sim_ms"] == paused_at
        assert paused_state["checkpoint"] == left["checkpoint"]
        assert paused_state["event_max"] == left["event_max"] + 1
        assert_checkpoint_tuple(paused_state, exact_event_cursor=False)
        takeover_events = _events_of(e2e_urls, main_id)
        last_event = takeover_events[-1]
        assert last_event["event_type"] == "RESTART_PAUSED"
        assert last_event["sim_ms"] == paused_at
        assert last_event["payload"] == {
            "reason": "BACKEND_RESTART",
            "previous_state": "RUNNING",
        }
        assert len([e for e in takeover_events if e["event_type"] == "RESTART_PAUSED"]) == 1
        for bystander_id, rows in bystanders.items():
            assert _rows(e2e_urls, bystander_id) == rows, (
                f"takeover changed a bystander session {bystander_id}"
            )

        with httpx.Client(base_url=second.api_url, timeout=30.0) as client:
            resumed = client.post(f"/sessions/{main['id']}/resume")
            assert resumed.status_code == 200, resumed.text[:300]
            assert resumed.json()["runner_state"] == "RUNNING"
            resumed_state = _state(e2e_urls, main_id)
            assert resumed_state["runner"]["runner_state"] == "RUNNING"
            assert resumed_state["runner"]["sim_ms"] == paused_at
            assert_checkpoint_tuple(resumed_state, exact_event_cursor=False)
            resumed_events = _events_of(e2e_urls, main_id)
            assert [event["event_type"] for event in resumed_events[-2:]] == [
                "RESTART_PAUSED",
                "SESSION_RESUMED",
            ]
            assert resumed_events[-2]["sim_ms"] == resumed_events[-1]["sim_ms"] == paused_at
            assert resumed_events[-1]["payload"]["speed"] == 60
            assert resumed_events[-1]["payload"]["engine_version"]

            finished_body = _wait_for_session(
                client,
                main["id"],
                lambda body: body["runner_state"] == "FINISHED",
                timeout=40.0,
            )
            assert finished_body["sim_ms"] == 740000
            assert finished_body["observed_outcome"] == "FAILED"

        second.stop()
        final_state = _state(e2e_urls, main_id)
        assert final_state["runner"]["runner_state"] == "FINISHED"
        assert final_state["runner"]["stop_reason"] == "TRANSFER_TIMEOUT"
        assert_checkpoint_tuple(final_state)
        final_events = _events_of(e2e_urls, main_id)
        _assert_contiguous_ids(
            [event["event_id"] for event in final_events], context="restarted final"
        )
        kinds = _event_types(final_events)
        assert kinds.count("SESSION_CREATED") == 1
        assert kinds.count("SESSION_STARTED") == 1
        assert kinds.count("RESTART_PAUSED") == 1
        assert kinds.count("SESSION_RESUMED") == 1
        assert kinds.count("SESSION_FINISHED") == 1
        assert kinds[0] == "SESSION_CREATED" and kinds[1] == "SESSION_STARTED"
        assert kinds[-1] == "SESSION_FINISHED"
        restart_index = kinds.index("RESTART_PAUSED")
        assert kinds[restart_index + 1] == "SESSION_RESUMED"
        restart_event = final_events[restart_index]
        resume_event = final_events[restart_index + 1]
        assert restart_event["sim_ms"] == resume_event["sim_ms"] == paused_at
        for bystander_id, rows in bystanders.items():
            assert _rows(e2e_urls, bystander_id) == rows

        # An uninterrupted run of the same scenario, seed and speed in the same epoch.
        async def reference_run() -> dict[str, Any]:
            from ota_sim.api import writes
            from ota_sim.persistence.pools import ApplicationPool
            from ota_sim.runner.store import (
                commit_next_tick,
                start_session_transaction,
            )

            pool = ApplicationPool(e2e_urls.app.render_as_string(hide_password=False))
            try:
                async with connected(e2e_urls.owner_dsn) as conn:
                    vehicle_id = await conn.fetchval(
                        "SELECT id FROM observed.vehicles WHERE synthetic_code = 'SYN-VEH-001'"
                    )
                    scenario_id = await conn.fetchval(
                        "SELECT id FROM private.scenario_presets WHERE slug = 'actual_stall'"
                    )
                    reference_epoch = int(
                        await conn.fetchval("SELECT epoch FROM runner.runner_ownership")
                    )
                reference_id = await writes.create_session(
                    pool,
                    vehicle_id=vehicle_id,
                    scenario_id=scenario_id,
                    target_version=TARGET_VERSION,
                    seed=42,
                    speed=60,
                )
                loaded = await start_session_transaction(
                    pool, session_id=reference_id, owner_epoch=reference_epoch
                )
                runtime = loaded.runtime
                assert runtime is not None
                while True:
                    written = await commit_next_tick(pool, runtime)
                    if written.finished:
                        break
                async with connected(e2e_urls.owner_dsn) as conn:
                    state = await semantic_state(conn, reference_id)
                    events = await _events(conn, reference_id)
                _assert_contiguous_ids([event["event_id"] for event in events], context="reference")
                return state
            finally:
                await pool.dispose()

        reference = _run(reference_run())
        restarted = _semantic(e2e_urls, main_id)
        assert _without_restart_pair(restarted) == reference

        # The finding survived the kill and the takeover as one row, one occurrence.
        final_findings = _run(_findings(e2e_urls, main_id))
        assert len(final_findings) == 1
        assert final_findings[0]["occurrence_id"] == findings[0]["occurrence_id"]
        assert final_findings[0]["id"] == findings[0]["id"]
        assert final_findings[0]["status"] == "ENDED_UNRESOLVED"
        finding_events = [
            event for event in final_events if event["event_type"].startswith("FINDING_")
        ]
        assert [
            (event["event_type"], event["sim_ms"], event["payload"]["occurrence_id"])
            for event in finding_events
        ] == [
            ("FINDING_OPENED", 560000, findings[0]["occurrence_id"]),
            ("FINDING_ENDED_UNRESOLVED", 740000, findings[0]["occurrence_id"]),
        ]
    finally:
        if second is not None:
            second.stop()
        first.stop()


async def _findings(urls: DatabaseUrls, session_id: UUID) -> list[dict[str, Any]]:
    async with connected(urls.owner_dsn) as conn:
        rows = await conn.fetch(
            "SELECT id, occurrence_id, code, scope, status, first_seen_sim_ms, "
            "detected_sim_ms, resolved_sim_ms, resolution FROM observed.findings "
            "WHERE session_id = $1 ORDER BY occurrence_id",
            session_id,
        )
    return [dict(row) for row in rows]
