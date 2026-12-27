"""Crash recovery with operator controls: a killed server and a crashed database.

A real ``uvicorn ota_sim.api.app:app`` server runs against a disposable PostgreSQL
database.  Five sessions are started at 120x: one is paused by the operator, one is
cancelled, and three keep running after a committed speed change.  A pause, a resume, a
cancel and a speed change are then sent to four different sessions while the ownership
row is locked by an open transaction, so the requests are still waiting for that row when
the server is killed with ``SIGKILL`` or PostgreSQL is stopped with
``pg_ctl -m immediate``.  Those commands cannot commit; their requests end in a transport
or server error and the stored state has to be a valid serial outcome.

After recovery the operator-paused and cancelled sessions are unchanged, every previously
RUNNING session is taken over once as ``RESTART_PAUSED`` at its unchanged ``sim_ms``, and
no event id or tick is duplicated.  A second ``SIGKILL`` before any resume proves that a
repeated takeover changes no row.  The paused session is then resumed, the cancelled
session answers a repeated cancel with 200 and stays unchanged, a speed change is stored
while restart-paused, one resumed session is cancelled after it ticks, and every surviving
session reaches exactly one terminal outcome.  Every event log is checked for contiguous
ids and the exact administrative event sequence.

The event-row budget is checked on takeover as well: with the limit set to two rows above
the event cursor the ``RESTART_PAUSED`` event fills row N-1 and the same transaction writes
``RESOURCE_LIMIT`` at N; with only the reserved row left, takeover writes only
``RESOURCE_LIMIT``.  Both end ``FINISHED`` with ``stop_reason=RESOURCE_LIMIT`` and neither
adds tick data nor a ``SESSION_FINISHED`` event.  Paused and cancelled sessions stay
untouched at that smaller limit.

The real-process and PostgreSQL crash helpers come from ``test_runner_process``, the full
per-session row snapshot from ``test_runner_db``; the temporary PostgreSQL cluster is the
disposable one started by ``scripts/test-db.sh``.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import pathlib
import time
import uuid
from collections.abc import Iterator, Sequence
from typing import Any

import asyncpg
import httpx
import pytest

from ota_sim import ENGINE_VERSION

from . import support
from .support import DatabaseUrls, connected
from .test_runner_db import all_session_rows
from .test_runner_process import (
    _assert_no_uvicorn_leftovers,
    _discover_postgres,
    _ensure_postgres_running,
    _kill9,
    _ownership_epoch,
    _postgres_accepts,
    _start_postgres,
    _stop_postgres,
    _wait_for_http,
)

pytestmark = [pytest.mark.integration, pytest.mark.runner_process]

STARTING_VERSION = "SYN-1.4.0"
TARGET_VERSION = "SYN-1.5.0"
KILL_SPEED = 120
SPEED_CHANGE_TO = 30
# Small enough that all five sessions are still far from their terminal second when the
# crash is staged, large enough that every session has ticks and events to take over.
PROGRESS_MS = 5_000
CANCEL_AFTER_RESUME_MS = 3_000
LIMIT_PROGRESS_MS = 20_000
SURVIVOR_NAMES = ("paused", "cancelled")
ROLE_NAMES = ("running", "speed", "cancel_after_resume")


# --------------------------------------------------------------------------------------
# Session definitions
# --------------------------------------------------------------------------------------


@dataclasses.dataclass
class SessionSpec:
    name: str
    scenario: str
    seed: int
    vehicle_code: str
    speed: int
    session_id: str | None = None
    vehicle_id: str | None = None

    @property
    def uid(self) -> uuid.UUID:
        assert self.session_id is not None, f"session {self.name} was not created"
        return uuid.UUID(self.session_id)


def _new_specs() -> list[SessionSpec]:
    """The five sessions of both crash scenarios, in a deterministic order."""

    return [
        # Paused and cancelled before the crash; paused long enough to survive it.
        SessionSpec("paused", "actual_stall", 12_501, "SYN-CTRL-PAUSED", KILL_SPEED),
        SessionSpec("cancelled", "actual_stall", 12_502, "SYN-CTRL-CANCELLED", KILL_SPEED),
        # Three sessions still RUNNING at the crash: an unchanged one, one whose stored
        # speed was changed, and one that is resumed and then cancelled after recovery.
        SessionSpec("running", "stale_display", 12_503, "SYN-CTRL-RUNNING", KILL_SPEED),
        SessionSpec("speed", "missing_telemetry", 12_504, "SYN-CTRL-SPEED", KILL_SPEED),
        SessionSpec("cancel_after_resume", "healthy", 12_505, "SYN-CTRL-CANCEL-AFTER", KILL_SPEED),
    ]


# The one observed outcome each FINISHED scenario reports at its terminal tick.
FINISHED_OUTCOME = {"paused": "FAILED", "running": "COMPLETED", "speed": "UNCONFIRMED"}


# --------------------------------------------------------------------------------------
# Small pure helpers over a stored session snapshot
# --------------------------------------------------------------------------------------


def _table(snapshot: dict[str, Any], name: str) -> list[dict[str, Any]]:
    return snapshot["rows"][name]


def _runner(snapshot: dict[str, Any]) -> dict[str, Any]:
    rows = _table(snapshot, "runner")
    assert len(rows) == 1, f"expected one runner row, got {len(rows)}"
    return rows[0]


def _checkpoint(snapshot: dict[str, Any]) -> dict[str, Any]:
    rows = _table(snapshot, "checkpoint")
    assert len(rows) == 1, f"expected one checkpoint row, got {len(rows)}"
    return rows[0]


def _summary(snapshot: dict[str, Any]) -> dict[str, Any]:
    rows = _table(snapshot, "summary")
    assert len(rows) == 1, f"expected one summary row, got {len(rows)}"
    return rows[0]


def _truth(snapshot: dict[str, Any]) -> dict[str, Any]:
    rows = _table(snapshot, "truth")
    assert len(rows) == 1, f"expected one truth row, got {len(rows)}"
    return rows[0]


def _events(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    return _table(snapshot, "events")


def _admin_events(snapshot: dict[str, Any]) -> list[dict[str, Any]]:
    return [event for event in _events(snapshot) if event["visibility"] == "ADMIN"]


def _assert_admin(snapshot: dict[str, Any], expected: Sequence[str], *, name: str) -> list[dict]:
    admin = _admin_events(snapshot)
    actual = [event["event_type"] for event in admin]
    assert actual == list(expected), f"{name}: administrative events {actual} != {expected}"
    return admin


def _unchanged_tables(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Everything a takeover must leave exactly as it was: all rows but state and events."""

    return {
        "rows": {
            key: value for key, value in snapshot["rows"].items() if key not in ("runner", "events")
        },
        "vehicle": snapshot["vehicle"],
    }


def _assert_event_log(
    snapshot: dict[str, Any], *, name: str, exact_checkpoint: bool = False
) -> list[dict[str, Any]]:
    """Contiguous ids, matching cursors and the two initial administrative events."""

    runner = _runner(snapshot)
    checkpoint = _checkpoint(snapshot)
    events = _events(snapshot)
    telemetry = _table(snapshot, "telemetry")

    ids = [int(event["event_id"]) for event in events]
    assert ids == list(range(1, len(events) + 1)), f"{name}: event ids are not 1..N: {ids}"
    simulated = [int(event["sim_ms"]) for event in events]
    assert simulated == sorted(simulated), (
        f"{name}: event simulated time goes backwards or repeats a tick: {simulated}"
    )
    assert int(runner["last_event_id"]) == len(events), (
        f"{name}: runner last_event_id {runner['last_event_id']} != {len(events)} events"
    )
    assert int(checkpoint["sim_ms"]) == int(runner["sim_ms"]), (
        f"{name}: checkpoint sim_ms {checkpoint['sim_ms']} != runner {runner['sim_ms']}"
    )
    assert int(checkpoint["sim_state"]["sim_ms"]) == int(runner["sim_ms"]), (name, checkpoint)
    assert int(checkpoint["rule_memory"]["last_evaluated_sim_ms"]) == int(runner["sim_ms"]), (
        name,
        checkpoint,
    )
    delivery = checkpoint["delivery_state"]
    assert int(delivery["last_sequence"]) == int(checkpoint["last_source_sequence"]), (
        name,
        delivery,
    )
    assert int(delivery["delivered_count"]) == len(telemetry), (
        f"{name}: {delivery['delivered_count']} delivered reports but {len(telemetry)} rows"
    )
    assert int(delivery["delivered_count"]) + int(delivery["suppressed_count"]) == int(
        delivery["last_sequence"]
    ), (name, delivery)
    if exact_checkpoint:
        assert int(checkpoint["last_event_id"]) == int(runner["last_event_id"]), (
            f"{name}: checkpoint cursor {checkpoint['last_event_id']} != runner "
            f"{runner['last_event_id']}"
        )
    else:
        assert int(checkpoint["last_event_id"]) <= int(runner["last_event_id"]), (
            name,
            checkpoint,
            runner,
        )

    sequences = [int(row["source_sequence"]) for row in telemetry]
    assert sequences == sorted(sequences) and len(sequences) == len(set(sequences)), (
        f"{name}: telemetry source sequences repeat or go backwards: {sequences}"
    )
    assert all(1 <= value <= int(delivery["last_sequence"]) for value in sequences), (
        name,
        sequences,
        delivery,
    )
    if int(delivery["suppressed_count"]) == 0:
        assert sequences == list(range(1, len(telemetry) + 1)), f"{name}: {sequences[:8]}"
    assert all(int(row["source_sim_ms"]) <= int(runner["sim_ms"]) for row in telemetry), (
        f"{name}: a telemetry sample lies after the runner clock"
    )

    admin = _admin_events(snapshot)
    assert [event["event_id"] for event in admin[:2]] == [1, 2], (name, admin[:2])
    assert [event["event_type"] for event in admin[:2]] == [
        "SESSION_CREATED",
        "SESSION_STARTED",
    ], (name, admin[:2])
    assert int(admin[0]["sim_ms"]) == 0 and int(admin[1]["sim_ms"]) == 0, (name, admin[:2])
    # SESSION_STARTED and SESSION_RESUMED are schema version 2 (they name the running
    # engine); the rest of the administrative events keep version 1.
    for event in admin:
        expected_version = 2 if event["event_type"] in {"SESSION_STARTED", "SESSION_RESUMED"} else 1
        assert int(event["schema_version"]) == expected_version, (name, event)
    return admin


def _assert_operator_paused(snapshot: dict[str, Any], *, name: str) -> None:
    """The operator-paused survivor is paused at its second with no takeover event."""

    runner = _runner(snapshot)
    assert runner["runner_state"] == "OPERATOR_PAUSED", (name, runner)
    assert runner["pause_reason"] == "OPERATOR", (name, runner)
    assert runner["stop_reason"] is None, (name, runner)
    assert runner["finished_at"] is None, (name, runner)
    assert runner["started_at"] is not None, (name, runner)
    admin = _assert_admin(
        snapshot,
        ["SESSION_CREATED", "SESSION_STARTED", "SESSION_PAUSED"],
        name=name,
    )
    assert admin[2]["payload"] == {"reason": "OPERATOR"}, admin[2]
    assert int(admin[2]["sim_ms"]) == int(runner["sim_ms"]), (admin[2], runner)
    assert _events(snapshot)[-1]["event_type"] == "SESSION_PAUSED", name
    assert _truth(snapshot)["installed_version"] == STARTING_VERSION, name
    assert snapshot["vehicle"]["last_confirmed_version"] == STARTING_VERSION, name


def _assert_cancelled(snapshot: dict[str, Any], *, name: str) -> None:
    """The cancelled survivor keeps its stop reason, version and last event."""

    runner = _runner(snapshot)
    assert runner["runner_state"] == "CANCELLED", (name, runner)
    assert runner["stop_reason"] == "CANCELLED", (name, runner)
    assert runner["pause_reason"] is None, (name, runner)
    assert runner["finished_at"] is not None, (name, runner)
    admin = _assert_admin(
        snapshot,
        ["SESSION_CREATED", "SESSION_STARTED", "SESSION_CANCELLED"],
        name=name,
    )
    assert admin[2]["payload"] == {}, admin[2]
    assert int(admin[2]["sim_ms"]) == int(runner["sim_ms"]), (admin[2], runner)
    last = _events(snapshot)[-1]
    assert last["event_type"] == "SESSION_CANCELLED", (name, last)
    assert int(last["event_id"]) == int(runner["last_event_id"]), (name, last)
    assert _summary(snapshot)["observed_outcome"] == "PENDING", (name, _summary(snapshot))
    assert _truth(snapshot)["installed_version"] == STARTING_VERSION, name
    assert snapshot["vehicle"]["last_confirmed_version"] == STARTING_VERSION, name


def _assert_pause_event(
    event: dict[str, Any], *, name: str, reason: str, expected_sim: int
) -> dict[str, Any]:
    """One takeover pause event: the right reason, second, visibility and payload."""

    assert event["event_type"] == "RESTART_PAUSED", (name, event)
    assert int(event["sim_ms"]) == expected_sim, (name, event, expected_sim)
    assert (event["visibility"], int(event["schema_version"])) == ("ADMIN", 1), (name, event)
    assert event["payload"] == {"reason": reason, "previous_state": "RUNNING"}, (name, event)
    return event


def _assert_takeover_pause(
    snapshot: dict[str, Any], *, name: str, reason: str, expected_sim: int
) -> dict[str, Any]:
    """A RUNNING session is now RESTART_PAUSED at the same second, one pause event."""

    runner = _runner(snapshot)
    events = _events(snapshot)
    assert runner["runner_state"] == "RESTART_PAUSED", (name, runner)
    assert runner["pause_reason"] == reason, (name, runner)
    assert runner["stop_reason"] is None, (name, runner)
    assert runner["finished_at"] is None, (name, runner)
    assert int(runner["sim_ms"]) == expected_sim, (name, runner, expected_sim)
    pause = _assert_pause_event(events[-1], name=name, reason=reason, expected_sim=expected_sim)
    assert int(pause["event_id"]) == int(runner["last_event_id"]), (name, pause, runner)
    return pause


# --------------------------------------------------------------------------------------
# Database reads and waits (state, never a fixed sleep)
# --------------------------------------------------------------------------------------


async def _runner_rows(
    db: asyncpg.Connection, specs: Sequence[SessionSpec]
) -> dict[str, dict[str, Any]]:
    rows = await db.fetch(
        "SELECT session_id, runner_state, pause_reason, stop_reason, speed, sim_ms, "
        "last_event_id, last_public_id, owner_epoch, started_at, finished_at "
        "FROM runner.runner_states"
    )
    by_id = {row["session_id"]: dict(row) for row in rows}
    result: dict[str, dict[str, Any]] = {}
    for spec in specs:
        row = by_id.get(spec.uid)
        assert row is not None, f"runner row for {spec.name} is missing"
        result[spec.name] = row
    return result


async def _session_snapshot(db: asyncpg.Connection, spec: SessionSpec) -> dict[str, Any]:
    """Full rows of every table belonging to one session, plus its vehicle row."""

    rows = await all_session_rows(db, spec.uid)
    raw_vehicle = await db.fetchval(
        "SELECT to_jsonb(v)::text FROM observed.vehicles AS v "
        "JOIN runner.update_sessions AS u ON u.vehicle_id = v.id WHERE u.id = $1",
        spec.uid,
    )
    assert raw_vehicle is not None, f"vehicle row for {spec.name} is missing"
    return {"rows": rows, "vehicle": json.loads(raw_vehicle)}


async def _snapshot_all(
    db: asyncpg.Connection, specs: Sequence[SessionSpec]
) -> dict[str, dict[str, Any]]:
    return {spec.name: await _session_snapshot(db, spec) for spec in specs}


async def _wait_for_progress(
    db: asyncpg.Connection,
    specs: Sequence[SessionSpec],
    threshold: int,
    *,
    timeout: float = 90.0,
) -> dict[str, dict[str, Any]]:
    """Wait until every session is at least ``threshold`` simulated ms; all RUNNING."""

    deadline = time.monotonic() + timeout
    while True:
        rows = await _runner_rows(db, specs)
        wrong = {
            name: (row["runner_state"], row["sim_ms"])
            for name, row in rows.items()
            if row["runner_state"] != "RUNNING"
        }
        assert not wrong, f"a session stopped running before the crash was staged: {wrong}"
        if all(int(row["sim_ms"]) >= threshold for row in rows.values()):
            return rows
        assert time.monotonic() < deadline, (
            f"sessions did not reach sim_ms {threshold} within {timeout}s: "
            f"{ {name: row['sim_ms'] for name, row in rows.items()} }"
        )
        await asyncio.sleep(0.02)


async def _wait_for_sim(
    db: asyncpg.Connection,
    spec: SessionSpec,
    target: int,
    *,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Wait until one session reached ``target`` simulated ms (it must be RUNNING)."""

    deadline = time.monotonic() + timeout
    while True:
        row = (await _runner_rows(db, [spec]))[spec.name]
        assert row["runner_state"] == "RUNNING", (spec.name, row)
        if int(row["sim_ms"]) >= target:
            return row
        assert time.monotonic() < deadline, (
            f"{spec.name} did not reach sim_ms {target} within {timeout}s: {row}"
        )
        await asyncio.sleep(0.01)


async def _wait_for_finished(
    db: asyncpg.Connection,
    specs: Sequence[SessionSpec],
    *,
    timeout: float = 150.0,
) -> dict[str, dict[str, Any]]:
    """Wait until all listed sessions are FINISHED; no other state is acceptable."""

    deadline = time.monotonic() + timeout
    while True:
        rows = await _runner_rows(db, specs)
        wrong = {
            name: (row["runner_state"], row["pause_reason"], row["sim_ms"])
            for name, row in rows.items()
            if row["runner_state"] not in ("RUNNING", "FINISHED")
        }
        assert not wrong, f"a session stopped running without being asked: {wrong}"
        if all(row["runner_state"] == "FINISHED" for row in rows.values()):
            return rows
        assert time.monotonic() < deadline, (
            f"sessions did not finish within {timeout}s: "
            f"{ {name: (row['runner_state'], row['sim_ms']) for name, row in rows.items()} }"
        )
        await asyncio.sleep(0.05)


# --------------------------------------------------------------------------------------
# HTTP command helpers
# --------------------------------------------------------------------------------------


def _ok(response: httpx.Response, label: str) -> dict[str, Any]:
    assert response.status_code == 200, (
        f"{label}: expected 200, got {response.status_code}: {response.text[:500]}"
    )
    return response.json()


def _assert_conflict(
    response: httpx.Response,
    *,
    label: str,
    state: str,
    allowed: Sequence[str],
) -> None:
    assert response.status_code == 409, (
        f"{label}: expected 409, got {response.status_code}: {response.text[:500]}"
    )
    body = response.json()
    assert body["code"] == "CONFLICT", (label, body)
    details = body["details"]
    assert details["state"] == state, (label, details)
    assert details["allowed"] == list(allowed), (label, details)
    assert details["allowed_commands"] == list(allowed), (label, details)


def _create_sessions(server: support.ApiServer, specs: Sequence[SessionSpec]) -> None:
    """Create one vehicle and CREATED session per spec through the public API."""

    with httpx.Client(base_url=server.api_url, timeout=30.0) as client:
        scenario_ids: dict[str, str] = {}
        for spec in specs:
            if spec.scenario not in scenario_ids:
                scenario_ids[spec.scenario] = support.scenario_id_by_slug(client, spec.scenario)
            vehicle = support.create_vehicle(
                client, code=spec.vehicle_code, version=STARTING_VERSION
            )
            session = support.create_session(
                client,
                vehicle["id"],
                scenario_ids[spec.scenario],
                target_version=TARGET_VERSION,
                seed=spec.seed,
                speed=spec.speed,
            )
            assert session["runner_state"] == "CREATED", session
            assert session["sim_ms"] == 0, session
            assert session["speed"] == spec.speed, session
            spec.session_id = str(session["id"])
            spec.vehicle_id = str(vehicle["id"])


async def _start_sessions(client: httpx.AsyncClient, specs: Sequence[SessionSpec]) -> None:
    for spec in specs:
        response = await client.post(f"/sessions/{spec.session_id}/start", timeout=30.0)
        body = _ok(response, f"start {spec.name}")
        assert body["runner_state"] == "RUNNING", (spec.name, body)
        assert body["sim_ms"] == 0, (spec.name, body)
        assert body["speed"] == spec.speed, (spec.name, body)


async def _pause_session(client: httpx.AsyncClient, spec: SessionSpec) -> None:
    body = _ok(
        await client.post(f"/sessions/{spec.session_id}/pause", timeout=30.0),
        f"pause {spec.name}",
    )
    assert body["runner_state"] == "OPERATOR_PAUSED", (spec.name, body)
    assert body["pause_reason"] == "OPERATOR", (spec.name, body)


async def _cancel_session(client: httpx.AsyncClient, spec: SessionSpec) -> None:
    body = _ok(
        await client.post(f"/sessions/{spec.session_id}/cancel", timeout=30.0),
        f"cancel {spec.name}",
    )
    assert body["runner_state"] == "CANCELLED", (spec.name, body)
    assert body["pause_reason"] is None, (spec.name, body)


async def _set_speed(client: httpx.AsyncClient, spec: SessionSpec, speed: int) -> dict[str, Any]:
    body = _ok(
        await client.patch(
            f"/sessions/{spec.session_id}/speed", json={"speed": speed}, timeout=30.0
        ),
        f"set speed of {spec.name} to {speed}",
    )
    assert body["speed"] == speed, (spec.name, body)
    assert body["requested_speed"] == speed, (spec.name, body)
    return body


# --------------------------------------------------------------------------------------
# Commands in flight when the ownership row is held
# --------------------------------------------------------------------------------------


def _queue_blocked_commands(
    client: httpx.AsyncClient, by_name: dict[str, SessionSpec]
) -> dict[str, asyncio.Task[httpx.Response]]:
    """Four commands on four sessions, each blocked on the ownership row.

    * resume the operator-paused survivor: a lost answer leaves it OPERATOR_PAUSED;
    * pause the plain running session: a lost answer leaves it RUNNING for takeover;
    * restore the speed of the changed session: a lost answer keeps the stored speed;
    * cancel the third running session: a lost answer leaves it RUNNING for takeover.
    """

    return {
        "resume paused": asyncio.create_task(
            client.post(f"/sessions/{by_name['paused'].session_id}/resume", timeout=30.0)
        ),
        "pause running": asyncio.create_task(
            client.post(f"/sessions/{by_name['running'].session_id}/pause", timeout=30.0)
        ),
        "speed change": asyncio.create_task(
            client.patch(
                f"/sessions/{by_name['speed'].session_id}/speed",
                json={"speed": KILL_SPEED},
                timeout=30.0,
            )
        ),
        "cancel running": asyncio.create_task(
            client.post(
                f"/sessions/{by_name['cancel_after_resume'].session_id}/cancel", timeout=30.0
            )
        ),
    }


async def _wait_for_blocked_commands(
    urls: DatabaseUrls, *, expected: int, timeout: float = 15.0
) -> list[dict[str, Any]]:
    """Wait until ``expected`` application commands wait on the locked ownership row."""

    deadline = time.monotonic() + timeout
    last: list[dict[str, Any]] = []
    async with connected(urls.maintenance_dsn) as observer:
        while True:
            rows = await observer.fetch(
                "SELECT pid, usename, state, wait_event_type, wait_event, query "
                "FROM pg_stat_activity WHERE datname = $1 AND wait_event_type = 'Lock' "
                "AND query LIKE '%runner_ownership%'",
                urls.database,
            )
            last = [dict(row) for row in rows]
            if len(last) >= expected:
                return last
            assert time.monotonic() < deadline, (
                f"only {len(last)} of {expected} commands wait on the ownership row: {last}"
            )
            await asyncio.sleep(0.02)


async def _collect(
    tasks: dict[str, asyncio.Task[httpx.Response]],
    *,
    label: str,
    timeout: float = 30.0,
) -> dict[str, Any]:
    try:
        values = await asyncio.wait_for(
            asyncio.gather(*tasks.values(), return_exceptions=True), timeout
        )
    except TimeoutError:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        raise AssertionError(f"{label}: the blocked commands did not settle") from None
    return dict(zip(tasks, values, strict=True))


def _assert_lost_commands(outcomes: dict[str, Any], *, label: str) -> None:
    """The commands were still waiting when the server/database died: none committed."""

    for command, outcome in outcomes.items():
        if isinstance(outcome, httpx.Response):
            assert outcome.status_code >= 500, (
                f"{label}: {command!r} was blocked on the ownership row while the server died "
                f"and must not have committed, yet it answered {outcome.status_code}: "
                f"{outcome.text[:300]}"
            )
        else:
            assert isinstance(outcome, BaseException), (
                f"{label}: {command!r} returned an unexpected value {outcome!r}"
            )


# --------------------------------------------------------------------------------------
# Runner log checks
# --------------------------------------------------------------------------------------


def _paused_log_fields(log: str) -> dict[str, dict[str, str]]:
    """The one safe ``runner: paused`` line per paused session, keyed by session id."""

    fields: dict[str, dict[str, str]] = {}
    for line in log.splitlines():
        if "runner: paused " not in line:
            continue
        pairs = {
            token.split("=", 1)[0]: token.split("=", 1)[1]
            for token in line.split()[2:]
            if "=" in token
        }
        assert "session_id" in pairs and "reason" in pairs, line
        assert pairs["session_id"] not in fields, f"duplicate paused log line: {line}"
        fields[pairs["session_id"]] = pairs
    return fields


def _assert_paused_log(log: str, expected: dict[str, tuple[str, int]], *, label: str) -> None:
    actual = _paused_log_fields(log)
    assert set(actual) == set(expected), (
        f"{label}: paused log lines name {sorted(actual)}, expected {sorted(expected)}"
    )
    for session_id, (reason, sim_ms) in expected.items():
        fields = actual[session_id]
        assert fields["reason"] == reason, (label, fields)
        assert int(fields["sim_ms"]) == sim_ms, (label, fields)
        assert fields["error"] == "none" and fields["sqlstate"] == "none", (label, fields)


def _assert_clean_runner_log(log: str, *, label: str) -> None:
    for needle in ("runner: task failed", "runner: takeover failed", "reason=PAUSE_ERROR"):
        assert needle not in log, f"{label}: unexpected runner error log {needle!r}"


# --------------------------------------------------------------------------------------
# One takeover and the commands after recovery (shared by both crash types)
# --------------------------------------------------------------------------------------


def _assert_takeover_from_killed(
    killed: dict[str, dict[str, Any]],
    after: dict[str, dict[str, Any]],
    *,
    reason: str,
    epoch: int,
    killed_rows: dict[str, dict[str, Any]],
) -> None:
    """Compare the post-kill snapshot with the post-takeover snapshot."""

    for name in SURVIVOR_NAMES:
        assert after[name] == killed[name], (
            f"{name}: takeover changed a session that was not RUNNING"
        )
    for name in ROLE_NAMES:
        before_row = _runner(killed[name])
        after_row = _runner(after[name])
        assert _unchanged_tables(after[name]) == _unchanged_tables(killed[name]), (
            f"{name}: takeover changed data outside the runner row and event log"
        )
        assert _events(after[name])[:-1] == _events(killed[name]), (
            f"{name}: takeover did not append exactly one event"
        )
        assert int(after_row["last_event_id"]) == int(before_row["last_event_id"]) + 1, (name,)
        assert int(after_row["sim_ms"]) == int(before_row["sim_ms"]), (name,)
        assert int(after_row["owner_epoch"]) == epoch, (name, after_row, epoch)
        for field in ("session_id", "speed", "stop_reason", "started_at", "finished_at"):
            assert after_row[field] == before_row[field], (name, field, after_row, before_row)
        expected_sim = int(killed_rows[name]["sim_ms"])
        _assert_takeover_pause(after[name], name=name, reason=reason, expected_sim=expected_sim)


AFTER_TAKEOVER_ADMIN: dict[str, list[str]] = {
    "paused": ["SESSION_CREATED", "SESSION_STARTED", "SESSION_PAUSED"],
    "cancelled": ["SESSION_CREATED", "SESSION_STARTED", "SESSION_CANCELLED"],
    "running": ["SESSION_CREATED", "SESSION_STARTED", "RESTART_PAUSED"],
    "speed": ["SESSION_CREATED", "SESSION_STARTED", "SPEED_CHANGED", "RESTART_PAUSED"],
    "cancel_after_resume": ["SESSION_CREATED", "SESSION_STARTED", "RESTART_PAUSED"],
}

KILLED_ADMIN: dict[str, list[str]] = {
    "paused": ["SESSION_CREATED", "SESSION_STARTED", "SESSION_PAUSED"],
    "cancelled": ["SESSION_CREATED", "SESSION_STARTED", "SESSION_CANCELLED"],
    "running": ["SESSION_CREATED", "SESSION_STARTED"],
    "speed": ["SESSION_CREATED", "SESSION_STARTED", "SPEED_CHANGED"],
    "cancel_after_resume": ["SESSION_CREATED", "SESSION_STARTED"],
}


async def _exercise_after_recovery(
    client: httpx.AsyncClient,
    urls: DatabaseUrls,
    specs: Sequence[SessionSpec],
    *,
    reason: str,
) -> dict[str, dict[str, Any]]:
    """Commands after the takeover, then run the three survivors to their finish."""

    by = {spec.name: spec for spec in specs}
    async with connected(urls.owner_dsn) as db:
        before = await _snapshot_all(db, specs)

    # A repeated pause on RESTART_PAUSED is 200 unchanged; it must not become an
    # operator pause.  Start is not a resume and answers 409 with the state and allowed
    # commands.
    paused_row = _runner(before["running"])
    body = _ok(
        await client.post(f"/sessions/{by['running'].session_id}/pause", timeout=30.0),
        "pause a restart-paused session",
    )
    assert body["runner_state"] == "RESTART_PAUSED", body
    assert body["pause_reason"] == reason, body
    assert body["last_event_id"] == paused_row["last_public_id"], body
    assert body["sim_ms"] == paused_row["sim_ms"], body
    _assert_conflict(
        await client.post(f"/sessions/{by['running'].session_id}/start", timeout=30.0),
        label="start a restart-paused session",
        state="RESTART_PAUSED",
        allowed=["pause", "resume", "cancel", "speed"],
    )

    # Cancel on an already CANCELLED session is 200 unchanged; every other command is
    # 409 naming CANCELLED and only cancel.
    cancelled_row = _runner(before["cancelled"])
    body = _ok(
        await client.post(f"/sessions/{by['cancelled'].session_id}/cancel", timeout=30.0),
        "cancel a cancelled session",
    )
    assert body["runner_state"] == "CANCELLED", body
    assert body["last_event_id"] == cancelled_row["last_public_id"], body
    assert body["sim_ms"] == cancelled_row["sim_ms"], body
    for action in ("start", "pause", "resume"):
        _assert_conflict(
            await client.post(f"/sessions/{by['cancelled'].session_id}/{action}", timeout=30.0),
            label=f"{action} a cancelled session",
            state="CANCELLED",
            allowed=["cancel"],
        )
    _assert_conflict(
        await client.patch(
            f"/sessions/{by['cancelled'].session_id}/speed",
            json={"speed": 60},
            timeout=30.0,
        ),
        label="change speed of a cancelled session",
        state="CANCELLED",
        allowed=["cancel"],
    )

    # The lost speed change is retried after the takeover.  A speed change on a
    # paused session is stored without an event on a tick: old 30, new 120 at the same
    # simulated second, still RESTART_PAUSED.
    speed_row = _runner(before["speed"])
    assert speed_row["speed"] == str(SPEED_CHANGE_TO), speed_row
    body = _ok(
        await client.patch(
            f"/sessions/{by['speed'].session_id}/speed",
            json={"speed": KILL_SPEED},
            timeout=30.0,
        ),
        "restore the speed while restart-paused",
    )
    assert body["runner_state"] == "RESTART_PAUSED", body
    assert body["pause_reason"] == reason, body
    assert body["speed"] == KILL_SPEED and body["requested_speed"] == KILL_SPEED, body
    assert body["last_event_id"] == speed_row["last_public_id"] + 1, body
    assert body["sim_ms"] == speed_row["sim_ms"], body
    speed_change_body = body

    # A pause on the operator-paused survivor is 200 unchanged: no event, same second,
    # same pause reason.
    paused_base = _runner(before["paused"])
    body = _ok(
        await client.post(f"/sessions/{by['paused'].session_id}/pause", timeout=30.0),
        "pause an operator-paused session",
    )
    assert body["runner_state"] == "OPERATOR_PAUSED", body
    assert body["pause_reason"] == "OPERATOR", body
    assert body["last_event_id"] == paused_base["last_public_id"], body
    assert body["sim_ms"] == paused_base["sim_ms"], body

    # Resume all four paused rows: the operator-paused survivor and the three sessions
    # taken over as RESTART_PAUSED.  The speed change above is the base for the speed
    # session's cursor.
    def _public(row: dict[str, Any]) -> dict[str, Any]:
        # API answers carry the public event number, raw rows the internal cursor.
        return {**row, "last_event_id": row["last_public_id"]}

    resume_base = {
        "paused": _public(_runner(before["paused"])),
        "running": _public(_runner(before["running"])),
        "speed": speed_change_body,
        "cancel_after_resume": _public(_runner(before["cancel_after_resume"])),
    }
    for name in ("paused", "running", "speed", "cancel_after_resume"):
        base = resume_base[name]
        body = _ok(
            await client.post(f"/sessions/{by[name].session_id}/resume", timeout=30.0),
            f"resume {name}",
        )
        assert body["runner_state"] == "RUNNING", (name, body)
        assert body["pause_reason"] is None, (name, body)
        assert body["speed"] == KILL_SPEED, (name, body)
        assert body["sim_ms"] == base["sim_ms"], (name, body, base)
        assert body["last_event_id"] == base["last_event_id"] + 1, (name, body, base)

    # The resumed session ticks first and is then cancelled in the middle of its run.
    restart_sim = int(resume_base["cancel_after_resume"]["sim_ms"])
    async with connected(urls.owner_dsn) as db:
        await _wait_for_sim(db, by["cancel_after_resume"], restart_sim + CANCEL_AFTER_RESUME_MS)
    body = _ok(
        await client.post(f"/sessions/{by['cancel_after_resume'].session_id}/cancel", timeout=30.0),
        "cancel the resumed session",
    )
    assert body["runner_state"] == "CANCELLED", body
    assert int(body["sim_ms"]) >= restart_sim + CANCEL_AFTER_RESUME_MS, body
    assert int(body["sim_ms"]) % 1_000 == 0, body
    assert (
        int(body["last_event_id"]) > int(resume_base["cancel_after_resume"]["last_event_id"]) + 1
    ), body

    async with connected(urls.owner_dsn) as db:
        after_cancel = await _session_snapshot(db, by["cancel_after_resume"])
        await _wait_for_finished(db, [by[name] for name in ("paused", "running", "speed")])
        final = await _snapshot_all(db, specs)

    # The two cancelled sessions must not tick while the others run out their last
    # simulated seconds: the final snapshots are still the ones taken at their cancel.
    assert final["cancelled"] == before["cancelled"], (
        "the cancelled session changed while other sessions finished"
    )
    assert final["cancel_after_resume"] == after_cancel, (
        "the cancelled resumed session changed while other sessions finished"
    )
    return final


FINAL_ADMIN: dict[str, list[str]] = {
    "paused": [
        "SESSION_CREATED",
        "SESSION_STARTED",
        "SESSION_PAUSED",
        "SESSION_RESUMED",
        "SESSION_FINISHED",
    ],
    "cancelled": ["SESSION_CREATED", "SESSION_STARTED", "SESSION_CANCELLED"],
    "running": [
        "SESSION_CREATED",
        "SESSION_STARTED",
        "RESTART_PAUSED",
        "SESSION_RESUMED",
        "SESSION_FINISHED",
    ],
    "speed": [
        "SESSION_CREATED",
        "SESSION_STARTED",
        "SPEED_CHANGED",
        "RESTART_PAUSED",
        "SPEED_CHANGED",
        "SESSION_RESUMED",
        "SESSION_FINISHED",
    ],
    "cancel_after_resume": [
        "SESSION_CREATED",
        "SESSION_STARTED",
        "RESTART_PAUSED",
        "SESSION_RESUMED",
        "SESSION_CANCELLED",
    ],
}


def _assert_final_snapshots(
    snapshots: dict[str, dict[str, Any]],
    specs: Sequence[SessionSpec],
    *,
    reason: str,
) -> None:
    """One terminal outcome per session, exact admin event order and final versions."""

    assert set(snapshots) == {spec.name for spec in specs}
    for spec in specs:
        # A FINISHED runner's terminal tick wrote the checkpoint together with its last
        # event; a CANCELLED runner keeps the checkpoint of its last tick, one event
        # (SESSION_CANCELLED) behind the runner cursor.
        _assert_event_log(
            snapshots[spec.name],
            name=spec.name,
            exact_checkpoint=spec.name in ("paused", "running", "speed"),
        )
        _assert_admin(snapshots[spec.name], FINAL_ADMIN[spec.name], name=spec.name)

    # paused by the operator, then resumed once: no takeover pause anywhere.
    snap = snapshots["paused"]
    admin = _admin_events(snap)
    row = _runner(snap)
    assert admin[2]["payload"] == {"reason": "OPERATOR"}, admin[2]
    assert int(admin[2]["sim_ms"]) == int(admin[3]["sim_ms"]), (admin[2], admin[3])
    assert admin[3]["payload"] == {
        "speed": KILL_SPEED,
        "engine_version": ENGINE_VERSION,
    }, admin[3]
    assert admin[4]["sim_ms"] == row["sim_ms"], (admin[4], row)
    assert admin[4]["payload"] == {"observed_outcome": FINISHED_OUTCOME["paused"]}, admin[4]
    assert row["runner_state"] == "FINISHED", row
    assert row["pause_reason"] is None, row
    assert row["stop_reason"] == "TRANSFER_TIMEOUT", row
    assert int(row["sim_ms"]) == 740_000, row
    assert row["finished_at"] is not None, row
    assert _summary(snap)["observed_outcome"] == FINISHED_OUTCOME["paused"], _summary(snap)
    assert _truth(snap)["installed_version"] == STARTING_VERSION, _truth(snap)
    assert snap["vehicle"]["last_confirmed_version"] == STARTING_VERSION, snap["vehicle"]

    # The session cancelled before the crash is still the same CANCELLED row; a
    # repeated cancel wrote nothing and it never finished or resumed.
    snap = snapshots["cancelled"]
    _assert_cancelled(snap, name="cancelled")
    assert _runner(snap)["runner_state"] == "CANCELLED"

    # Plain running session: RESTART_PAUSED at the same second, resumed at it, one
    # finish; stale_display confirms COMPLETED and installs the target version.
    snap = snapshots["running"]
    admin = _admin_events(snap)
    row = _runner(snap)
    _assert_pause_event(
        admin[2], name="running", reason=reason, expected_sim=int(admin[2]["sim_ms"])
    )
    assert admin[3]["payload"] == {
        "speed": KILL_SPEED,
        "engine_version": ENGINE_VERSION,
    }, admin[3]
    assert int(admin[3]["sim_ms"]) == int(admin[2]["sim_ms"]), (admin[2], admin[3])
    assert admin[4]["sim_ms"] == row["sim_ms"], (admin[4], row)
    assert admin[4]["payload"] == {"observed_outcome": FINISHED_OUTCOME["running"]}, admin[4]
    assert row["runner_state"] == "FINISHED", row
    assert row["pause_reason"] is None, row
    assert row["stop_reason"] == "COMPLETED", row
    assert int(row["sim_ms"]) == 1_095_000, row
    assert _summary(snap)["observed_outcome"] == FINISHED_OUTCOME["running"], _summary(snap)
    assert _truth(snap)["installed_version"] == TARGET_VERSION, _truth(snap)
    assert snap["vehicle"]["last_confirmed_version"] == TARGET_VERSION, snap["vehicle"]

    # Speed session: committed 120 -> 30, takeover at the changed speed, a retried
    # 30 -> 120 while RESTART_PAUSED at the same second, then resume and UNCONFIRMED.
    snap = snapshots["speed"]
    admin = _admin_events(snap)
    row = _runner(snap)
    assert admin[2]["payload"] == {"old_speed": KILL_SPEED, "new_speed": SPEED_CHANGE_TO}, admin[2]
    first_speed_sim = int(admin[2]["sim_ms"])
    restart_sim = int(admin[3]["sim_ms"])
    assert restart_sim > first_speed_sim, (admin[2], admin[3])
    _assert_pause_event(admin[3], name="speed", reason=reason, expected_sim=restart_sim)
    assert admin[4]["payload"] == {
        "old_speed": SPEED_CHANGE_TO,
        "new_speed": KILL_SPEED,
    }, admin[4]
    assert int(admin[4]["sim_ms"]) == restart_sim, (admin[4], admin[3])
    assert admin[5]["payload"] == {
        "speed": KILL_SPEED,
        "engine_version": ENGINE_VERSION,
    }, admin[5]
    assert int(admin[5]["sim_ms"]) == restart_sim, (admin[5], admin[3])
    assert admin[6]["sim_ms"] == row["sim_ms"], (admin[6], row)
    assert admin[6]["payload"] == {"observed_outcome": FINISHED_OUTCOME["speed"]}, admin[6]
    assert row["runner_state"] == "FINISHED", row
    assert row["pause_reason"] is None, row
    assert row["stop_reason"] == "COMPLETED", row
    assert row["speed"] == str(KILL_SPEED), row
    assert int(row["sim_ms"]) == 1_095_000, row
    assert _summary(snap)["observed_outcome"] == FINISHED_OUTCOME["speed"], _summary(snap)
    assert _truth(snap)["installed_version"] == TARGET_VERSION, _truth(snap)
    # No terminal COMPLETED report is delivered in this scenario, so the vehicle keeps
    # the starting version while the private truth already has the installed target.
    assert snap["vehicle"]["last_confirmed_version"] == STARTING_VERSION, snap["vehicle"]

    # Resumed after recovery and cancelled in the middle of its run: one cancel event,
    # stop_reason CANCELLED, versions and measured outcome untouched.
    snap = snapshots["cancel_after_resume"]
    admin = _admin_events(snap)
    row = _runner(snap)
    restart_sim = int(admin[2]["sim_ms"])
    _assert_pause_event(
        admin[2], name="cancel_after_resume", reason=reason, expected_sim=restart_sim
    )
    assert admin[3]["payload"] == {
        "speed": KILL_SPEED,
        "engine_version": ENGINE_VERSION,
    }, admin[3]
    assert int(admin[3]["sim_ms"]) == restart_sim, (admin[3], admin[2])
    assert admin[4]["payload"] == {}, admin[4]
    assert int(admin[4]["sim_ms"]) == int(row["sim_ms"]), (admin[4], row)
    assert int(admin[4]["sim_ms"]) >= restart_sim + CANCEL_AFTER_RESUME_MS, (admin[4], admin[2])
    assert int(row["sim_ms"]) % 1_000 == 0, row
    assert row["runner_state"] == "CANCELLED", row
    assert row["stop_reason"] == "CANCELLED" and row["pause_reason"] is None, row
    assert row["finished_at"] is not None, row
    assert _events(snap)[-1]["event_type"] == "SESSION_CANCELLED", _events(snap)[-1]
    assert _summary(snap)["observed_outcome"] == "PENDING", _summary(snap)
    assert _truth(snap)["installed_version"] == STARTING_VERSION, _truth(snap)
    assert snap["vehicle"]["last_confirmed_version"] == STARTING_VERSION, snap["vehicle"]


# --------------------------------------------------------------------------------------
# SIGKILL: takeover, a repeated takeover, commands, finish
# --------------------------------------------------------------------------------------


@dataclasses.dataclass
class SigkillReport:
    ports: list[int]
    elapsed: float
    blocked_commands: int


async def _run_sigkill_scenario(urls: DatabaseUrls, tmp_path: pathlib.Path) -> SigkillReport:
    started = time.monotonic()
    servers: list[support.ApiServer] = []
    ports: list[int] = []
    launch_number = 0

    def launch() -> support.ApiServer:
        nonlocal launch_number
        launch_number += 1
        server = support.start_api_server(
            urls, tmp_path / f"sigkill-server-{launch_number:02d}.log", timeout=60.0
        )
        servers.append(server)
        ports.append(server.port)
        return server

    server_a = launch()
    specs = _new_specs()
    by = {spec.name: spec for spec in specs}
    try:
        _create_sessions(server_a, specs)
        async with httpx.AsyncClient(base_url=server_a.api_url, timeout=30.0) as client:
            await _start_sessions(client, specs)
            async with connected(urls.owner_dsn) as db:
                await _wait_for_progress(db, specs, PROGRESS_MS)
                await _pause_session(client, by["paused"])
                await _cancel_session(client, by["cancelled"])
                changed = await _set_speed(client, by["speed"], SPEED_CHANGE_TO)
                # One tick at the changed speed puts the runner and checkpoint cursors
                # back in step before the crash.
                await _wait_for_sim(db, by["speed"], int(changed["sim_ms"]) + 1_000)
                stable_before = {
                    name: await _session_snapshot(db, by[name]) for name in SURVIVOR_NAMES
                }
                _assert_operator_paused(stable_before["paused"], name="paused")
                _assert_cancelled(stable_before["cancelled"], name="cancelled")
                rows = await _runner_rows(db, specs)
                for name in ROLE_NAMES:
                    assert rows[name]["runner_state"] == "RUNNING", (name, rows[name])
                assert rows["speed"]["speed"] == str(SPEED_CHANGE_TO), rows["speed"]
                epoch_before = await _ownership_epoch(db)

            # Hold the ownership row and queue four commands; wait until every one of
            # them really waits for that row, then SIGKILL the server.
            lock_conn = await asyncpg.connect(urls.owner_dsn)
            try:
                transaction = lock_conn.transaction()
                await transaction.start()
                await lock_conn.fetchval("SELECT epoch FROM runner.runner_ownership FOR UPDATE")
                tasks = _queue_blocked_commands(client, by)
                blocked = await _wait_for_blocked_commands(urls, expected=len(tasks))
                _kill9(server_a)
                await transaction.rollback()
            finally:
                with contextlib.suppress(Exception):
                    await lock_conn.close()
            outcomes = await _collect(tasks, label="SIGKILL")
            _assert_lost_commands(outcomes, label="SIGKILL")
            log_a = server_a.read_log()

        async with connected(urls.owner_dsn) as db:
            assert await _ownership_epoch(db) == epoch_before, (
                "a takeover happened before a new server was started"
            )
            killed = await _snapshot_all(db, specs)
            killed_rows = await _runner_rows(db, specs)
        _assert_paused_log(log_a, {}, label="server before SIGKILL")
        _assert_clean_runner_log(log_a, label="server before SIGKILL")

        assert killed["paused"] == stable_before["paused"], "pause changed around the SIGKILL"
        assert killed["cancelled"] == stable_before["cancelled"], (
            "cancelled session changed around the SIGKILL"
        )
        _assert_operator_paused(killed["paused"], name="paused")
        _assert_cancelled(killed["cancelled"], name="cancelled")
        for name in ROLE_NAMES:
            assert killed_rows[name]["runner_state"] == "RUNNING", (name, killed_rows[name])
            _assert_event_log(killed[name], name=name, exact_checkpoint=True)
        _assert_event_log(killed["paused"], name="paused")
        _assert_event_log(killed["cancelled"], name="cancelled")
        for name, expected in KILLED_ADMIN.items():
            _assert_admin(killed[name], expected, name=f"killed/{name}")
        assert killed_rows["speed"]["speed"] == str(SPEED_CHANGE_TO), killed_rows["speed"]
        speed_admin = _admin_events(killed["speed"])
        assert speed_admin[2]["payload"] == {
            "old_speed": KILL_SPEED,
            "new_speed": SPEED_CHANGE_TO,
        }, speed_admin[2]
        assert int(speed_admin[2]["sim_ms"]) == int(changed["sim_ms"]), speed_admin[2]
        for name in ROLE_NAMES:
            assert int(killed_rows[name]["sim_ms"]) > 0, (name, killed_rows[name])

        # The new server takes over: each RUNNING row becomes RESTART_PAUSED once.
        server_b = launch()
        async with connected(urls.owner_dsn) as db:
            epoch_b = await _ownership_epoch(db)
            assert epoch_b == epoch_before + 1, (epoch_before, epoch_b)
            after_b = await _snapshot_all(db, specs)
        _assert_takeover_from_killed(
            killed, after_b, reason="BACKEND_RESTART", epoch=epoch_b, killed_rows=killed_rows
        )
        for name in SURVIVOR_NAMES:
            assert after_b[name] == killed[name], (name, "takeover changed a survivor")
            _assert_event_log(after_b[name], name=name)
        for name in ROLE_NAMES:
            _assert_event_log(after_b[name], name=name)
        for name, expected in AFTER_TAKEOVER_ADMIN.items():
            _assert_admin(after_b[name], expected, name=f"takeover/{name}")
        log_b = server_b.read_log()
        _assert_paused_log(
            log_b,
            {
                by[name].session_id: ("BACKEND_RESTART", int(killed_rows[name]["sim_ms"]))
                for name in ROLE_NAMES
            },
            label="first takeover",
        )
        _assert_clean_runner_log(log_b, label="first takeover")

        # A second SIGKILL before any resume: takeover has no RUNNING row to touch, so
        # no row, event, checkpoint or cursor changes and only the ownership epoch rises.
        _kill9(server_b)
        server_c = launch()
        async with connected(urls.owner_dsn) as db:
            epoch_c = await _ownership_epoch(db)
            assert epoch_c == epoch_b + 1, (epoch_b, epoch_c)
            after_c = await _snapshot_all(db, specs)
        for spec in specs:
            assert after_c[spec.name] == after_b[spec.name], (
                f"{spec.name}: a repeated takeover changed the session"
            )
        log_c = server_c.read_log()
        _assert_paused_log(log_c, {}, label="repeated takeover")
        _assert_clean_runner_log(log_c, label="repeated takeover")

        async with httpx.AsyncClient(base_url=server_c.api_url, timeout=30.0) as client:
            final = await _exercise_after_recovery(client, urls, specs, reason="BACKEND_RESTART")
        _assert_final_snapshots(final, specs, reason="BACKEND_RESTART")
        return SigkillReport(
            ports=ports, elapsed=time.monotonic() - started, blocked_commands=len(blocked)
        )
    finally:
        for server in servers:
            with contextlib.suppress(Exception):
                server.stop()


def test_sigkill_with_commands_in_flight_preserves_paused_and_cancelled_sessions(
    runner_controls_urls: DatabaseUrls,
    tmp_path: pathlib.Path,
) -> None:
    report = asyncio.run(_run_sigkill_scenario(runner_controls_urls, tmp_path))
    assert report.blocked_commands == 4
    assert report.elapsed > 0
    _assert_no_uvicorn_leftovers(report.ports)


# --------------------------------------------------------------------------------------
# PostgreSQL immediate stop: takeover after the database comes back
# --------------------------------------------------------------------------------------


@dataclasses.dataclass
class PostgresCrashReport:
    ports: list[int]
    elapsed: float
    blocked_commands: int
    readiness_503: int
    live_status: int
    pg_stop_output: str


async def _run_postgres_crash_scenario(
    urls: DatabaseUrls, tmp_path: pathlib.Path
) -> PostgresCrashReport:
    topology = await _discover_postgres(urls)
    started = time.monotonic()
    server = support.start_api_server(urls, tmp_path / "postgres-crash-server.log", timeout=60.0)
    ports = [server.port]
    specs = _new_specs()
    by = {spec.name: spec for spec in specs}
    lock_conn: asyncpg.Connection | None = None
    pg_stopped = False
    try:
        _create_sessions(server, specs)
        async with httpx.AsyncClient(base_url=server.api_url, timeout=30.0) as client:
            await _start_sessions(client, specs)
            async with connected(urls.owner_dsn) as db:
                await _wait_for_progress(db, specs, PROGRESS_MS)
                await _pause_session(client, by["paused"])
                await _cancel_session(client, by["cancelled"])
                changed = await _set_speed(client, by["speed"], SPEED_CHANGE_TO)
                await _wait_for_sim(db, by["speed"], int(changed["sim_ms"]) + 1_000)
                stable_before = {
                    name: await _session_snapshot(db, by[name]) for name in SURVIVOR_NAMES
                }
                _assert_operator_paused(stable_before["paused"], name="paused")
                _assert_cancelled(stable_before["cancelled"], name="cancelled")
                rows = await _runner_rows(db, specs)
                for name in ROLE_NAMES:
                    assert rows[name]["runner_state"] == "RUNNING", (name, rows[name])
                assert rows["speed"]["speed"] == str(SPEED_CHANGE_TO), rows["speed"]
                epoch_before = await _ownership_epoch(db)

            # Hold the ownership row and queue four commands, then stop PostgreSQL
            # without a shutdown checkpoint while they wait for that row.
            lock_conn = await asyncpg.connect(urls.owner_dsn)
            transaction = lock_conn.transaction()
            await transaction.start()
            await lock_conn.fetchval("SELECT epoch FROM runner.runner_ownership FOR UPDATE")
            tasks = _queue_blocked_commands(client, by)
            blocked = await _wait_for_blocked_commands(urls, expected=len(tasks))
            async with connected(urls.owner_dsn) as db:
                read_at = time.monotonic()
                before_stop_rows = await _runner_rows(db, specs)
                before_stop = await _snapshot_all(db, specs)
            stop_output = _stop_postgres(topology)
            pg_stopped = True
            stop_time = time.monotonic()
            with contextlib.suppress(Exception):
                await lock_conn.close()
            lock_conn = None

            # While the database is down: the process lives, liveness answers, readiness
            # is 503, and the blocked commands cannot commit.
            unavailable = await _wait_for_http(
                client,
                server,
                "/health/ready",
                status=503,
                code="DATABASE_UNAVAILABLE",
                timeout=30.0,
            )
            live = await client.get(server.api_url + "/health/live", timeout=10.0)
            assert live.status_code == 200, live.text
            assert server.process is not None and server.process.poll() is None, (
                f"the API process exited while the database was down:\n{server.read_log()[-2000:]}"
            )
            assert not _postgres_accepts(topology.port), "PostgreSQL still accepts connections"
            outcomes = await _collect(tasks, label="PostgreSQL immediate stop")
            _assert_lost_commands(outcomes, label="PostgreSQL immediate stop")

            # The same process and the same data directory come back; the supervisor
            # finds the lock, raises the epoch and takes over once with DATABASE_LOST.
            _start_postgres(topology, tmp_path / "postgres-restart.log")
            await _wait_for_http(client, server, "/health/ready", status=200, timeout=60.0)

            async with connected(urls.owner_dsn) as db:
                epoch_after = await _ownership_epoch(db)
                assert epoch_after == epoch_before + 1, (epoch_before, epoch_after)
                recovered = await _snapshot_all(db, specs)
                recovered_rows = await _runner_rows(db, specs)

            for name in SURVIVOR_NAMES:
                assert recovered[name] == stable_before[name], (
                    f"{name}: takeover after the database stop changed a survivor"
                )
                _assert_event_log(recovered[name], name=name)
                _assert_admin(recovered[name], AFTER_TAKEOVER_ADMIN[name], name=name)
            _assert_operator_paused(recovered["paused"], name="paused")
            _assert_cancelled(recovered["cancelled"], name="cancelled")

            # 120x means 120 000 simulated milliseconds per real second; the extra two
            # seconds absorb a tick rounding at the boundary.
            cap = int(KILL_SPEED * 1_000 * (stop_time - read_at)) + 2_000
            for name in ROLE_NAMES:
                snap = recovered[name]
                row = _runner(snap)
                before_row = before_stop_rows[name]
                before_snap = before_stop[name]
                assert (
                    int(before_row["sim_ms"])
                    <= int(row["sim_ms"])
                    <= (int(before_row["sim_ms"]) + cap)
                ), (name, before_row, row, cap)
                assert int(row["owner_epoch"]) == epoch_after, (name, row, epoch_after)
                _assert_event_log(snap, name=name)
                _assert_admin(snap, AFTER_TAKEOVER_ADMIN[name], name=f"recovered/{name}")
                _assert_takeover_pause(
                    snap, name=name, reason="DATABASE_LOST", expected_sim=int(row["sim_ms"])
                )
                checkpoint = _checkpoint(snap)
                assert int(checkpoint["last_event_id"]) == int(row["last_event_id"]) - 1, (
                    f"{name}: takeover did not add exactly one event over the checkpoint cursor"
                )
                # Committed rows before the stop are a prefix of the recovered rows; the
                # takeover may only add the one pause event on top.
                for table in ("events", "telemetry", "transitions"):
                    earlier = _table(before_snap, table)
                    assert snap["rows"][table][: len(earlier)] == earlier, (
                        f"{name}: the recovered {table} rows do not start with the "
                        "rows committed before the stop"
                    )
                for table in ("summary", "truth", "session", "config"):
                    assert snap["rows"][table] == before_snap["rows"][table], (name, table)
                assert snap["vehicle"] == before_snap["vehicle"], name
                assert int(_checkpoint(before_snap)["sim_ms"]) <= int(row["sim_ms"]), name

            log = server.read_log()
            _assert_paused_log(
                log,
                {
                    by[name].session_id: ("DATABASE_LOST", int(recovered_rows[name]["sim_ms"]))
                    for name in ROLE_NAMES
                },
                label="database crash takeover",
            )
            _assert_clean_runner_log(log, label="database crash takeover")

            # Nothing resumes by itself during a lock check and a task sweep.
            await asyncio.sleep(1.2)
            async with connected(urls.owner_dsn) as db:
                settled = await _snapshot_all(db, specs)
            for spec in specs:
                assert settled[spec.name] == recovered[spec.name], (
                    f"{spec.name}: changed without a resume request after the database stop"
                )

            final = await _exercise_after_recovery(client, urls, specs, reason="DATABASE_LOST")
        _assert_final_snapshots(final, specs, reason="DATABASE_LOST")
        return PostgresCrashReport(
            ports=ports,
            elapsed=time.monotonic() - started,
            blocked_commands=len(blocked),
            readiness_503=unavailable.status_code,
            live_status=live.status_code,
            pg_stop_output=stop_output,
        )
    finally:
        if lock_conn is not None:
            with contextlib.suppress(Exception):
                await lock_conn.close()
        if pg_stopped or not _postgres_accepts(topology.port):
            await _ensure_postgres_running(
                topology, tmp_path / "postgres-finally.log", urls.maintenance_dsn
            )
        with contextlib.suppress(Exception):
            server.stop()


def test_postgres_immediate_stop_with_commands_in_flight_preserves_survivors(
    runner_controls_urls: DatabaseUrls,
    tmp_path: pathlib.Path,
) -> None:
    report = asyncio.run(_run_postgres_crash_scenario(runner_controls_urls, tmp_path))
    assert report.blocked_commands == 4
    assert report.readiness_503 == 503
    assert report.live_status == 200
    assert report.pg_stop_output
    assert report.elapsed > 0
    _assert_no_uvicorn_leftovers(report.ports)


# --------------------------------------------------------------------------------------
# Takeover at the event-row budget: RESOURCE_LIMIT instead of a normal restart pause
# --------------------------------------------------------------------------------------


@dataclasses.dataclass
class EventBudgetReport:
    ports: list[int]
    elapsed: float
    first_limit: int
    second_limit: int
    first_slot: int
    second_slot: int


def _limit_specs() -> list[SessionSpec]:
    return [
        SessionSpec("limit_after", "healthy", 12_601, "SYN-LIMIT-AFTER", KILL_SPEED),
        SessionSpec("paused", "actual_stall", 12_602, "SYN-LIMIT-PAUSED", KILL_SPEED),
        SessionSpec("cancelled", "actual_stall", 12_603, "SYN-LIMIT-CANCELLED", KILL_SPEED),
    ]


def _limit_survivor_snapshots(snapshots: dict[str, dict[str, Any]], *, label: str) -> None:
    for name in SURVIVOR_NAMES:
        _assert_event_log(snapshots[name], name=name)
        _assert_admin(snapshots[name], AFTER_TAKEOVER_ADMIN[name], name=f"{label}/{name}")
    _assert_operator_paused(snapshots["paused"], name=f"{label}/paused")
    _assert_cancelled(snapshots["cancelled"], name=f"{label}/cancelled")


def _assert_resource_limit_takeover(
    before: dict[str, Any],
    after: dict[str, Any],
    *,
    name: str,
    event_limit: int,
    expected_sim: int,
    normal_events: int,
) -> None:
    """Takeover used the reserved row: FINISHED, RESOURCE_LIMIT, no tick, no finish."""

    runner = _runner(after)
    events = _events(after)
    before_runner = _runner(before)
    assert int(before_runner["last_event_id"]) == event_limit - normal_events, (
        name,
        before_runner,
        event_limit,
    )
    assert runner["runner_state"] == "FINISHED", (name, runner)
    assert runner["stop_reason"] == "RESOURCE_LIMIT", (name, runner)
    assert runner["pause_reason"] is None, (name, runner)
    assert runner["finished_at"] is not None, (name, runner)
    assert int(runner["sim_ms"]) == expected_sim, (name, runner)
    assert int(runner["last_event_id"]) == event_limit == len(events), (
        name,
        runner,
        event_limit,
        len(events),
    )
    limit_event = events[-1]
    assert limit_event["event_type"] == "RESOURCE_LIMIT", (name, limit_event)
    assert int(limit_event["event_id"]) == event_limit, (name, limit_event)
    assert int(limit_event["sim_ms"]) == expected_sim, (name, limit_event)
    assert (limit_event["visibility"], int(limit_event["schema_version"])) == (
        "ADMIN",
        1,
    ), (name, limit_event)
    assert limit_event["payload"] == {
        "resource": "event_rows",
        "limit": event_limit,
        "observed_outcome": "UNCONFIRMED",
    }, (name, limit_event)
    assert "SESSION_FINISHED" not in [event["event_type"] for event in events], name
    if normal_events == 2:
        # The RESTART_PAUSED event filled row N-1 and RESOURCE_LIMIT the reserved row N.
        assert [event["event_type"] for event in events[-2:]] == [
            "RESTART_PAUSED",
            "RESOURCE_LIMIT",
        ], (name, events[-2:])
        _assert_pause_event(
            events[-2], name=name, reason="BACKEND_RESTART", expected_sim=expected_sim
        )
        admin = _assert_admin(
            after,
            ["SESSION_CREATED", "SESSION_STARTED", "RESTART_PAUSED", "RESOURCE_LIMIT"],
            name=name,
        )
    else:
        # Only the reserved row was left: the normal pause event was not written.
        assert events[-1]["event_type"] == "RESOURCE_LIMIT", (name, events[-1])
        assert "RESTART_PAUSED" not in [event["event_type"] for event in events], name
        admin = _assert_admin(
            after,
            ["SESSION_CREATED", "SESSION_STARTED", "RESOURCE_LIMIT"],
            name=name,
        )
    assert admin[-1]["event_id"] == limit_event["event_id"]
    _assert_event_log(after, name=name)

    # The takeover wrote the reserved event and the runner row only: no telemetry,
    # finding, transition, checkpoint, truth or vehicle row moved and no tick ran.
    assert _checkpoint(after) == _checkpoint(before), (name, "checkpoint changed")
    assert int(_checkpoint(after)["last_event_id"]) == int(before_runner["last_event_id"]), (
        name,
        _checkpoint(after),
        before_runner,
    )
    assert events[:-normal_events] == _events(before), (
        name,
        "the events before the limit takeover were not preserved exactly",
    )
    for table in ("telemetry", "findings", "transitions", "truth", "session", "config"):
        assert after["rows"][table] == before["rows"][table], (name, table, "changed")
    assert after["vehicle"] == before["vehicle"], (name, "vehicle changed")
    assert _summary(before)["observed_outcome"] == "PENDING", (name, _summary(before))
    summary = _summary(after)
    assert summary["observed_outcome"] == "UNCONFIRMED", (name, summary)
    assert summary["duplicate_count"] == _summary(before)["duplicate_count"], (name, summary)
    assert summary["late_count"] == _summary(before)["late_count"], (name, summary)
    assert _truth(after)["installed_version"] == STARTING_VERSION, (name, _truth(after))
    assert after["vehicle"]["last_confirmed_version"] == STARTING_VERSION, name


async def _run_event_budget_takeover_scenario(
    urls: DatabaseUrls, tmp_path: pathlib.Path
) -> EventBudgetReport:
    started = time.monotonic()
    servers: list[support.ApiServer] = []
    ports: list[int] = []
    launch_number = 0

    def launch(extra_env: dict[str, str] | None = None) -> support.ApiServer:
        nonlocal launch_number
        launch_number += 1
        server = support.start_api_server(
            urls,
            tmp_path / f"limit-server-{launch_number:02d}.log",
            timeout=60.0,
            extra_env=extra_env,
        )
        servers.append(server)
        ports.append(server.port)
        return server

    first = _limit_specs()
    by = {spec.name: spec for spec in first}
    server_a = launch()
    try:
        _create_sessions(server_a, first)
        async with httpx.AsyncClient(base_url=server_a.api_url, timeout=30.0) as client:
            await _start_sessions(client, first)
            async with connected(urls.owner_dsn) as db:
                await _wait_for_progress(db, first, LIMIT_PROGRESS_MS)
                await _pause_session(client, by["paused"])
                await _cancel_session(client, by["cancelled"])
                stable_before = {
                    name: await _session_snapshot(db, by[name]) for name in SURVIVOR_NAMES
                }
                _assert_operator_paused(stable_before["paused"], name="paused")
                _assert_cancelled(stable_before["cancelled"], name="cancelled")
                rows = await _runner_rows(db, first)
                assert rows["limit_after"]["runner_state"] == "RUNNING", rows["limit_after"]
                epoch_before = await _ownership_epoch(db)

        _kill9(server_a)
        async with connected(urls.owner_dsn) as db:
            killed = await _snapshot_all(db, first)
            killed_rows = await _runner_rows(db, first)
        assert killed["paused"] == stable_before["paused"]
        assert killed["cancelled"] == stable_before["cancelled"]
        _limit_survivor_snapshots(killed, label="before the budget takeover")
        _assert_event_log(killed["limit_after"], name="limit_after", exact_checkpoint=True)
        _assert_admin(
            killed["limit_after"],
            ["SESSION_CREATED", "SESSION_STARTED"],
            name="killed/limit_after",
        )
        first_slot = int(killed_rows["limit_after"]["last_event_id"])
        first_sim = int(killed_rows["limit_after"]["sim_ms"])
        first_limit = first_slot + 2

        # Limit L+2: the RESTART_PAUSED event takes row N-1 and RESOURCE_LIMIT row N.
        server_b = launch(extra_env={"OTA_MAX_EVENT_ROWS": str(first_limit)})
        async with connected(urls.owner_dsn) as db:
            epoch_b = await _ownership_epoch(db)
            assert epoch_b == epoch_before + 1, (epoch_before, epoch_b)
            after_b = await _snapshot_all(db, first)
        _assert_resource_limit_takeover(
            killed["limit_after"],
            after_b["limit_after"],
            name="limit_after",
            event_limit=first_limit,
            expected_sim=first_sim,
            normal_events=2,
        )
        for name in SURVIVOR_NAMES:
            assert after_b[name] == killed[name], (name, "budget takeover changed a survivor")
        _limit_survivor_snapshots(after_b, label="after the budget takeover")
        _assert_paused_log(
            server_b.read_log(),
            {by["limit_after"].session_id: ("RESOURCE_LIMIT", first_sim)},
            label="finish-after takeover",
        )
        _assert_clean_runner_log(server_b.read_log(), label="finish-after takeover")

        # Every command on the RESOURCE_LIMIT-finished session is a 409 naming FINISHED
        # and no allowed command; the row stays exactly as the takeover left it.
        async with httpx.AsyncClient(base_url=server_b.api_url, timeout=30.0) as client:
            for action in ("start", "pause", "resume", "cancel"):
                _assert_conflict(
                    await client.post(
                        f"/sessions/{by['limit_after'].session_id}/{action}", timeout=30.0
                    ),
                    label=f"{action} a RESOURCE_LIMIT-finished session",
                    state="FINISHED",
                    allowed=[],
                )
            _assert_conflict(
                await client.patch(
                    f"/sessions/{by['limit_after'].session_id}/speed",
                    json={"speed": 60},
                    timeout=30.0,
                ),
                label="change speed of a RESOURCE_LIMIT-finished session",
                state="FINISHED",
                allowed=[],
            )
        async with connected(urls.owner_dsn) as db:
            assert await _session_snapshot(db, by["limit_after"]) == after_b["limit_after"]

        # A takeover without any RUNNING row (server B killed, server C starts with the
        # defaults) changes neither the finished nor the survivor rows.
        _kill9(server_b)
        server_c = launch()
        async with connected(urls.owner_dsn) as db:
            epoch_c = await _ownership_epoch(db)
            assert epoch_c == epoch_b + 1, (epoch_b, epoch_c)
            after_c = await _snapshot_all(db, first)
        for spec in first:
            assert after_c[spec.name] == after_b[spec.name], (
                f"{spec.name}: a takeover without RUNNING rows changed a session"
            )
        _assert_paused_log(server_c.read_log(), {}, label="takeover without running rows")
        _assert_clean_runner_log(server_c.read_log(), label="takeover without running rows")

        # A fresh session on the default limits reaches the kill with a running cursor;
        # limit N = L+1 means only the reserved row is left for its takeover.
        instead = SessionSpec("limit_instead", "healthy", 12_604, "SYN-LIMIT-INSTEAD", KILL_SPEED)
        _create_sessions(server_c, [instead])
        async with httpx.AsyncClient(base_url=server_c.api_url, timeout=30.0) as client:
            await _start_sessions(client, [instead])
            async with connected(urls.owner_dsn) as db:
                await _wait_for_progress(db, [instead], LIMIT_PROGRESS_MS)
        _kill9(server_c)
        async with connected(urls.owner_dsn) as db:
            killed2 = await _session_snapshot(db, instead)
            after_c_kill = await _snapshot_all(db, first)
            row2 = _runner(killed2)
            second_slot = int(row2["last_event_id"])
            second_sim = int(row2["sim_ms"])
        for spec in first:
            assert after_c_kill[spec.name] == after_b[spec.name], (
                f"{spec.name}: changed around the second kill"
            )
        _assert_event_log(killed2, name="limit_instead", exact_checkpoint=True)
        _assert_admin(
            killed2,
            ["SESSION_CREATED", "SESSION_STARTED"],
            name="killed/limit_instead",
        )
        second_limit = second_slot + 1

        # Limit L+1: only the reserved row is left, so takeover writes RESOURCE_LIMIT
        # without a RESTART_PAUSED event and still ends FINISHED with that reason.
        server_d = launch(extra_env={"OTA_MAX_EVENT_ROWS": str(second_limit)})
        async with connected(urls.owner_dsn) as db:
            epoch_d = await _ownership_epoch(db)
            assert epoch_d == epoch_c + 1, (epoch_c, epoch_d)
            after_d = await _snapshot_all(db, [*first, instead])
        _assert_resource_limit_takeover(
            killed2,
            after_d["limit_instead"],
            name="limit_instead",
            event_limit=second_limit,
            expected_sim=second_sim,
            normal_events=1,
        )
        for name in SURVIVOR_NAMES:
            assert after_d[name] == stable_before[name], (
                f"{name}: the small-budget takeover changed a survivor that survived every "
                "earlier takeover"
            )
        _limit_survivor_snapshots(after_d, label="after the finish-instead takeover")
        _assert_paused_log(
            server_d.read_log(),
            {instead.session_id: ("RESOURCE_LIMIT", second_sim)},
            label="finish-instead takeover",
        )
        _assert_clean_runner_log(server_d.read_log(), label="finish-instead takeover")

        async with httpx.AsyncClient(base_url=server_d.api_url, timeout=30.0) as client:
            for action in ("start", "pause", "resume", "cancel"):
                _assert_conflict(
                    await client.post(f"/sessions/{instead.session_id}/{action}", timeout=30.0),
                    label=f"{action} a finish-instead RESOURCE_LIMIT session",
                    state="FINISHED",
                    allowed=[],
                )
            _assert_conflict(
                await client.patch(
                    f"/sessions/{instead.session_id}/speed",
                    json={"speed": 60},
                    timeout=30.0,
                ),
                label="change speed of a finish-instead RESOURCE_LIMIT session",
                state="FINISHED",
                allowed=[],
            )
        async with connected(urls.owner_dsn) as db:
            assert await _session_snapshot(db, instead) == after_d["limit_instead"]

        return EventBudgetReport(
            ports=ports,
            elapsed=time.monotonic() - started,
            first_limit=first_limit,
            second_limit=second_limit,
            first_slot=first_slot,
            second_slot=second_slot,
        )
    finally:
        for server in servers:
            with contextlib.suppress(Exception):
                server.stop()


def test_takeover_at_event_row_limit_ends_running_sessions_with_resource_limit(
    runner_controls_urls: DatabaseUrls,
    tmp_path: pathlib.Path,
) -> None:
    report = asyncio.run(_run_event_budget_takeover_scenario(runner_controls_urls, tmp_path))
    assert report.first_limit == report.first_slot + 2
    assert report.second_limit == report.second_slot + 1
    assert report.elapsed > 0
    _assert_no_uvicorn_leftovers(report.ports)


# --------------------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def runner_controls_urls(db_urls: DatabaseUrls) -> Iterator[DatabaseUrls]:
    """A dedicated disposable database, so the shared session API server keeps its lock."""

    name = support.derived_database_name(db_urls, "runner_controls_recovery")
    urls = db_urls.with_database(name)
    support.drop_database(db_urls, name)
    support.bootstrap_session_database(urls)
    try:
        yield urls
    finally:
        support.drop_database(db_urls, name)


@pytest.fixture(autouse=True)
def _fresh_runner_controls_database(runner_controls_urls: DatabaseUrls) -> None:
    support.reset_database(runner_controls_urls)
