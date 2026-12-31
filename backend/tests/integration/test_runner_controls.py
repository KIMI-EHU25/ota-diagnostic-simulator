"""Runner controls: the state table, races, versions and the busy pool.

The 30 cells of the state table are exercised against the real
``RunnerSupervisor`` with a :class:`ManualClock`, so the runner cannot tick between
a command and its snapshot.  The HTTP error envelopes, ownership loss and the
damaged event log use a real ``uvicorn`` subprocess or the shared API server.
Every in-process test runs on a disposable database derived from the configured
one, because the shared API server owns the configured database's runner lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import gc
import json
import random
import socket
import socketserver
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

import asyncpg
import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from ota_sim import ENGINE_VERSION
from ota_sim.api import writes
from ota_sim.persistence.events import RestartReason
from ota_sim.persistence.pools import ApplicationPool, TechnicianPool
from ota_sim.runner.clock import ManualClock
from ota_sim.runner.config import OWNERSHIP_LOCK_KEY
from ota_sim.runner.limits import Limits
from ota_sim.runner.ownership import OwnershipLock, take_over
from ota_sim.runner.service import RunnerSupervisor
from ota_sim.runner.state import RunnerStatus
from ota_sim.runner.store import LimitExceeded, SessionConflict, SessionNotFound

from . import support
from .support import DatabaseUrls, assert_error, connected
from .test_runner_db import (
    _assert_contiguous_ids,
    all_session_rows,
    session_state,
)

pytestmark = pytest.mark.integration

STARTING_VERSION = "SYN-1.4.0"
TARGET_VERSION = "SYN-1.5.0"
SPEED = 120
TICK_INTERVAL = 1.0 / SPEED
EPS = 1e-5

STATES: tuple[str, ...] = (
    "CREATED",
    "RUNNING",
    "OPERATOR_PAUSED",
    "RESTART_PAUSED",
    "FINISHED",
    "CANCELLED",
)
COMMANDS: tuple[str, ...] = ("start", "pause", "resume", "cancel", "speed")

# The commands a 409 names as allowed, copied from the control state table (not imported).
ALLOWED: dict[str, tuple[str, ...]] = {
    "CREATED": ("start", "cancel", "speed"),
    "RUNNING": ("start", "pause", "resume", "cancel", "speed"),
    "OPERATOR_PAUSED": ("pause", "resume", "cancel", "speed"),
    "RESTART_PAUSED": ("pause", "resume", "cancel", "speed"),
    "FINISHED": (),
    "CANCELLED": ("cancel",),
}

CHANGE = "change"
NOOP = "noop"
CONFLICT = "conflict"


@dataclass(frozen=True)
class CellRule:
    """Expected result of one cell: what kind, what state and which lifecycle event."""

    kind: str
    next_state: str
    event: str | None = None


def _cell(state: str, command: str) -> CellRule:
    if command == "start":
        if state == "CREATED":
            return CellRule(CHANGE, "RUNNING", "SESSION_STARTED")
        if state == "RUNNING":
            return CellRule(NOOP, "RUNNING")
        return CellRule(CONFLICT, state)
    if command == "pause":
        if state == "RUNNING":
            return CellRule(CHANGE, "OPERATOR_PAUSED", "SESSION_PAUSED")
        if state in {"OPERATOR_PAUSED", "RESTART_PAUSED"}:
            return CellRule(NOOP, state)
        return CellRule(CONFLICT, state)
    if command == "resume":
        if state in {"OPERATOR_PAUSED", "RESTART_PAUSED"}:
            return CellRule(CHANGE, "RUNNING", "SESSION_RESUMED")
        if state == "RUNNING":
            return CellRule(NOOP, "RUNNING")
        return CellRule(CONFLICT, state)
    if command == "cancel":
        if state == "CANCELLED":
            return CellRule(NOOP, "CANCELLED")
        if state == "FINISHED":
            return CellRule(CONFLICT, "FINISHED")
        return CellRule(CHANGE, "CANCELLED", "SESSION_CANCELLED")
    if command == "speed":
        if state in {"FINISHED", "CANCELLED"}:
            return CellRule(CONFLICT, state)
        return CellRule(CHANGE, state, "SPEED_CHANGED")
    raise AssertionError(f"unknown command {command!r}")


# Speed used by a cell created at ``speed``: an "other value" for the speed column,
# mixing numeric and "instant" on purpose.
INITIAL_SPEED: dict[str, int | str] = {
    "CREATED": SPEED,
    "RUNNING": SPEED,
    "OPERATOR_PAUSED": SPEED,
    "RESTART_PAUSED": SPEED,
    "FINISHED": "instant",
    "CANCELLED": SPEED,
}
OTHER_SPEED: dict[str, int | str] = {
    "CREATED": 30,
    "RUNNING": 30,
    "OPERATOR_PAUSED": "instant",
    "RESTART_PAUSED": 60,
    "FINISHED": 30,
    "CANCELLED": 30,
}

LIFECYCLE_EVENTS = frozenset(
    {
        "SESSION_CREATED",
        "SESSION_STARTED",
        "SESSION_PAUSED",
        "SESSION_RESUMED",
        "SESSION_CANCELLED",
        "SESSION_FINISHED",
        "SPEED_CHANGED",
        "RESTART_PAUSED",
        "RESOURCE_LIMIT",
        "OWNER_CHANGED",
    }
)
TERMINAL_EVENTS = frozenset({"SESSION_FINISHED", "SESSION_CANCELLED", "RESOURCE_LIMIT"})

# Runtime is bounded: the races create 200 sessions each and one busy-pool test
# holds several sessions at once.
MATRIX_LIMITS = Limits(max_sessions=500, max_live_sessions=20)
RACE_LIMITS = Limits(max_sessions=2000, max_live_sessions=50)

# Short but complete healthy scenarios.  Both keep every OTA stage at its one
# second minimum; only the download size (and so the download stage) differs.
SHORT_CONFIGS: dict[int, dict[str, Any]] = {
    9000: {
        "idle_ms": 1000,
        "update_available_ms": 1000,
        "precheck_ms": 1000,
        "connecting_ms": 1000,
        "verification_ms": 1000,
        "ready_hold_ms": 1000,
        "installation_ms": 1000,
        "post_install_check_ms": 1000,
        "package_size_bytes": 1_250_000,
        "bandwidth_mbps": 10,
    },
    16000: {
        "idle_ms": 1000,
        "update_available_ms": 1000,
        "precheck_ms": 1000,
        "connecting_ms": 1000,
        "verification_ms": 1000,
        "ready_hold_ms": 1000,
        "installation_ms": 1000,
        "post_install_check_ms": 1000,
        "package_size_bytes": 10_000_000,
        "bandwidth_mbps": 10,
    },
}


# --------------------------------------------------------------------------------------
# Disposable database and generic wait helpers
# --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def control_urls(db_urls: DatabaseUrls, database_ready: DatabaseUrls) -> Iterator[DatabaseUrls]:
    """A database of its own, so no other module's API server can own these sessions."""

    database = support.derived_database_name(db_urls, "runner_controls")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        support.bootstrap_session_database(urls)
        yield urls
    finally:
        support.drop_database(db_urls, database)


@pytest.fixture(autouse=True)
def control_database(control_urls: DatabaseUrls) -> Iterator[DatabaseUrls]:
    support.reset_database(control_urls)
    yield control_urls


async def _wait_until(predicate: Callable[[], Any], *, timeout: float = 10.0, what: str) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        await asyncio.sleep(0.001)


async def _wait_until_async(
    predicate: Callable[[], Any], *, timeout: float = 10.0, what: str
) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        value = await predicate()
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        await asyncio.sleep(0.002)


def _pools(urls: DatabaseUrls) -> tuple[ApplicationPool, TechnicianPool]:
    return (
        ApplicationPool(urls.app.render_as_string(hide_password=False)),
        TechnicianPool(urls.technician.render_as_string(hide_password=False)),
    )


async def _ready(supervisor: RunnerSupervisor) -> None:
    await _wait_until(lambda: supervisor.ready, timeout=20.0, what="supervisor ready")


async def _scenario_id(owner: asyncpg.Connection, slug: str = "healthy") -> UUID:
    value = await owner.fetchval("SELECT id FROM private.scenario_presets WHERE slug = $1", slug)
    assert value is not None, f"seeded scenario {slug!r} is missing"
    return UUID(str(value))


async def _new_session(
    pool: ApplicationPool,
    scenario_id: UUID,
    code: str,
    *,
    speed: int | str,
    limits: Limits | None = None,
    vehicle_id: UUID | None = None,
) -> UUID:
    if vehicle_id is None:
        vehicle_id = await writes.create_vehicle(
            pool,
            synthetic_code=code,
            profile="synthetic-sedan-lr-v1",
            last_confirmed_version=STARTING_VERSION,
        )
    return await writes.create_session(
        pool,
        vehicle_id=vehicle_id,
        scenario_id=scenario_id,
        target_version=TARGET_VERSION,
        seed=42,
        speed=speed,
        limits=limits,
    )


async def _precreate_vehicles(pool: ApplicationPool, codes: Sequence[str]) -> dict[str, UUID]:
    """Insert the 200 race-only vehicles in one transaction (fixture rows only)."""

    vehicle_ids = {code: uuid.uuid4() for code in codes}
    async with pool.begin() as connection:
        await connection.execute(
            text(
                "INSERT INTO observed.vehicles "
                "(id, synthetic_code, profile, last_confirmed_version) "
                "VALUES (:id, :code, :profile, :version)"
            ),
            [
                {
                    "id": vehicle_ids[code],
                    "code": code,
                    "profile": "synthetic-sedan-lr-v1",
                    "version": STARTING_VERSION,
                }
                for code in codes
            ],
        )
    return vehicle_ids


async def _shorten_config(owner: asyncpg.Connection, session_id: UUID, ticks: int) -> None:
    await owner.execute(
        "UPDATE private.simulation_configs SET config = config || $2::jsonb WHERE session_id = $1",
        session_id,
        json.dumps(SHORT_CONFIGS[ticks]),
    )


def _json_speed(text_speed: str) -> int | str:
    return "instant" if text_speed == "instant" else int(text_speed)


async def _runner_row(owner: asyncpg.Connection, session_id: UUID) -> dict[str, Any]:
    row = await owner.fetchrow(
        "SELECT runner_state, sim_ms, speed, owner_epoch, last_event_id, pause_reason, "
        "stop_reason, started_at, finished_at FROM runner.runner_states WHERE session_id = $1",
        session_id,
    )
    assert row is not None, f"runner state for {session_id} is missing"
    return dict(row)


async def _full_state(owner: asyncpg.Connection, session_id: UUID) -> dict[str, Any]:
    """Every row of the session plus the vehicle's shown version, exactly as stored."""

    rows = await all_session_rows(owner, session_id)
    vehicle = await owner.fetchrow(
        "SELECT v.synthetic_code, v.last_confirmed_version FROM observed.vehicles AS v "
        "JOIN runner.update_sessions AS s ON s.vehicle_id = v.id WHERE s.id = $1",
        session_id,
    )
    assert vehicle is not None
    rows["vehicle"] = [dict(vehicle)]
    return rows


def _session_task_names() -> set[str]:
    names: set[str] = set()
    for task in asyncio.all_tasks():
        name = task.get_name()
        if name.startswith("runner-session-") and not task.done():
            names.add(name.removeprefix("runner-session-"))
    return names


async def _assert_tasks(
    supervisor: RunnerSupervisor, expected_running: set[UUID], what: str = "tasks"
) -> None:
    """No task missing and no extra task: the dict and the live tasks agree."""

    expected_names = {str(session_id) for session_id in expected_running}
    deadline = time.monotonic() + 5.0
    last = ""
    while True:
        names = _session_task_names()
        tracked = {str(session_id) for session_id in supervisor._tasks}
        last = f"live={sorted(names)} tracked={sorted(tracked)} expected={sorted(expected_names)}"
        if names == expected_names and tracked == expected_names:
            return
        if time.monotonic() > deadline:
            raise AssertionError(f"{what}: task set mismatch ({last})")
        await asyncio.sleep(0.002)


# --------------------------------------------------------------------------------------
# The 30 cells of the control state table
# --------------------------------------------------------------------------------------


async def _build_state_matrix(
    app_pool: ApplicationPool,
    tech_pool: TechnicianPool,
    owner: asyncpg.Connection,
    scenario_id: UUID,
    clock: ManualClock,
    limits: Limits,
) -> tuple[RunnerSupervisor, dict[tuple[str, str], UUID]]:
    """Create one fresh session per (state, command) cell and return the owning supervisor.

    The RESTART_PAUSED rows come from a real takeover: a first owner starts them and is
    stopped, the second owner takes over and pauses them.  FINISHED rows come from a
    real short run to natural COMPLETED, so no task is left behind for a terminal row.
    """

    cells: dict[tuple[str, str], UUID] = {}
    supervisor = RunnerSupervisor(app_pool, tech_pool, limits=limits, clock=clock)
    await supervisor.start()
    await _ready(supervisor)

    # RESTART_PAUSED: RUNNING -> stop the owner -> next owner's takeover pauses them.
    restart_ids: list[UUID] = []
    for index, command in enumerate(COMMANDS):
        session_id = await _new_session(
            app_pool,
            scenario_id,
            f"SYN-STATE-R{index}",
            speed=INITIAL_SPEED["RESTART_PAUSED"],
            limits=limits,
        )
        cells[("RESTART_PAUSED", command)] = session_id
        await supervisor.start_session(session_id)
        restart_ids.append(session_id)
    await _wait_until(
        lambda: clock.pending_sleeps == len(restart_ids), what="restart candidates sleeping"
    )
    for _ in range(3):
        clock.advance(TICK_INTERVAL + EPS)
        await _wait_until(
            lambda: clock.pending_sleeps == len(restart_ids), what="restart candidates ticked"
        )
    await supervisor.stop()
    await _wait_until(lambda: clock.pending_sleeps == 0, what="first owner tasks gone")
    supervisor = RunnerSupervisor(app_pool, tech_pool, limits=limits, clock=clock)
    await supervisor.start()
    await _ready(supervisor)
    for session_id in restart_ids:
        row = await _runner_row(owner, session_id)
        assert row["runner_state"] == "RESTART_PAUSED", row
        assert row["pause_reason"] == "BACKEND_RESTART", row
        assert row["sim_ms"] == 3000, row

    # FINISHED: natural COMPLETED runs of a nine-tick scenario at instant speed.
    finished_ids: list[UUID] = []
    for index, command in enumerate(COMMANDS):
        session_id = await _new_session(
            app_pool,
            scenario_id,
            f"SYN-STATE-F{index}",
            speed=INITIAL_SPEED["FINISHED"],
            limits=limits,
        )
        cells[("FINISHED", command)] = session_id
        await _shorten_config(owner, session_id, 9000)
        await supervisor.start_session(session_id)
        finished_ids.append(session_id)
    await _wait_until_async(
        lambda: _all_in_state(owner, finished_ids, "FINISHED"),
        timeout=30.0,
        what="five short runs to finish naturally",
    )
    await _assert_tasks(supervisor, set(), what="after natural finishes")

    # RUNNING: start and tick twice so every cell works at a non-zero sim_ms.
    running_ids: list[UUID] = []
    for index, command in enumerate(COMMANDS):
        session_id = await _new_session(
            app_pool,
            scenario_id,
            f"SYN-STATE-N{index}",
            speed=INITIAL_SPEED["RUNNING"],
            limits=limits,
        )
        cells[("RUNNING", command)] = session_id
        await supervisor.start_session(session_id)
        running_ids.append(session_id)
    await _wait_until(
        lambda: clock.pending_sleeps == len(running_ids), what="running cells sleeping"
    )
    for _ in range(2):
        clock.advance(TICK_INTERVAL + EPS)
        await _wait_until(
            lambda: clock.pending_sleeps == len(running_ids), what="running cells ticked"
        )

    # OPERATOR_PAUSED: start, tick once, then pause through the real command.
    paused_ids: list[UUID] = []
    for index, command in enumerate(COMMANDS):
        session_id = await _new_session(
            app_pool,
            scenario_id,
            f"SYN-STATE-P{index}",
            speed=INITIAL_SPEED["OPERATOR_PAUSED"],
            limits=limits,
        )
        cells[("OPERATOR_PAUSED", command)] = session_id
        await supervisor.start_session(session_id)
        paused_ids.append(session_id)
    await _wait_until(
        lambda: clock.pending_sleeps == len(running_ids) + len(paused_ids),
        what="pause candidates sleeping",
    )
    clock.advance(TICK_INTERVAL + EPS)
    await _wait_until(
        lambda: clock.pending_sleeps == len(running_ids) + len(paused_ids),
        what="pause candidates ticked",
    )
    for session_id in paused_ids:
        await supervisor.pause_session(session_id)
    await _wait_until(
        lambda: clock.pending_sleeps == len(running_ids), what="paused cells' tasks gone"
    )

    # CANCELLED: cancel a CREATED row (its cancel cell is the CREATED one above).
    cancelled_ids: list[UUID] = []
    for index, command in enumerate(COMMANDS):
        session_id = await _new_session(
            app_pool,
            scenario_id,
            f"SYN-STATE-C{index}",
            speed=INITIAL_SPEED["CANCELLED"],
            limits=limits,
        )
        cells[("CANCELLED", command)] = session_id
        await supervisor.cancel_session(session_id)
        cancelled_ids.append(session_id)

    # CREATED: untouched rows.
    for index, command in enumerate(COMMANDS):
        session_id = await _new_session(
            app_pool,
            scenario_id,
            f"SYN-STATE-X{index}",
            speed=INITIAL_SPEED["CREATED"],
            limits=limits,
        )
        cells[("CREATED", command)] = session_id

    await _assert_tasks(supervisor, set(running_ids), what="after matrix setup")
    return supervisor, cells


async def _all_in_state(
    owner: asyncpg.Connection, session_ids: Sequence[UUID], wanted: str
) -> bool:
    rows = await owner.fetch(
        "SELECT runner_state FROM runner.runner_states WHERE session_id = ANY($1::uuid[])",
        list(session_ids),
    )
    states = [str(row["runner_state"]) for row in rows]
    return len(states) == len(session_ids) and all(state == wanted for state in states)


@dataclass(frozen=True)
class Outcome:
    kind: str
    state: str | None
    allowed: tuple[str, ...] | None = None


async def _invoke_command(
    supervisor: RunnerSupervisor,
    session_id: UUID,
    command: str,
    *,
    new_speed: int | str | None = None,
) -> Outcome:
    try:
        if command == "start":
            result = await supervisor.start_session(session_id)
            state = result.runner.state.value
        elif command == "pause":
            state = (await supervisor.pause_session(session_id)).state.value
        elif command == "resume":
            state = (await supervisor.resume_session(session_id)).state.value
        elif command == "cancel":
            state = (await supervisor.cancel_session(session_id)).state.value
        elif command == "speed":
            assert new_speed is not None
            state = (await supervisor.set_speed(session_id, new_speed)).state.value
        else:  # pragma: no cover - guarded by the parametrised table
            raise AssertionError(f"unknown command {command!r}")
    except SessionConflict as error:
        return Outcome(CONFLICT, str(error.state), tuple(error.allowed))
    return Outcome("ok", state)


def _changed_fields(before: dict[str, Any], after: dict[str, Any]) -> dict[str, tuple[Any, Any]]:
    return {key: (before[key], after[key]) for key in before if before[key] != after[key]}


async def _check_cell(
    supervisor: RunnerSupervisor,
    owner: asyncpg.Connection,
    session_id: UUID,
    state: str,
    command: str,
    before: dict[str, Any],
    *,
    epoch: int,
) -> str:
    """Apply one command and check status, rows, events and payloads; returns next state."""

    rule = _cell(state, command)
    target = OTHER_SPEED[state] if command == "speed" else None
    outcome = await _invoke_command(supervisor, session_id, command, new_speed=target)
    after = await _full_state(owner, session_id)
    where = f"{state} x {command}"

    before_events = before["events"]
    after_events = after["events"]
    assert after_events[: len(before_events)] == before_events, f"{where}: history was rewritten"
    delta = after_events[len(before_events) :]
    _assert_contiguous_ids([event["event_id"] for event in after_events], context=where)
    assert after["runner"][0]["runner_state"] == rule.next_state, (
        f"{where}: state is {after['runner'][0]['runner_state']}, expected {rule.next_state}"
    )
    assert after["runner"][0]["last_event_id"] == after_events[-1]["event_id"], (
        f"{where}: event cursor {after['runner'][0]['last_event_id']} != "
        f"{after_events[-1]['event_id']}"
    )

    if rule.kind == CONFLICT:
        assert outcome.kind == CONFLICT, f"{where}: expected a conflict, got {outcome}"
        assert outcome.state == state, f"{where}: conflict names {outcome.state}, not {state}"
        assert outcome.allowed == ALLOWED[state], (
            f"{where}: allowed commands {outcome.allowed} != {ALLOWED[state]}"
        )
        assert delta == [], f"{where}: a conflict wrote events {[e['event_type'] for e in delta]}"
        assert after == before, f"{where}: a conflict changed the session rows"
        return state

    assert outcome.kind == "ok", f"{where}: unexpected {outcome}"
    assert outcome.state == rule.next_state, (
        f"{where}: command reported {outcome.state}, expected {rule.next_state}"
    )

    if rule.kind == NOOP:
        assert delta == [], f"{where}: a no-op wrote events {[e['event_type'] for e in delta]}"
        assert after == before, f"{where}: a no-op changed the session rows"
        # A repeated no-op must also stay exactly identical.
        repeat = await _invoke_command(supervisor, session_id, command, new_speed=target)
        assert repeat == outcome, f"{where}: repeated no-op answered {repeat}, not {outcome}"
        assert await _full_state(owner, session_id) == before, (
            f"{where}: a repeated no-op changed the session rows"
        )
        return state

    # ---- a change: exactly one lifecycle event with the documented payload ----------
    lifecycle = [event for event in delta if event["event_type"] in LIFECYCLE_EVENTS]
    assert [event["event_type"] for event in lifecycle] == [rule.event], (
        f"{where}: lifecycle events {[item['event_type'] for item in lifecycle]} != [{rule.event}]"
    )
    event = lifecycle[0]
    assert event["event_type"] == rule.event
    assert event["visibility"] == "ADMIN", f"{where}: {event['visibility']}"
    expected_version = 2 if command in {"start", "resume"} else 1
    assert event["schema_version"] == expected_version, (
        f"{where}: schema version {event['schema_version']}"
    )
    assert event["recorded_at"], f"{where}: event has no recorded_at"
    before_row = before["runner"][0]
    after_row = after["runner"][0]
    initial_speed = _json_speed(before_row["speed"])

    if command == "start":
        assert delta[0] is event, f"{where}: the start event is not the first new event"
        assert event["payload"] == {
            "speed": initial_speed,
            "engine_version": ENGINE_VERSION,
        }, f"{where}: {event['payload']}"
        assert event["sim_ms"] == 0, f"{where}: start sim_ms is {event['sim_ms']}"
        assert len(after["checkpoint"]) == 1 and len(before["checkpoint"]) == 0, (
            f"{where}: start did not create exactly one checkpoint"
        )
        assert len(after["telemetry"]) == len(before["telemetry"]) + 1, (
            f"{where}: start did not write exactly one t=0 telemetry sample"
        )
        for table in (
            "findings",
            "transitions",
            "summary",
            "truth",
            "config",
            "session",
            "vehicle",
        ):
            assert after[table] == before[table], f"{where}: start changed {table}"
        assert after_row["runner_state"] == "RUNNING"
        assert after_row["owner_epoch"] == epoch, f"{where}: owner epoch {after_row['owner_epoch']}"
        assert after_row["sim_ms"] == 0
        assert after_row["pause_reason"] is None
        assert after_row["stop_reason"] is None
        assert after_row["started_at"] is not None and after_row["finished_at"] is None
        assert after_row["speed"] == before_row["speed"]
        assert after_row["last_event_id"] == before_row["last_event_id"] + len(delta)
    else:
        assert len(delta) == 1, (
            f"{where}: expected exactly one event for the change, got "
            f"{[e['event_type'] for e in delta]}"
        )
        assert event["sim_ms"] == before_row["sim_ms"], (
            f"{where}: command event sim_ms {event['sim_ms']} moved the clock"
        )
        if command == "speed":
            assert event["payload"] == {
                "old_speed": initial_speed,
                "new_speed": target,
            }, f"{where}: {event['payload']}"
        elif command == "pause":
            assert event["payload"] == {"reason": "OPERATOR"}, f"{where}: {event['payload']}"
        elif command == "resume":
            assert event["payload"] == {
                "speed": initial_speed,
                "engine_version": ENGINE_VERSION,
            }, f"{where}: {event['payload']}"
        elif command == "cancel":
            assert event["payload"] == {}, f"{where}: {event['payload']}"

        # Pause, resume, cancel and speed may not touch simulation data or the vehicle.
        for table in (
            "checkpoint",
            "telemetry",
            "findings",
            "transitions",
            "summary",
            "truth",
            "config",
            "session",
            "vehicle",
        ):
            assert after[table] == before[table], f"{where}: {command} changed {table}"
        diff = _changed_fields(before_row, after_row)

        if command == "pause":
            assert set(diff) == {
                "runner_state",
                "pause_reason",
                "last_event_id",
                "last_public_id",
            }, (where, diff)
            assert after_row["runner_state"] == "OPERATOR_PAUSED"
            assert after_row["pause_reason"] == "OPERATOR"
            assert after_row["last_event_id"] == before_row["last_event_id"] + 1
        elif command == "resume":
            assert set(diff) == {
                "runner_state",
                "pause_reason",
                "last_event_id",
                "last_public_id",
            }, (where, diff)
            assert after_row["runner_state"] == "RUNNING"
            assert after_row["pause_reason"] is None
            assert after_row["owner_epoch"] == epoch
            assert after_row["last_event_id"] == before_row["last_event_id"] + 1
        elif command == "cancel":
            assert set(diff) <= {
                "runner_state",
                "pause_reason",
                "stop_reason",
                "finished_at",
                "last_event_id",
                "last_public_id",
            }, (where, diff)
            assert after_row["runner_state"] == "CANCELLED"
            assert after_row["stop_reason"] == "CANCELLED"
            assert after_row["pause_reason"] is None
            assert after_row["finished_at"] is not None
            assert after_row["last_event_id"] == before_row["last_event_id"] + 1
            assert after_row["sim_ms"] == before_row["sim_ms"]
            assert after_row["speed"] == before_row["speed"]
            assert after_row["started_at"] == before_row["started_at"]
        elif command == "speed":
            assert set(diff) == {"speed", "last_event_id", "last_public_id"}, (where, diff)
            assert _json_speed(after_row["speed"]) == target
            assert after_row["last_event_id"] == before_row["last_event_id"] + 1

    # Every changed command must be a no-op when repeated (start -> RUNNING start,
    # pause -> paused pause, resume -> RUNNING resume, cancel -> CANCELLED cancel,
    # speed -> same speed again).
    repeat = await _invoke_command(supervisor, session_id, command, new_speed=target)
    assert repeat.kind == "ok" and repeat.state == rule.next_state, (
        f"{where}: repeated {command} answered {repeat}, expected a {rule.next_state} no-op"
    )
    assert await _full_state(owner, session_id) == after, (
        f"{where}: a repeated {command} changed the session rows"
    )
    return rule.next_state


def test_state_table_every_cell_status_rows_events_and_tasks(
    control_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        app_pool, tech_pool = _pools(control_urls)
        clock = ManualClock()
        supervisor: RunnerSupervisor | None = None
        try:
            async with connected(control_urls.admin_dsn) as owner:
                scenario_id = await _scenario_id(owner)
                supervisor, cells = await _build_state_matrix(
                    app_pool, tech_pool, owner, scenario_id, clock, MATRIX_LIMITS
                )
                epoch = supervisor.epoch
                before = {
                    session_id: await _full_state(owner, session_id)
                    for session_id in cells.values()
                }
                expected_running = {
                    session_id for (state, _), session_id in cells.items() if state == "RUNNING"
                }
                await _assert_tasks(supervisor, expected_running, what="before any cell")

                for state in STATES:
                    for command in COMMANDS:
                        session_id = cells[(state, command)]
                        rule = _cell(state, command)
                        next_state = await _check_cell(
                            supervisor,
                            owner,
                            session_id,
                            state,
                            command,
                            before[session_id],
                            epoch=epoch,
                        )
                        assert next_state == rule.next_state
                        if next_state == "RUNNING":
                            expected_running.add(session_id)
                        else:
                            expected_running.discard(session_id)
                        await _assert_tasks(
                            supervisor, expected_running, what=f"after {state} x {command}"
                        )

                # The 30 cells ended in the table's final states; cancel everything
                # still RUNNING so no task survives the table.
                for session_id in list(expected_running):
                    await supervisor.cancel_session(session_id)
                expected_running.clear()
                await _assert_tasks(supervisor, set(), what="after cleaning the table")
                assert supervisor._tasks == {}
        finally:
            if supervisor is not None:
                await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())


# --------------------------------------------------------------------------------------
# HTTP error envelopes on the shared API server: 409 details and 422 for bad speeds
# --------------------------------------------------------------------------------------

SIMULATION_WORDS = (
    "scenario",
    "seed",
    "telemetry",
    "stage",
    "transition",
    "finding",
    "installed",
    "SYN-1.4.0",
    "SYN-1.5.0",
    "DOWNLOADING",
    "VERIFYING",
    "COMPLETED",
)

# 409 cases of the control state table other than RUNNING (which accepts all five commands).  The
# terminal rows also refuse the speed that is already stored.
API_CONFLICTS: dict[str, list[tuple[str, int | str | None]]] = {
    "CREATED": [("pause", None), ("resume", None)],
    "OPERATOR_PAUSED": [("start", None)],
    "RESTART_PAUSED": [("start", None)],
    "FINISHED": [
        ("start", None),
        ("pause", None),
        ("resume", None),
        ("cancel", None),
        ("speed", 1),
        ("speed", 30),
    ],
    "CANCELLED": [
        ("start", None),
        ("pause", None),
        ("resume", None),
        ("speed", 1),
        ("speed", 30),
    ],
}
INVALID_SPEEDS: tuple[object, ...] = (7, "fast", True, 0, 2.5)


def _run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


def _sql(urls: DatabaseUrls, statement: str, *args: object) -> None:
    async def run() -> None:
        async with connected(urls.owner_dsn) as connection:
            await connection.execute(statement, *args)

    _run(run())


def _stored_state(urls: DatabaseUrls, session_id: str | UUID) -> dict[str, Any]:
    async def run() -> dict[str, Any]:
        async with connected(urls.owner_dsn) as connection:
            return await _full_state(connection, UUID(str(session_id)))

    return _run(run())


def _ownership_epoch(urls: DatabaseUrls) -> int:
    async def run() -> int:
        async with connected(urls.owner_dsn) as connection:
            return int(await connection.fetchval("SELECT epoch FROM runner.runner_ownership"))

    return _run(run())


def _api_create_session(client: httpx.Client, *, speed: int | str = 1) -> dict[str, Any]:
    vehicle = support.create_vehicle(client)
    scenario = support.scenario_id_by_slug(client, "healthy")
    return support.create_session(client, vehicle["id"], scenario, speed=speed)


def _control_request(
    client: httpx.Client,
    session_id: str,
    command: str,
    *,
    speed: int | str | None = None,
) -> httpx.Response:
    if command == "speed":
        return client.patch(f"/sessions/{session_id}/speed", json={"speed": speed})
    return client.post(f"/sessions/{session_id}/{command}")


def _wait_for_api_state(
    client: httpx.Client, session_id: str, wanted: str, *, timeout: float = 20.0
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        response = client.get(f"/sessions/{session_id}")
        assert response.status_code == 200, response.text[:300]
        last = response.json()
        if last["runner_state"] == wanted:
            return last
        time.sleep(0.03)
    raise AssertionError(f"session {session_id} did not reach {wanted}: {last}")


def _api_start_running(client: httpx.Client, *, speed: int | str = 1) -> str:
    session = _api_create_session(client, speed=speed)
    response = client.post(f"/sessions/{session['id']}/start")
    assert response.status_code == 200, response.text[:500]
    _wait_for_api_state(client, session["id"], "RUNNING")
    return str(session["id"])


def _api_state_sessions(client: httpx.Client, urls: DatabaseUrls) -> dict[str, str]:
    """One fresh session in each of the six runner states, via the real API."""

    states: dict[str, str] = {}
    states["CREATED"] = str(_api_create_session(client)["id"])
    states["RUNNING"] = _api_start_running(client)

    paused = _api_create_session(client)
    started = client.post(f"/sessions/{paused['id']}/start")
    assert started.status_code == 200, started.text[:500]
    _wait_for_api_state(client, paused["id"], "RUNNING")
    stopped = client.post(f"/sessions/{paused['id']}/pause")
    assert stopped.status_code == 200, stopped.text[:500]
    _wait_for_api_state(client, paused["id"], "OPERATOR_PAUSED")
    states["OPERATOR_PAUSED"] = str(paused["id"])

    restart = _api_create_session(client)
    started = client.post(f"/sessions/{restart['id']}/start")
    assert started.status_code == 200, started.text[:500]
    _wait_for_api_state(client, restart["id"], "RUNNING")
    stopped = client.post(f"/sessions/{restart['id']}/pause")
    assert stopped.status_code == 200, stopped.text[:500]
    _wait_for_api_state(client, restart["id"], "OPERATOR_PAUSED")
    _sql(
        urls,
        "UPDATE runner.runner_states SET runner_state = 'RESTART_PAUSED', "
        "pause_reason = 'TEST_RESTART' WHERE session_id = $1",
        UUID(restart["id"]),
    )
    _wait_for_api_state(client, restart["id"], "RESTART_PAUSED")
    states["RESTART_PAUSED"] = str(restart["id"])

    finished = _api_create_session(client)
    started = client.post(f"/sessions/{finished['id']}/start")
    assert started.status_code == 200, started.text[:500]
    _wait_for_api_state(client, finished["id"], "RUNNING")
    _sql(
        urls,
        "UPDATE runner.runner_states SET runner_state = 'FINISHED', "
        "stop_reason = 'TEST_FINISHED', finished_at = now(), pause_reason = NULL "
        "WHERE session_id = $1",
        UUID(finished["id"]),
    )
    _wait_for_api_state(client, finished["id"], "FINISHED")
    states["FINISHED"] = str(finished["id"])

    cancelled = _api_create_session(client)
    response = client.post(f"/sessions/{cancelled['id']}/cancel")
    assert response.status_code == 200, response.text[:500]
    _wait_for_api_state(client, cancelled["id"], "CANCELLED")
    states["CANCELLED"] = str(cancelled["id"])
    return states


def test_api_conflict_envelopes_name_state_and_allowed_commands_only(
    api_client: httpx.Client, db_urls: DatabaseUrls
) -> None:
    states = _api_state_sessions(api_client, db_urls)
    for state, cases in API_CONFLICTS.items():
        session_id = states[state]
        before = _stored_state(db_urls, session_id)
        for command, speed in cases:
            response = _control_request(api_client, session_id, command, speed=speed)
            body = assert_error(response, 409, "CONFLICT", forbidden=SIMULATION_WORDS)
            allowed = list(ALLOWED[state])
            assert body["details"] == {
                "state": state,
                "allowed": allowed,
                "allowed_commands": allowed,
            }, (state, command, body["details"])
            if allowed:
                expected_message = (
                    f"The session is {state}. Allowed commands: {', '.join(allowed)}."
                )
            else:
                expected_message = f"The session is {state}. No commands are allowed."
            assert body["message"] == expected_message, (state, command, body["message"])
            assert _stored_state(db_urls, session_id) == before, (
                f"409 for {state} x {command} changed the session rows"
            )


def test_api_rejects_unsupported_speed_in_every_state_including_terminal(
    api_client: httpx.Client, db_urls: DatabaseUrls
) -> None:
    states = _api_state_sessions(api_client, db_urls)
    for state, session_id in states.items():
        if state == "RUNNING":
            before_row = _run(_runner_row_for(db_urls, UUID(session_id)))
            before_speed_changes = _count_events(db_urls, UUID(session_id), "SPEED_CHANGED")
        else:
            before = _stored_state(db_urls, session_id)
        for invalid in INVALID_SPEEDS:
            response = api_client.patch(f"/sessions/{session_id}/speed", json={"speed": invalid})
            body = assert_error(response, 422, "VALIDATION_ERROR", forbidden=SIMULATION_WORDS)
            assert body["details"] is not None  # the envelope always carries details
        if state == "RUNNING":
            after_row = _run(_runner_row_for(db_urls, UUID(session_id)))
            assert after_row["speed"] == before_row["speed"], (
                "an invalid speed changed the stored speed of a RUNNING session"
            )
            assert after_row["runner_state"] == "RUNNING"
            assert (
                _count_events(db_urls, UUID(session_id), "SPEED_CHANGED") == before_speed_changes
            ), "an invalid speed wrote SPEED_CHANGED"
        else:
            assert _stored_state(db_urls, session_id) == before, (
                f"an invalid speed changed the rows of a {state} session"
            )


async def _runner_row_for(urls: DatabaseUrls, session_id: UUID) -> dict[str, Any]:
    async with connected(urls.owner_dsn) as connection:
        return await _runner_row(connection, session_id)


def _count_events(urls: DatabaseUrls, session_id: UUID, event_type: str) -> int:
    async def run() -> int:
        async with connected(urls.owner_dsn) as connection:
            value = await connection.fetchval(
                "SELECT count(*) FROM runner.session_events "
                "WHERE session_id = $1 AND event_type = $2",
                session_id,
                event_type,
            )
            return int(value)

    return _run(run())


# --------------------------------------------------------------------------------------
# Ownership loss: every command is a 503 and changes nothing
# --------------------------------------------------------------------------------------


async def _take_over_once(urls: DatabaseUrls) -> int:
    pool = ApplicationPool(urls.app.render_as_string(hide_password=False))
    try:
        return await take_over(pool, RestartReason.BACKEND_RESTART)
    finally:
        await pool.dispose()


def test_api_commands_after_another_owner_took_over_are_503_and_change_nothing(
    control_urls: DatabaseUrls, tmp_path: Path
) -> None:
    server = support.start_api_server(control_urls, tmp_path / "lost-owner.log")
    try:
        with httpx.Client(base_url=server.api_url, timeout=30.0) as client:
            created = str(_api_create_session(client)["id"])
            running_pause = _api_start_running(client)
            running_cancel = _api_start_running(client)
            running_speed = _api_start_running(client)
            paused_resume = _api_start_running(client)
            stopped = client.post(f"/sessions/{paused_resume}/pause")
            assert stopped.status_code == 200, stopped.text[:500]
            _wait_for_api_state(client, paused_resume, "OPERATOR_PAUSED")

            old_epoch = _ownership_epoch(control_urls)
            new_epoch = _run(_take_over_once(control_urls))
            assert new_epoch == old_epoch + 1

            after_takeover = {
                name: client.get(f"/sessions/{session_id}").json()["runner_state"]
                for name, session_id in {
                    "created": created,
                    "running_pause": running_pause,
                    "running_cancel": running_cancel,
                    "running_speed": running_speed,
                    "paused_resume": paused_resume,
                }.items()
            }
            assert after_takeover == {
                "created": "CREATED",
                "running_pause": "RESTART_PAUSED",
                "running_cancel": "RESTART_PAUSED",
                "running_speed": "RESTART_PAUSED",
                "paused_resume": "OPERATOR_PAUSED",
            }, after_takeover

            targets = (
                ("start", created, "CREATED", None),
                ("pause", running_pause, "RESTART_PAUSED", None),
                ("resume", paused_resume, "OPERATOR_PAUSED", None),
                ("cancel", running_cancel, "RESTART_PAUSED", None),
                ("speed", running_speed, "RESTART_PAUSED", 60),
            )
            for command, session_id, expected_state, new_speed in targets:
                before = _stored_state(control_urls, session_id)
                response = _control_request(client, session_id, command, speed=new_speed)
                body = assert_error(response, 503, "DATABASE_UNAVAILABLE")
                assert body["message"] == (
                    "The result could not be confirmed; the change may have been "
                    "stored. Repeating the command is safe."
                ), (command, body["message"])
                after = _stored_state(control_urls, session_id)
                assert after == before, (
                    f"the old owner's {command} changed session {session_id} after "
                    "another owner took over"
                )
                row = _run(_runner_row_for(control_urls, UUID(session_id)))
                assert row["runner_state"] == expected_state, (command, row)
                expected_epoch = {
                    "CREATED": 0,
                    "OPERATOR_PAUSED": old_epoch,
                    "RESTART_PAUSED": new_epoch,
                }[expected_state]
                assert row["owner_epoch"] == expected_epoch, (command, row)
            assert _ownership_epoch(control_urls) == new_epoch
    finally:
        server.stop()


# --------------------------------------------------------------------------------------
# A cancelled ownership check must not close the one connection that holds the lock
# --------------------------------------------------------------------------------------


class _SlowDbProxy:
    """Small TCP proxy that delays the ownership connection's replies by 30 ms.

    The real API server runs as a subprocess against this proxy, so the ownership
    check genuinely waits in the database protocol instead of in a monkeypatched
    helper.  A connection that prepares the exact ``SELECT 1`` query (the ownership
    check, or one one-off readiness check) is followed by watching for that same
    prepared statement to be executed again: the ownership connection repeats it
    every 250 ms, while the readiness pool connection does not.  From the second
    execution on its replies are delayed; the command row-lock wait is never
    stretched by the proxy.
    """

    def __init__(self, host: str, port: int, *, delay: float) -> None:
        self.delay = delay
        self._target = (host, port)
        self._connections = 0
        self._lock = threading.Lock()
        outer = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                with outer._lock:
                    outer._connections += 1
                state: dict[str, object] = {"slow": False, "statement": b""}
                try:
                    upstream = socket.create_connection(outer._target, timeout=10.0)
                except OSError:
                    return

                def client_to_server() -> None:
                    try:
                        while chunk := self.request.recv(65536):
                            if b"SELECT 1\x00" in chunk:
                                start = chunk.find(b"__asyncpg_stmt_")
                                if start >= 0:
                                    end = chunk.find(b"\x00", start)
                                    if end > start:
                                        state["statement"] = chunk[start:end]
                            statement = state["statement"]
                            if statement and chunk.startswith(b"B") and statement in chunk:
                                state["binds"] = int(state.get("binds", 0)) + 1
                                if state["binds"] >= 2:
                                    state["slow"] = True
                            upstream.sendall(chunk)
                    except OSError:
                        pass
                    finally:
                        with contextlib.suppress(OSError):
                            upstream.shutdown(socket.SHUT_WR)

                threading.Thread(target=client_to_server, daemon=True).start()
                try:
                    while chunk := upstream.recv(65536):
                        if state["slow"]:
                            time.sleep(outer.delay)
                        self.request.sendall(chunk)
                except OSError:
                    pass
                finally:
                    with contextlib.suppress(OSError):
                        upstream.close()
                    with contextlib.suppress(OSError):
                        self.request.close()

        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> _SlowDbProxy:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join(timeout=2.0)


def test_a_timed_out_command_during_ownership_check_keeps_other_sessions_running(
    control_urls: DatabaseUrls, tmp_path: Path
) -> None:
    """Two commands at the row lock: the second's 5 s limit cancels an ownership check.

    The real API server talks to PostgreSQL through a small proxy whose replies on
    the ownership connection are 30 ms late.  A transaction holds one session row;
    the first pause waits on that row and gives up at 5 s.  A speed command sent
    15 ms later gets the control lock just as the first gives up and reaches its own
    5 s limit during the ownership check of the one connection that holds the
    advisory lock.  That cancellation must not close the connection: both commands
    answer 503, the other sessions keep running, the epoch stays the same, no
    RESTART_PAUSED event appears, and the next command works.  The same
    two-command race is repeated three times on fresh sessions so that a run which
    happens to miss the narrow cancellation window still exercises the defect.
    """

    with _SlowDbProxy(control_urls.host, control_urls.port, delay=0.03) as proxy:
        proxy_urls = DatabaseUrls(
            bootstrap=control_urls.bootstrap.set(port=proxy.port),
            owner=control_urls.owner.set(port=proxy.port),
            app=control_urls.app.set(port=proxy.port),
            technician=control_urls.technician.set(port=proxy.port),
        )
        server = support.start_api_server(
            proxy_urls, tmp_path / "slow-ownership-server.log", timeout=60.0
        )
        try:
            initial_epoch = _ownership_epoch(control_urls)
            for _round in range(3):
                with httpx.Client(base_url=server.api_url, timeout=30.0) as setup:
                    blocked = _api_start_running(setup, speed=1)
                    others = [_api_start_running(setup, speed=1) for _ in range(2)]
                    before_epoch = _ownership_epoch(control_urls)
                assert before_epoch == initial_epoch, (initial_epoch, before_epoch)

                async def race(
                    blocked: str = blocked,
                    others: tuple[str, ...] = tuple(others),
                    before_epoch: int = before_epoch,
                ) -> None:
                    connection = await asyncpg.connect(control_urls.owner_dsn)
                    transaction = connection.transaction()
                    await transaction.start()
                    try:
                        # Hold the one session row: the pause has to wait on it.
                        await connection.fetchval(
                            "SELECT 1 FROM runner.runner_states WHERE session_id = $1 FOR UPDATE",
                            UUID(blocked),
                        )
                        before_rows = {
                            sid: dict(
                                await connection.fetchrow(
                                    "SELECT sim_ms, runner_state, owner_epoch "
                                    "FROM runner.runner_states WHERE session_id = $1",
                                    UUID(sid),
                                )
                            )
                            for sid in others
                        }
                        async with httpx.AsyncClient(
                            base_url=server.api_url, timeout=30.0
                        ) as client:
                            first = asyncio.create_task(client.post(f"/sessions/{blocked}/pause"))
                            await asyncio.sleep(0.015)
                            second = asyncio.create_task(
                                client.patch(f"/sessions/{blocked}/speed", json={"speed": 30})
                            )
                            first_response, second_response = await asyncio.gather(first, second)
                        for response in (first_response, second_response):
                            assert_error(response, 503, "DATABASE_UNAVAILABLE")

                        # Let the watcher run if the check did close the lock connection.
                        await asyncio.sleep(1.2)
                        epoch_after = int(
                            await connection.fetchval("SELECT epoch FROM runner.runner_ownership")
                        )
                        assert epoch_after == before_epoch, (before_epoch, epoch_after)
                        for sid in others:
                            row = dict(
                                await connection.fetchrow(
                                    "SELECT sim_ms, runner_state, owner_epoch, pause_reason "
                                    "FROM runner.runner_states WHERE session_id = $1",
                                    UUID(sid),
                                )
                            )
                            assert row["runner_state"] == "RUNNING", (sid, row)
                            assert row["pause_reason"] is None, (sid, row)
                            assert row["sim_ms"] > before_rows[sid]["sim_ms"], (
                                sid,
                                before_rows[sid],
                                row,
                            )
                            paused = await connection.fetchval(
                                "SELECT count(*) FROM runner.session_events "
                                "WHERE session_id = $1 AND event_type = 'RESTART_PAUSED'",
                                UUID(sid),
                            )
                            assert paused == 0, (sid, paused)
                        blocked_row = dict(
                            await connection.fetchrow(
                                "SELECT runner_state, owner_epoch, pause_reason, sim_ms "
                                "FROM runner.runner_states WHERE session_id = $1",
                                UUID(blocked),
                            )
                        )
                        assert blocked_row["runner_state"] == "RUNNING", blocked_row
                        assert blocked_row["owner_epoch"] == before_epoch, blocked_row
                        assert blocked_row["pause_reason"] is None, blocked_row
                    finally:
                        await transaction.rollback()
                        await connection.close()

                _run(race())

                # The row lock is gone: an ordinary command still works, and all
                # four sessions can be cancelled to leave the next round free.
                with httpx.Client(base_url=server.api_url, timeout=30.0) as client:
                    next_command = client.post(f"/sessions/{others[0]}/pause")
                    assert next_command.status_code == 200, next_command.text[:400]
                    assert next_command.json()["runner_state"] == "OPERATOR_PAUSED"
                    for session_id in (blocked, *others):
                        cancelled = client.post(f"/sessions/{session_id}/cancel")
                        assert cancelled.status_code == 200, cancelled.text[:400]
                        assert cancelled.json()["runner_state"] == "CANCELLED"
        finally:
            server.stop()


def test_a_cancelled_ownership_check_keeps_the_connection_and_the_lock(
    control_urls: DatabaseUrls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancel the ownership check at many moments; the connection and lock survive.

    The check is made genuinely slow in PostgreSQL (the SELECT 1 is replaced by
    ``pg_sleep(0.2)`` only on the ownership connection), then its caller is cancelled
    at several offsets while the query is active.  Each time the connection must
    still answer and the advisory lock must still be held.
    """

    async def scenario() -> None:
        lock = OwnershipLock(control_urls.app.render_as_string(hide_password=False))
        stop = asyncio.Event()
        helper = await asyncpg.connect(control_urls.admin_dsn)
        original_execute = AsyncConnection.execute

        async def slow_execute(
            self: AsyncConnection, statement: Any, *args: Any, **kwargs: Any
        ) -> Any:
            if self is lock._conn and str(statement).strip() == "SELECT 1":
                return await original_execute(self, text("SELECT pg_sleep(0.2)"), *args, **kwargs)
            return await original_execute(self, statement, *args, **kwargs)

        try:
            for _ in range(40):
                if await lock.acquire_or_retry(stop):
                    break
            else:
                raise AssertionError("could not acquire the ownership lock")
            monkeypatch.setattr(AsyncConnection, "execute", slow_execute)
            assert await lock.ping() is True

            for offset in (0.0, 0.01, 0.02, 0.03, 0.04, 0.05):
                check = asyncio.create_task(lock.ping())
                deadline = time.monotonic() + 5.0
                active = False
                while time.monotonic() < deadline:
                    active = bool(
                        await helper.fetchval(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE datname = current_database() AND state = 'active' "
                            "AND query LIKE '%pg_sleep%' AND pid <> pg_backend_pid()"
                        )
                    )
                    if active:
                        break
                    await asyncio.sleep(0.002)
                assert active, "the slow ownership check never became active in PostgreSQL"
                if offset:
                    await asyncio.sleep(offset)
                check.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await check
                assert await lock.ping() is True, (
                    f"cancelling the check at {offset}s damaged the ownership connection"
                )
                took = await helper.fetchval("SELECT pg_try_advisory_lock($1)", OWNERSHIP_LOCK_KEY)
                if took:
                    await helper.execute("SELECT pg_advisory_unlock($1)", OWNERSHIP_LOCK_KEY)
                assert took is False, (
                    f"the ownership lock was released by a cancellation at {offset}s"
                )
        finally:
            await helper.close()
            await lock.release()

    _run(scenario())


def test_a_really_cut_ownership_connection_still_pauses_sessions(
    control_urls: DatabaseUrls,
) -> None:
    """A genuinely terminated lock connection is still noticed and taken over.

    The ownership backend is terminated in PostgreSQL.  The watcher loses the lock,
    the database is taken over again with reason DATABASE_LOST, both running sessions
    become RESTART_PAUSED under the new epoch at the same sim_ms, and no row is left
    on the old epoch.  This is the old lost-ownership path, kept green.
    """

    async def scenario() -> None:
        app_pool, tech_pool = _pools(control_urls)
        clock = ManualClock()
        supervisor = RunnerSupervisor(app_pool, tech_pool, limits=MATRIX_LIMITS, clock=clock)
        await supervisor.start()
        await _ready(supervisor)
        try:
            async with connected(control_urls.admin_dsn) as owner:
                scenario_id = await _scenario_id(owner)
                session_ids = [
                    await _new_session(
                        app_pool,
                        scenario_id,
                        f"SYN-CUT-OWNER-{index}",
                        speed=1,
                        limits=MATRIX_LIMITS,
                    )
                    for index in range(2)
                ]
                for session_id in session_ids:
                    await supervisor.start_session(session_id)
                await _wait_until(
                    lambda: clock.pending_sleeps == len(session_ids),
                    timeout=20.0,
                    what="the two sessions waiting on the manual clock",
                )
                old_epoch = supervisor.epoch
                assert supervisor._lock._conn is not None
                backend_pid = int(
                    await supervisor._lock._conn.scalar(text("SELECT pg_backend_pid()"))
                )
                terminated = await owner.fetchval("SELECT pg_terminate_backend($1)", backend_pid)
                assert terminated is True
                await _wait_until(
                    lambda: supervisor.ready and supervisor.epoch == old_epoch + 1,
                    timeout=30.0,
                    what="ownership to recover after the real connection cut",
                )
                new_epoch = supervisor.epoch
                assert new_epoch == old_epoch + 1
                old_rows = await owner.fetchval(
                    "SELECT count(*) FROM runner.runner_states "
                    "WHERE session_id = ANY($1::uuid[]) AND owner_epoch = $2",
                    session_ids,
                    old_epoch,
                )
                assert old_rows == 0, "a row was left on the old ownership epoch"
                for session_id in session_ids:
                    row = await _runner_row(owner, session_id)
                    assert row["runner_state"] == "RESTART_PAUSED", row
                    assert row["pause_reason"] == "DATABASE_LOST", row
                    assert row["owner_epoch"] == new_epoch, row
                    assert row["sim_ms"] == 0, row
                    events = await owner.fetch(
                        "SELECT event_type FROM runner.session_events "
                        "WHERE session_id = $1 ORDER BY event_id",
                        session_id,
                    )
                    types = [event["event_type"] for event in events]
                    assert types.count("RESTART_PAUSED") == 1, types
                    assert "SESSION_RESUMED" not in types, types
                state_counts = dict(
                    await owner.fetch(
                        "SELECT runner_state, count(*)::int AS n FROM runner.runner_states "
                        "GROUP BY runner_state"
                    )
                )
                assert state_counts == {"RESTART_PAUSED": 2}, state_counts
        finally:
            await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    _run(scenario())


# --------------------------------------------------------------------------------------
# The ownership check before a command, and the periodic sweep, both matter
# --------------------------------------------------------------------------------------


def test_all_five_commands_refuse_when_the_lock_connection_is_gone_before_takeover(
    control_urls: DatabaseUrls,
) -> None:
    """Kill the lock connection, hold the watcher still: every command is 503.

    Nobody has taken over yet and the database row still names the old epoch, so
    only ``_command_epoch``'s ping of the exact ownership connection can tell
    that this process has lost the lock.  The watcher task is held cancelled (a
    hook, not a race with its speed); all five commands must answer 503 and
    leave every row and event untouched.
    """

    async def scenario() -> None:
        from ota_sim.api.app import create_app
        from ota_sim.persistence.settings import Settings, load_settings

        app_pool, tech_pool = _pools(control_urls)
        runner = None
        try:
            base = load_settings()
            settings = Settings(
                app_database_url=control_urls.app.render_as_string(hide_password=False),
                technician_database_url=control_urls.technician.render_as_string(
                    hide_password=False
                ),
                limits=base.limits,
            )
            app = create_app(app_pool, tech_pool, settings)
            runner = app.state.runner
            runner._clock = ManualClock()
            await runner.start()
            await _ready(runner)

            async with connected(control_urls.admin_dsn) as admin:
                scenario_id = await _scenario_id(admin)
                ids = {
                    name: await _new_session(
                        app_pool,
                        scenario_id,
                        f"SYN-LOCK-GONE-{index}",
                        speed=SPEED,
                        limits=MATRIX_LIMITS,
                    )
                    for index, name in enumerate(COMMANDS)
                }
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://testserver",
                    timeout=30.0,
                ) as client:
                    for name in ("pause", "resume", "cancel"):
                        response = await client.post(f"/api/v1/sessions/{ids[name]}/start")
                        assert response.status_code == 200, response.text[:400]
                    response = await client.post(f"/api/v1/sessions/{ids['resume']}/pause")
                    assert response.status_code == 200, response.text[:400]
                    before = {
                        session_id: await _full_state(admin, session_id)
                        for session_id in ids.values()
                    }
                    epoch_before = int(
                        await admin.fetchval("SELECT epoch FROM runner.runner_ownership")
                    )

                    # Hook: hold the watcher still, so while the lock is dead it
                    # cannot notice or take over.  No speed or sleep is involved.
                    watcher = runner._supervisor_task
                    assert watcher is not None
                    watcher.cancel()
                    with contextlib.suppress(asyncio.CancelledError):
                        await watcher
                    assert runner.ready is True
                    assert runner.epoch == epoch_before

                    lock_connection = runner._lock._conn
                    assert lock_connection is not None
                    backend_pid = int(await lock_connection.scalar(text("SELECT pg_backend_pid()")))
                    terminated = await admin.fetchval(
                        "SELECT pg_terminate_backend($1)", backend_pid
                    )
                    assert terminated is True

                    async def connection_is_gone() -> bool:
                        left = await admin.fetchval(
                            "SELECT count(*) FROM pg_stat_activity WHERE pid = $1", backend_pid
                        )
                        return int(left) == 0

                    # The answer above says only that the signal was sent.
                    await _wait_until_async(
                        connection_is_gone, timeout=20.0, what="the lock connection to end"
                    )
                    await asyncio.sleep(0.1)
                    assert runner.ready is True, "the held watcher was not the only observer"
                    assert runner.epoch == epoch_before

                    for name in COMMANDS:
                        if name == "speed":
                            response = await client.patch(
                                f"/api/v1/sessions/{ids[name]}/speed",
                                json={"speed": 30},
                            )
                        else:
                            response = await client.post(f"/api/v1/sessions/{ids[name]}/{name}")
                        assert_error(response, 503, "DATABASE_UNAVAILABLE")

                    for session_id in ids.values():
                        assert await _full_state(admin, session_id) == before[session_id]
                    assert (
                        int(await admin.fetchval("SELECT epoch FROM runner.runner_ownership"))
                        == epoch_before
                    )
                    assert runner.ready is True
        finally:
            if runner is not None:
                await runner.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    _run(scenario())


def test_a_lost_start_and_resume_answer_get_one_swept_task_each(
    control_urls: DatabaseUrls,
) -> None:
    """The periodic sweep gives a RUNNING session its task when no answer arrives.

    The start and resume transactions commit and then their answer is lost
    before the task is made (a hook raises right after the commit).  Nobody
    repeats the command: the watcher's periodic sweep must find the RUNNING
    session, give it exactly one task, and that task must go on ticking.
    """

    async def scenario() -> None:
        app_pool, tech_pool = _pools(control_urls)
        clock = ManualClock()
        supervisor = RunnerSupervisor(app_pool, tech_pool, limits=MATRIX_LIMITS, clock=clock)
        await supervisor.start()
        await _ready(supervisor)
        original_ensure = supervisor.ensure_task

        def live_task_count(session_id: UUID) -> int:
            return sum(
                1
                for task in asyncio.all_tasks()
                if task.get_name() == f"runner-session-{session_id}" and not task.done()
            )

        try:
            async with connected(control_urls.admin_dsn) as admin:
                scenario_id = await _scenario_id(admin)

                def lose_the_answer(session_id: UUID) -> None:
                    raise RuntimeError("the answer was lost after the commit")

                start_id = await _new_session(
                    app_pool,
                    scenario_id,
                    "SYN-SWEEP-START",
                    speed=1,
                    limits=MATRIX_LIMITS,
                )
                supervisor.ensure_task = lose_the_answer
                try:
                    with pytest.raises(RuntimeError):
                        await supervisor.start_session(start_id)
                finally:
                    supervisor.ensure_task = original_ensure
                row = await _runner_row(admin, start_id)
                assert row["runner_state"] == "RUNNING", row
                assert start_id not in supervisor._tasks, "the start made its task despite the hook"

                await _wait_until(
                    lambda: start_id in supervisor._tasks,
                    timeout=5.0,
                    what="the periodic sweep to adopt the RUNNING start session",
                )
                await _wait_until(
                    lambda: clock.pending_sleeps == 1,
                    timeout=5.0,
                    what="the swept start task to park on the manual clock",
                )
                assert live_task_count(start_id) == 1
                await _assert_tasks(supervisor, {start_id}, what="after the lost start")
                clock.advance(1.0)
                await _wait_until_async(
                    lambda: _sim_at_least(admin, start_id, 1000),
                    timeout=5.0,
                    what="the swept start task to tick",
                )
                assert live_task_count(start_id) == 1

                resume_id = await _new_session(
                    app_pool,
                    scenario_id,
                    "SYN-SWEEP-RESUME",
                    speed=1,
                    limits=MATRIX_LIMITS,
                )
                await supervisor.start_session(resume_id)
                await _wait_until(
                    lambda: resume_id in supervisor._tasks and clock.pending_sleeps == 2,
                    timeout=5.0,
                    what="the resume candidate running",
                )
                paused = await supervisor.pause_session(resume_id)
                assert paused.state is RunnerStatus.OPERATOR_PAUSED
                await _wait_until(
                    lambda: resume_id not in supervisor._tasks and clock.pending_sleeps == 1,
                    timeout=5.0,
                    what="the paused resume candidate to have no task",
                )
                supervisor.ensure_task = lose_the_answer
                try:
                    with pytest.raises(RuntimeError):
                        await supervisor.resume_session(resume_id)
                finally:
                    supervisor.ensure_task = original_ensure
                row = await _runner_row(admin, resume_id)
                assert row["runner_state"] == "RUNNING", row
                assert resume_id not in supervisor._tasks, (
                    "the resume made its task despite the hook"
                )
                await _wait_until(
                    lambda: resume_id in supervisor._tasks,
                    timeout=5.0,
                    what="the periodic sweep to adopt the RUNNING resume session",
                )
                await _wait_until(
                    lambda: clock.pending_sleeps == 2,
                    timeout=5.0,
                    what="the swept resume task to park on the manual clock",
                )
                assert live_task_count(resume_id) == 1
                await _assert_tasks(supervisor, {start_id, resume_id}, what="after the lost resume")
                clock.advance(1.0)
                await _wait_until_async(
                    lambda: _sim_at_least(admin, resume_id, 1000),
                    timeout=5.0,
                    what="the swept resume task to tick",
                )
                assert live_task_count(resume_id) == 1
                assert live_task_count(start_id) == 1

                # A paused session and an ended session must get no task, and an
                # ended task must no longer be in the tracked list.
                paused_id = await _new_session(
                    app_pool,
                    scenario_id,
                    "SYN-SWEEP-PAUSED",
                    speed=1,
                    limits=MATRIX_LIMITS,
                )
                await supervisor.start_session(paused_id)
                await _wait_until(
                    lambda: paused_id in supervisor._tasks and clock.pending_sleeps == 3,
                    timeout=5.0,
                    what="the paused candidate running",
                )
                await supervisor.pause_session(paused_id)
                await _wait_until(
                    lambda: paused_id not in supervisor._tasks and clock.pending_sleeps == 2,
                    timeout=5.0,
                    what="the paused session to have no task",
                )

                ended_id = await _new_session(
                    app_pool,
                    scenario_id,
                    "SYN-SWEEP-ENDED",
                    speed=1,
                    limits=MATRIX_LIMITS,
                )
                await supervisor.start_session(ended_id)
                await _wait_until(
                    lambda: ended_id in supervisor._tasks and clock.pending_sleeps == 3,
                    timeout=5.0,
                    what="the ended candidate running",
                )
                ended_task = supervisor._tasks[ended_id]
                await supervisor.cancel_session(ended_id)
                await _wait_until(
                    lambda: (
                        ended_id not in supervisor._tasks
                        and clock.pending_sleeps == 2
                        and ended_task.done()
                    ),
                    timeout=5.0,
                    what="the ended task to leave the list",
                )

                active_tasks = {
                    start_id: supervisor._tasks[start_id],
                    resume_id: supervisor._tasks[resume_id],
                }
                # Over at least three sweep intervals: active sessions keep the
                # same task, paused/ended sessions get none, and no finished task
                # stays in the tracked list.
                for sweep in range(3):
                    await asyncio.sleep(1.2)
                    await _assert_tasks(
                        supervisor,
                        {start_id, resume_id},
                        what=f"after sweep interval {sweep + 1}",
                    )
                    for session_id, task in active_tasks.items():
                        assert supervisor._tasks.get(session_id) is task, (
                            f"sweep {sweep + 1} replaced the active task of {session_id}"
                        )
                        assert not task.done()
                        assert live_task_count(session_id) == 1
                    assert paused_id not in supervisor._tasks
                    assert live_task_count(paused_id) == 0
                    assert ended_id not in supervisor._tasks
                    assert live_task_count(ended_id) == 0
                    assert ended_task.done()
                    assert ended_task not in supervisor._tasks.values()
                    assert all(not task.done() for task in supervisor._tasks.values())
        finally:
            await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    _run(scenario())


async def _sim_at_least(owner: asyncpg.Connection, session_id: UUID, sim_ms: int) -> bool:
    value = await owner.fetchval(
        "SELECT sim_ms FROM runner.runner_states WHERE session_id = $1", session_id
    )
    return value is not None and int(value) >= sim_ms


# --------------------------------------------------------------------------------------
# A damaged event cursor: cancel still works, speed is a conflict, one log line
# --------------------------------------------------------------------------------------


def test_damaged_event_log_is_cancelled_without_an_event_and_speed_conflicts(
    control_urls: DatabaseUrls, capsys: pytest.CaptureFixture[str]
) -> None:
    async def scenario() -> None:
        app_pool, tech_pool = _pools(control_urls)
        clock = ManualClock()
        supervisor = RunnerSupervisor(app_pool, tech_pool, limits=MATRIX_LIMITS, clock=clock)
        await supervisor.start()
        await _ready(supervisor)
        try:
            async with connected(control_urls.admin_dsn) as owner:
                scenario_id = await _scenario_id(owner)
                session_id = await _new_session(
                    app_pool, scenario_id, "SYN-DAMAGED", speed=SPEED, limits=MATRIX_LIMITS
                )
                await supervisor.start_session(session_id)
                await _wait_until(
                    lambda: clock.pending_sleeps == 1, what="damaged candidate sleeping"
                )
                clock.advance(TICK_INTERVAL + EPS)
                await _wait_until(
                    lambda: clock.pending_sleeps == 1, what="damaged candidate ticked"
                )
                before = await _full_state(owner, session_id)
                assert len(before["events"]) >= 4
                # The cursor no longer names a contiguous 1..n log: the state is unreadable.
                await owner.execute(
                    "UPDATE runner.runner_states SET last_event_id = 1 WHERE session_id = $1",
                    session_id,
                )
                damaged = await _full_state(owner, session_id)
                assert damaged["runner"][0]["last_event_id"] == 1
                assert damaged["runner"][0]["sim_ms"] == 1000
                assert not [
                    line
                    for line in capsys.readouterr().err.splitlines()
                    if line.startswith("runner: cancelled ")
                ]

                pause = await _invoke_command(supervisor, session_id, "pause")
                assert pause.kind == CONFLICT and pause.state == "RUNNING"
                assert pause.allowed == ("cancel",), pause
                assert await _full_state(owner, session_id) == damaged

                speed = await _invoke_command(supervisor, session_id, "speed", new_speed=30)
                assert speed.kind == CONFLICT and speed.state == "RUNNING"
                assert speed.allowed == ("cancel",), speed
                assert await _full_state(owner, session_id) == damaged

                cancelled = await _invoke_command(supervisor, session_id, "cancel")
                assert cancelled.kind == "ok" and cancelled.state == "CANCELLED"
                after = await _full_state(owner, session_id)

                # No event number may be written into a log whose numbers do not fit.
                assert after["events"] == damaged["events"]
                assert after["runner"][0]["last_event_id"] == 1
                assert after["runner"][0]["runner_state"] == "CANCELLED"
                assert after["runner"][0]["stop_reason"] == "CANCELLED"
                assert after["runner"][0]["pause_reason"] is None
                assert after["runner"][0]["finished_at"] is not None
                assert after["runner"][0]["sim_ms"] == damaged["runner"][0]["sim_ms"]
                assert after["runner"][0]["owner_epoch"] == damaged["runner"][0]["owner_epoch"]
                for table in (
                    "checkpoint",
                    "telemetry",
                    "findings",
                    "transitions",
                    "summary",
                    "truth",
                    "config",
                    "session",
                    "vehicle",
                ):
                    assert after[table] == damaged[table], table
                assert await _full_state(owner, session_id) == after

                repeated = await _invoke_command(supervisor, session_id, "cancel")
                assert repeated.kind == "ok" and repeated.state == "CANCELLED"
                assert await _full_state(owner, session_id) == after
                await _assert_tasks(supervisor, set(), what="after damaged cancel")

                # A CREATED session whose cursor does not fit its log must be a safe
                # 409 too, never an event-id collision/500 on start.
                created_id = await _new_session(
                    app_pool,
                    scenario_id,
                    "SYN-DAMAGED-CREATED",
                    speed=SPEED,
                    limits=MATRIX_LIMITS,
                )
                await owner.execute(
                    "UPDATE runner.runner_states SET last_event_id = 0 WHERE session_id = $1",
                    created_id,
                )
                created_damaged = await _full_state(owner, created_id)
                started = await _invoke_command(supervisor, created_id, "start")
                assert started.kind == CONFLICT and started.state == "CREATED", started
                assert started.allowed == ("cancel",), started
                assert await _full_state(owner, created_id) == created_damaged
                bad_speed = await _invoke_command(supervisor, created_id, "speed", new_speed=30)
                assert bad_speed.kind == CONFLICT and bad_speed.state == "CREATED", bad_speed
                assert bad_speed.allowed == ("cancel",), bad_speed
                assert await _full_state(owner, created_id) == created_damaged
                await _assert_tasks(supervisor, set(), what="after damaged start conflict")
        finally:
            await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())

    captured = capsys.readouterr()
    cancelled_lines = [
        line for line in captured.err.splitlines() if line.startswith("runner: cancelled ")
    ]
    assert len(cancelled_lines) == 1, captured.err
    line = cancelled_lines[0]
    assert "reason=STATE_UNREADABLE" in line, line
    # The one log line names the session and the simulated second, nothing private.
    assert "session_id=" in line and "sim_ms=1000" in line, line
    assert "task failed" not in captured.err, captured.err


# --------------------------------------------------------------------------------------
# Live-session cap: a no-op start or resume of a RUNNING session is not a 429
# --------------------------------------------------------------------------------------


def test_noop_start_and_resume_at_live_limit_are_not_429(
    control_urls: DatabaseUrls,
) -> None:
    limits = Limits(max_live_sessions=1, max_sessions=100)

    async def scenario() -> None:
        app_pool, tech_pool = _pools(control_urls)
        clock = ManualClock()
        supervisor = RunnerSupervisor(app_pool, tech_pool, limits=limits, clock=clock)
        await supervisor.start()
        await _ready(supervisor)
        try:
            async with connected(control_urls.admin_dsn) as owner:
                scenario_id = await _scenario_id(owner)
                a = await _new_session(
                    app_pool, scenario_id, "SYN-CAP-A", speed=SPEED, limits=limits
                )
                b = await _new_session(
                    app_pool, scenario_id, "SYN-CAP-B", speed=SPEED, limits=limits
                )
                c = await _new_session(
                    app_pool, scenario_id, "SYN-CAP-C", speed=SPEED, limits=limits
                )

                await supervisor.start_session(a)
                await _assert_tasks(supervisor, {a}, what="A running at the cap")
                a_running = await _full_state(owner, a)

                # At the cap, start/resume of the RUNNING session is an unchanged 200.
                noop_start = await supervisor.start_session(a)
                assert noop_start.runtime is None
                assert noop_start.runner.state is RunnerStatus.RUNNING
                assert await _full_state(owner, a) == a_running
                noop_resume = await supervisor.resume_session(a)
                assert noop_resume.state is RunnerStatus.RUNNING
                assert await _full_state(owner, a) == a_running
                await _assert_tasks(supervisor, {a}, what="no-op start/resume at cap")

                # A real start at the cap is a 429 naming limit, current and action.
                b_created = await _full_state(owner, b)
                with pytest.raises(LimitExceeded) as start_error:
                    await supervisor.start_session(b)
                error = start_error.value
                assert error.limit == "live_sessions"
                assert error.limit_value == 1 and error.current == 1
                assert "Pause or cancel" in error.action
                assert await _full_state(owner, b) == b_created
                await _assert_tasks(supervisor, {a}, what="after refused start at cap")

                # Pausing A frees the one live slot; resuming it fills it again.
                await supervisor.pause_session(a)
                await _assert_tasks(supervisor, set(), what="A paused")
                resumed = await supervisor.resume_session(a)
                assert resumed.state is RunnerStatus.RUNNING
                await _assert_tasks(supervisor, {a}, what="A resumed")

                # Pause A and start B: the cap is full with B, and resuming A is 429.
                await supervisor.pause_session(a)
                await supervisor.start_session(b)
                await _assert_tasks(supervisor, {b}, what="B running at the cap")
                a_paused = await _full_state(owner, a)
                b_running = await _full_state(owner, b)
                with pytest.raises(LimitExceeded) as resume_error:
                    await supervisor.resume_session(a)
                error = resume_error.value
                assert error.limit == "live_sessions"
                assert error.limit_value == 1 and error.current == 1
                assert await _full_state(owner, a) == a_paused
                await _assert_tasks(supervisor, {b}, what="after refused resume at cap")

                # A no-op resume and a no-op start of the live B are still 200.
                live_resume = await supervisor.resume_session(b)
                assert live_resume.state is RunnerStatus.RUNNING
                assert await _full_state(owner, b) == b_running
                live_start = await supervisor.start_session(b)
                assert live_start.runtime is None
                assert live_start.runner.state is RunnerStatus.RUNNING
                assert await _full_state(owner, b) == b_running
                await _assert_tasks(supervisor, {b}, what="no-op resume/start at cap")

                # A real start of another row is still refused.
                c_created = await _full_state(owner, c)
                with pytest.raises(LimitExceeded):
                    await supervisor.start_session(c)
                assert await _full_state(owner, c) == c_created
                await _assert_tasks(supervisor, {b}, what="after refused start C")
        finally:
            await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())


# --------------------------------------------------------------------------------------
# Race harness: 200 repetitions, each checked against a small serial model
# --------------------------------------------------------------------------------------

RACE_REPETITIONS = 200


@contextlib.asynccontextmanager
async def _supervised(
    urls: DatabaseUrls, *, limits: Limits, clock: ManualClock | None = None
) -> AsyncIterator[tuple[RunnerSupervisor, ApplicationPool, TechnicianPool, ManualClock]]:
    app_pool, tech_pool = _pools(urls)
    clock = clock or ManualClock()
    supervisor = RunnerSupervisor(app_pool, tech_pool, limits=limits, clock=clock)
    try:
        await supervisor.start()
        await _ready(supervisor)
        yield supervisor, app_pool, tech_pool, clock
    finally:
        await supervisor.stop()
        await app_pool.dispose()
        await tech_pool.dispose()


async def _events_full(owner: asyncpg.Connection, session_id: UUID) -> list[dict[str, Any]]:
    rows = await owner.fetch(
        "SELECT event_id, sim_ms, event_type, visibility, schema_version, payload, recorded_at "
        "FROM runner.session_events WHERE session_id = $1 ORDER BY event_id",
        session_id,
    )
    events: list[dict[str, Any]] = []
    for row in rows:
        event = dict(row)
        payload = event["payload"]
        event["payload"] = json.loads(payload) if isinstance(payload, str) else payload
        events.append(event)
    return events


async def _trace(owner: asyncpg.Connection, session_id: UUID) -> dict[str, Any]:
    """The part of a session a race is judged by, in two reads.

    ``session_state`` is one round trip for the runner row, truth and counters; the
    separate event read keeps the full payload and recorded_at for the event checks.
    """

    state = await session_state(owner, session_id)
    return {
        "runner": state["runner"],
        "events": await _events_full(owner, session_id),
        "truth": state["truth"],
        "telemetry": int(state["telemetry_count"]),
    }


def _delta(before: dict[str, Any], after: dict[str, Any]) -> list[dict[str, Any]]:
    return after["events"][len(before["events"]) :]


def _lifecycle(delta: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [event for event in delta if event["event_type"] in LIFECYCLE_EVENTS]


def _terminal_events(events: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    return [event for event in events if event["event_type"] in TERMINAL_EVENTS]


def _assert_append_only(before: dict[str, Any], after: dict[str, Any], where: str) -> None:
    assert after["events"][: len(before["events"])] == before["events"], (
        f"{where}: the event history was rewritten"
    )
    _assert_contiguous_ids([event["event_id"] for event in after["events"]], context=where)
    assert after["runner"]["last_event_id"] == after["events"][-1]["event_id"], (
        f"{where}: event cursor {after['runner']['last_event_id']} != "
        f"{after['events'][-1]['event_id']}"
    )


def _assert_event(
    event: dict[str, Any], kind: str, sim_ms: int, payload: dict[str, Any], where: str
) -> None:
    assert event["event_type"] == kind, f"{where}: {event['event_type']} != {kind}"
    assert event["sim_ms"] == sim_ms, f"{where}: sim_ms {event['sim_ms']} != {sim_ms}"
    assert event["payload"] == payload, f"{where}: payload {event['payload']} != {payload}"
    assert event["visibility"] == "ADMIN", f"{where}: visibility {event['visibility']}"
    assert event["recorded_at"] is not None, f"{where}: recorded_at is missing"


def _event_types(events: Sequence[dict[str, Any]]) -> list[str]:
    return [event["event_type"] for event in events]


async def _delayed_control(
    delay: float,
    supervisor: RunnerSupervisor,
    session_id: UUID,
    command: str,
    *,
    new_speed: int | str | None = None,
) -> Outcome:
    if delay > 0:
        await asyncio.sleep(delay)
    return await _invoke_command(supervisor, session_id, command, new_speed=new_speed)


async def _delayed_advance(delay: float, clock: ManualClock, interval: float) -> None:
    if delay > 0:
        await asyncio.sleep(delay)
    clock.advance(interval + EPS)


async def _drive_ticks(clock: ManualClock, count: int) -> None:
    """Advance the manual clock one tick at a time, waiting for each commit to land."""

    for index in range(count):
        await _wait_until(
            lambda: clock.pending_sleeps >= 1, what=f"tick {index + 1}: task sleeping"
        )
        clock.advance(TICK_INTERVAL + EPS)
        await _wait_until(
            lambda: clock.pending_sleeps >= 1, what=f"tick {index + 1}: tick committed"
        )


async def _start_short_session(
    owner: asyncpg.Connection,
    app_pool: ApplicationPool,
    supervisor: RunnerSupervisor,
    clock: ManualClock,
    scenario_id: UUID,
    code: str,
    *,
    ticks: int,
    limits: Limits,
    vehicle_id: UUID | None = None,
) -> UUID:
    session_id = await _new_session(
        app_pool, scenario_id, code, speed=SPEED, limits=limits, vehicle_id=vehicle_id
    )
    await _shorten_config(owner, session_id, ticks)
    await supervisor.start_session(session_id)
    await _wait_until(lambda: clock.pending_sleeps == 1, what=f"{code}: first wait before a tick")
    return session_id


async def _drive_to_sim(
    clock: ManualClock,
    owner: asyncpg.Connection,
    session_id: UUID,
    target_sim_ms: int,
) -> None:
    row = await _runner_row(owner, session_id)
    assert row["runner_state"] == "RUNNING" and row["sim_ms"] == 0, row
    assert target_sim_ms % 1000 == 0
    await _drive_ticks(clock, target_sim_ms // 1000)
    row = await _runner_row(owner, session_id)
    assert row["runner_state"] == "RUNNING", row
    assert row["sim_ms"] == target_sim_ms, row
    await _wait_until(
        lambda: clock.pending_sleeps == 1, what=f"{session_id}: waiting at {target_sim_ms}"
    )


# ---- start / start --------------------------------------------------------------------


def test_race_start_start_200(control_urls: DatabaseUrls) -> None:
    """Two starts race on one CREATED row: one SESSION_STARTED, one task, no tick."""

    async def scenario() -> None:
        async with (
            _supervised(control_urls, limits=RACE_LIMITS) as (
                supervisor,
                app_pool,
                _tech,
                _clock,
            ),
            connected(control_urls.owner_dsn) as owner,
        ):
            scenario_id = await _scenario_id(owner)
            rng = random.Random(1201)
            vehicles = await _precreate_vehicles(
                app_pool, [f"SYN-RACE-SS-{i:03d}" for i in range(RACE_REPETITIONS)]
            )
            for rep in range(RACE_REPETITIONS):
                where = f"start/start rep {rep}"
                code = f"SYN-RACE-SS-{rep:03d}"
                session_id = await _new_session(
                    app_pool,
                    scenario_id,
                    code,
                    speed=SPEED,
                    limits=RACE_LIMITS,
                    vehicle_id=vehicles[code],
                )
                before = await _trace(owner, session_id)
                assert before["runner"]["runner_state"] == "CREATED"
                outcomes = await asyncio.gather(
                    _delayed_control(rng.uniform(0, 0.004), supervisor, session_id, "start"),
                    _delayed_control(rng.uniform(0, 0.004), supervisor, session_id, "start"),
                )
                after = await _trace(owner, session_id)

                # Serial model: [start, start] -> both collect the same one change.
                assert outcomes == [
                    Outcome("ok", "RUNNING"),
                    Outcome("ok", "RUNNING"),
                ], (where, outcomes)
                assert after["runner"]["runner_state"] == "RUNNING", where
                assert after["runner"]["sim_ms"] == 0, where
                assert after["runner"]["owner_epoch"] == supervisor.epoch, where
                _assert_append_only(before, after, where)
                delta = _delta(before, after)
                assert _event_types(delta) == [
                    "SESSION_STARTED",
                    "TELEMETRY_RECEIVED",
                    "ASSESSMENT_CHANGED",
                ], (where, _event_types(delta))
                _assert_event(
                    delta[0],
                    "SESSION_STARTED",
                    0,
                    {"speed": SPEED, "engine_version": ENGINE_VERSION},
                    where,
                )
                assert _event_types(_lifecycle(after["events"])) == [
                    "SESSION_CREATED",
                    "SESSION_STARTED",
                ], (where, _event_types(after["events"]))
                assert _terminal_events(after["events"]) == [], where
                assert after["telemetry"] == 1, where
                assert len(after["events"]) == 4, where
                await _assert_tasks(supervisor, {session_id}, where)

                # Clean up the RUNNING row so the next repetition starts with no task.
                cancelled = await supervisor.cancel_session(session_id)
                assert cancelled.state is RunnerStatus.CANCELLED
                await _assert_tasks(supervisor, set(), where + " cleanup")
                cleaned_row = await _runner_row(owner, session_id)
                assert cleaned_row["runner_state"] == "CANCELLED"

    asyncio.run(scenario())


# ---- resume / resume ------------------------------------------------------------------


def test_race_resume_resume_200(control_urls: DatabaseUrls) -> None:
    """Two resumes race on an OPERATOR_PAUSED row: one SESSION_RESUMED, one task."""

    async def scenario() -> None:
        async with (
            _supervised(control_urls, limits=RACE_LIMITS) as (
                supervisor,
                app_pool,
                _tech,
                _clock,
            ),
            connected(control_urls.owner_dsn) as owner,
        ):
            scenario_id = await _scenario_id(owner)
            rng = random.Random(1202)
            vehicles = await _precreate_vehicles(
                app_pool, [f"SYN-RACE-RR-{i:03d}" for i in range(RACE_REPETITIONS)]
            )
            for rep in range(RACE_REPETITIONS):
                where = f"resume/resume rep {rep}"
                code = f"SYN-RACE-RR-{rep:03d}"
                session_id = await _new_session(
                    app_pool,
                    scenario_id,
                    code,
                    speed=SPEED,
                    limits=RACE_LIMITS,
                    vehicle_id=vehicles[code],
                )
                await supervisor.start_session(session_id)
                paused = await supervisor.pause_session(session_id)
                assert paused.state is RunnerStatus.OPERATOR_PAUSED
                before = await _trace(owner, session_id)
                assert before["runner"]["runner_state"] == "OPERATOR_PAUSED"
                assert before["runner"]["sim_ms"] == 0
                outcomes = await asyncio.gather(
                    _delayed_control(rng.uniform(0, 0.004), supervisor, session_id, "resume"),
                    _delayed_control(rng.uniform(0, 0.004), supervisor, session_id, "resume"),
                )
                after = await _trace(owner, session_id)

                # Serial model: [resume, resume] -> one change, the second is unchanged.
                assert outcomes == [
                    Outcome("ok", "RUNNING"),
                    Outcome("ok", "RUNNING"),
                ], (where, outcomes)
                assert after["runner"]["runner_state"] == "RUNNING", where
                assert after["runner"]["sim_ms"] == 0, where
                assert after["runner"]["owner_epoch"] == supervisor.epoch, where
                _assert_append_only(before, after, where)
                delta = _delta(before, after)
                assert _event_types(_lifecycle(delta)) == ["SESSION_RESUMED"], (
                    where,
                    _event_types(delta),
                )
                _assert_event(
                    delta[0],
                    "SESSION_RESUMED",
                    0,
                    {"speed": SPEED, "engine_version": ENGINE_VERSION},
                    where,
                )
                assert _event_types(after["events"]).count("SESSION_RESUMED") == 1
                assert _terminal_events(after["events"]) == [], where
                assert after["telemetry"] == before["telemetry"] == 1, where
                await _assert_tasks(supervisor, {session_id}, where)

                cancelled = await supervisor.cancel_session(session_id)
                assert cancelled.state is RunnerStatus.CANCELLED
                await _assert_tasks(supervisor, set(), where + " cleanup")

    asyncio.run(scenario())


# ---- pause / cancel -------------------------------------------------------------------


def test_race_pause_cancel_200(control_urls: DatabaseUrls) -> None:
    """Pause and cancel race on a RUNNING row: both orders end CANCELLED, one end."""

    async def scenario() -> None:
        async with (
            _supervised(control_urls, limits=RACE_LIMITS) as (
                supervisor,
                app_pool,
                _tech,
                clock,
            ),
            connected(control_urls.owner_dsn) as owner,
        ):
            scenario_id = await _scenario_id(owner)
            rng = random.Random(1203)
            vehicles = await _precreate_vehicles(
                app_pool, [f"SYN-RACE-PC-{i:03d}" for i in range(RACE_REPETITIONS)]
            )
            for rep in range(RACE_REPETITIONS):
                where = f"pause/cancel rep {rep}"
                code = f"SYN-RACE-PC-{rep:03d}"
                session_id = await _new_session(
                    app_pool,
                    scenario_id,
                    code,
                    speed=SPEED,
                    limits=RACE_LIMITS,
                    vehicle_id=vehicles[code],
                )
                await supervisor.start_session(session_id)
                before = await _trace(owner, session_id)
                assert before["runner"]["runner_state"] == "RUNNING"
                pause_out, cancel_out = await asyncio.gather(
                    _delayed_control(rng.uniform(0, 0.004), supervisor, session_id, "pause"),
                    _delayed_control(rng.uniform(0, 0.004), supervisor, session_id, "cancel"),
                )
                after = await _trace(owner, session_id)
                await _assert_tasks(supervisor, set(), where)

                # Serial model of the table, two orders of the same pair:
                #   [pause, cancel] -> PAUSED then CANCELLED, pause 200, cancel 200
                #   [cancel, pause] -> CANCELLED only, pause 409 naming CANCELLED
                if pause_out.kind == "ok":
                    assert pause_out == Outcome("ok", "OPERATOR_PAUSED"), (where, pause_out)
                    assert cancel_out == Outcome("ok", "CANCELLED"), (where, cancel_out)
                    delta = _delta(before, after)
                    assert _event_types(_lifecycle(delta)) == [
                        "SESSION_PAUSED",
                        "SESSION_CANCELLED",
                    ], (where, _event_types(delta))
                    _assert_event(
                        _lifecycle(delta)[0], "SESSION_PAUSED", 0, {"reason": "OPERATOR"}, where
                    )
                    _assert_event(_lifecycle(delta)[1], "SESSION_CANCELLED", 0, {}, where)
                else:
                    assert pause_out == Outcome(CONFLICT, "CANCELLED", ("cancel",)), (
                        where,
                        pause_out,
                    )
                    assert cancel_out == Outcome("ok", "CANCELLED"), (where, cancel_out)
                    delta = _delta(before, after)
                    assert _event_types(_lifecycle(delta)) == ["SESSION_CANCELLED"], (
                        where,
                        _event_types(delta),
                    )
                    _assert_event(_lifecycle(delta)[0], "SESSION_CANCELLED", 0, {}, where)

                assert after["runner"]["runner_state"] == "CANCELLED", where
                assert after["runner"]["stop_reason"] == "CANCELLED", where
                assert after["runner"]["sim_ms"] == 0, where
                assert after["telemetry"] == before["telemetry"] == 1, where
                assert after["truth"] == before["truth"], where
                _assert_append_only(before, after, where)
                terminal = _terminal_events(after["events"])
                assert _event_types(terminal) == ["SESSION_CANCELLED"], (where, terminal)
                assert after["events"][-1]["event_type"] == "SESSION_CANCELLED", where
                assert after["events"][-1]["sim_ms"] == 0, where

                # After the terminal command there is no tick, even if time moves on.
                clock.advance(3 * TICK_INTERVAL)
                await asyncio.sleep(0.005)
                assert await _trace(owner, session_id) == after, (
                    f"{where}: a tick happened after CANCELLED"
                )

    asyncio.run(scenario())


# ---- tick / pause ---------------------------------------------------------------------


def test_race_tick_pause_200(control_urls: DatabaseUrls) -> None:
    """The next tick and a pause race: the tick either commits first or is rejected."""

    async def scenario() -> None:
        async with (
            _supervised(control_urls, limits=RACE_LIMITS) as (
                supervisor,
                app_pool,
                _tech,
                clock,
            ),
            connected(control_urls.owner_dsn) as owner,
        ):
            scenario_id = await _scenario_id(owner)
            rng = random.Random(1204)
            vehicles = await _precreate_vehicles(
                app_pool, [f"SYN-RACE-TP-{i:03d}" for i in range(RACE_REPETITIONS)]
            )
            for rep in range(RACE_REPETITIONS):
                where = f"tick/pause rep {rep}"
                code = f"SYN-RACE-TP-{rep:03d}"
                session_id = await _new_session(
                    app_pool,
                    scenario_id,
                    code,
                    speed=SPEED,
                    limits=RACE_LIMITS,
                    vehicle_id=vehicles[code],
                )
                await supervisor.start_session(session_id)
                before = await _trace(owner, session_id)
                assert before["runner"]["runner_state"] == "RUNNING"
                assert before["runner"]["sim_ms"] == 0
                _, pause_out = await asyncio.gather(
                    _delayed_advance(rng.uniform(0, 0.004), clock, TICK_INTERVAL),
                    _delayed_control(rng.uniform(0, 0.004), supervisor, session_id, "pause"),
                )
                after = await _trace(owner, session_id)
                await _assert_tasks(supervisor, set(), where)

                # Serial model: [tick, pause] moves the clock to 1000 then pauses;
                # [pause, tick] pauses at 0 and the tick is rejected.  In both the
                # only lifecycle event is SESSION_PAUSED at the final simulated second.
                assert pause_out == Outcome("ok", "OPERATOR_PAUSED"), (where, pause_out)
                assert after["runner"]["runner_state"] == "OPERATOR_PAUSED", where
                assert after["runner"]["pause_reason"] == "OPERATOR", where
                _assert_append_only(before, after, where)
                delta = _delta(before, after)
                lifecycle = _lifecycle(delta)
                assert _event_types(lifecycle) == ["SESSION_PAUSED"], (
                    where,
                    _event_types(delta),
                )
                final_sim = after["runner"]["sim_ms"]
                assert final_sim in {0, 1000}, (where, final_sim)
                _assert_event(
                    lifecycle[0],
                    "SESSION_PAUSED",
                    final_sim,
                    {"reason": "OPERATOR"},
                    where,
                )
                assert _terminal_events(after["events"]) == [], where
                assert after["telemetry"] == 1 + final_sim // 1000, (
                    where,
                    after["telemetry"],
                    final_sim,
                )
                if final_sim == 0:
                    assert _event_types(delta) == ["SESSION_PAUSED"], (
                        where,
                        _event_types(delta),
                    )
                else:
                    # Exactly one whole tick (stage + report) happened before the pause.
                    assert _event_types(delta)[-1] == "SESSION_PAUSED"
                    assert _event_types(delta).count("TELEMETRY_RECEIVED") == 1, (
                        where,
                        _event_types(delta),
                    )
                    assert _event_types(delta).count("STAGE_CHANGED") == 1, (
                        where,
                        _event_types(delta),
                    )

                # A paused row has no task and takes no further ticks.
                clock.advance(3 * TICK_INTERVAL)
                await asyncio.sleep(0.005)
                assert await _trace(owner, session_id) == after, (
                    f"{where}: a tick happened after the pause"
                )
                cancelled = await supervisor.cancel_session(session_id)
                assert cancelled.state is RunnerStatus.CANCELLED
                await _assert_tasks(supervisor, set(), where + " cleanup")

    asyncio.run(scenario())


async def _settle_terminal(
    owner: asyncpg.Connection,
    supervisor: RunnerSupervisor,
    session_id: UUID,
    *,
    where: str,
) -> None:
    """Wait until the race left a terminal row and no task behind."""

    async def terminal() -> bool:
        row = await _runner_row(owner, session_id)
        return row["runner_state"] in {"FINISHED", "CANCELLED"}

    await _wait_until_async(terminal, timeout=10.0, what=f"{where}: terminal row")
    await _assert_tasks(supervisor, set(), where)


# ---- finish / cancel ------------------------------------------------------------------


def test_race_finish_cancel_200(control_urls: DatabaseUrls) -> None:
    """The finishing tick and a cancel race at the last simulated second.

    Serial orders of the table:
      [finish tick, cancel] -> FINISHED/COMPLETED at 9000, cancel is 409 (allowed none);
                               the installed truth is the target version.
      [cancel, finish tick] -> CANCELLED at 8000, the tick is rejected, no
                               SESSION_FINISHED is written; truth stays starting.
    Every trace must match exactly one of those orders and have one terminal event.
    """

    async def scenario() -> None:
        async with (
            _supervised(control_urls, limits=RACE_LIMITS) as (
                supervisor,
                app_pool,
                _tech,
                clock,
            ),
            connected(control_urls.owner_dsn) as owner,
        ):
            scenario_id = await _scenario_id(owner)
            rng = random.Random(1205)
            vehicles = await _precreate_vehicles(
                app_pool, [f"SYN-RACE-FC-{i:03d}" for i in range(RACE_REPETITIONS)]
            )
            for rep in range(RACE_REPETITIONS):
                where = f"finish/cancel rep {rep}"
                code = f"SYN-RACE-FC-{rep:03d}"
                session_id = await _start_short_session(
                    owner,
                    app_pool,
                    supervisor,
                    clock,
                    scenario_id,
                    code,
                    ticks=9000,
                    limits=RACE_LIMITS,
                    vehicle_id=vehicles[code],
                )
                await _drive_ticks(clock, 8)  # sim 8000: the next tick would finish
                before = await _trace(owner, session_id)
                assert before["runner"]["sim_ms"] == 8000, where
                assert before["runner"]["runner_state"] == "RUNNING", where
                await _wait_until(
                    lambda: clock.pending_sleeps == 1, what=f"{where}: waiting at 8000"
                )

                _, cancel_out = await asyncio.gather(
                    _delayed_advance(rng.uniform(0, 0.004), clock, TICK_INTERVAL),
                    _delayed_control(rng.uniform(0, 0.004), supervisor, session_id, "cancel"),
                )
                await _settle_terminal(owner, supervisor, session_id, where=where)
                after = await _trace(owner, session_id)
                _assert_append_only(before, after, where)
                lifecycle = _lifecycle(_delta(before, after))
                terminal = _terminal_events(after["events"])
                assert len(terminal) == 1, (where, _event_types(terminal))
                assert after["events"][-1]["event_type"] in TERMINAL_EVENTS, where
                assert after["telemetry"] == 1 + after["runner"]["sim_ms"] // 1000, (
                    where,
                    after["telemetry"],
                )
                assert after["runner"]["speed"] == str(SPEED), where

                if cancel_out.kind == "ok":
                    # Serial order [cancel, finishing tick]: cancel won the row.
                    assert cancel_out == Outcome("ok", "CANCELLED"), (where, cancel_out)
                    assert after["runner"]["runner_state"] == "CANCELLED", where
                    assert after["runner"]["stop_reason"] == "CANCELLED", where
                    assert after["runner"]["sim_ms"] == 8000, where
                    assert _event_types(lifecycle) == ["SESSION_CANCELLED"], (
                        where,
                        _event_types(lifecycle),
                    )
                    _assert_event(lifecycle[0], "SESSION_CANCELLED", 8000, {}, where)
                    assert _event_types(terminal) == ["SESSION_CANCELLED"], where
                    assert "SESSION_FINISHED" not in _event_types(after["events"]), where
                    assert after["truth"]["installed_version"] == STARTING_VERSION, where
                else:
                    # Serial order [finishing tick, cancel]: the tick ended the run.
                    assert cancel_out == Outcome(CONFLICT, "FINISHED", ()), (where, cancel_out)
                    assert after["runner"]["runner_state"] == "FINISHED", where
                    assert after["runner"]["stop_reason"] == "COMPLETED", where
                    assert after["runner"]["sim_ms"] == 9000, where
                    assert _event_types(lifecycle) == ["SESSION_FINISHED"], (
                        where,
                        _event_types(lifecycle),
                    )
                    _assert_event(
                        lifecycle[0],
                        "SESSION_FINISHED",
                        9000,
                        {"observed_outcome": "COMPLETED"},
                        where,
                    )
                    assert _event_types(terminal) == ["SESSION_FINISHED"], where
                    assert "SESSION_CANCELLED" not in _event_types(after["events"]), where
                    assert after["truth"]["installed_version"] == TARGET_VERSION, where
                assert _event_types(after["events"]).count("SESSION_CANCELLED") <= 1, where
                assert _event_types(after["events"]).count("SESSION_FINISHED") <= 1, where

    asyncio.run(scenario())


# ---- speed / finish -------------------------------------------------------------------


def test_race_speed_finish_200(control_urls: DatabaseUrls) -> None:
    """A speed change and the finishing tick race at the last simulated second.

    Serial orders of the table:
      [speed 120 -> 30, finish tick] -> SPEED_CHANGED at 8000, then FINISHED at 9000,
                                        speed stays 30, one terminal event.
      [finish tick, speed]           -> FINISHED/COMPLETED, speed 409 (allowed none) and
                                        no SPEED_CHANGED at all.
    If the speed command commits first, its task restart may delay the finishing tick by
    one new interval; the test lets that tick run so the trace stays a valid serial order.
    """

    async def scenario() -> None:
        async with (
            _supervised(control_urls, limits=RACE_LIMITS) as (
                supervisor,
                app_pool,
                _tech,
                clock,
            ),
            connected(control_urls.owner_dsn) as owner,
        ):
            scenario_id = await _scenario_id(owner)
            rng = random.Random(1206)
            vehicles = await _precreate_vehicles(
                app_pool, [f"SYN-RACE-SF-{i:03d}" for i in range(RACE_REPETITIONS)]
            )
            for rep in range(RACE_REPETITIONS):
                where = f"speed/finish rep {rep}"
                code = f"SYN-RACE-SF-{rep:03d}"
                session_id = await _start_short_session(
                    owner,
                    app_pool,
                    supervisor,
                    clock,
                    scenario_id,
                    code,
                    ticks=9000,
                    limits=RACE_LIMITS,
                    vehicle_id=vehicles[code],
                )
                await _drive_ticks(clock, 8)
                before = await _trace(owner, session_id)
                assert before["runner"]["sim_ms"] == 8000, where
                await _wait_until(
                    lambda: clock.pending_sleeps == 1, what=f"{where}: waiting at 8000"
                )

                _, speed_out = await asyncio.gather(
                    _delayed_advance(rng.uniform(0, 0.004), clock, TICK_INTERVAL),
                    _delayed_control(
                        rng.uniform(0, 0.004),
                        supervisor,
                        session_id,
                        "speed",
                        new_speed=30,
                    ),
                )
                row = await _runner_row(owner, session_id)
                if speed_out.kind == "ok":
                    assert speed_out.state == "RUNNING", (where, speed_out)
                    if row["runner_state"] == "RUNNING":
                        # Speed committed first; its new task waits one 30x interval.
                        await _wait_until(
                            lambda: clock.pending_sleeps == 1,
                            what=f"{where}: 30x wait after the speed change",
                        )
                        clock.advance(1.0 / 30 + EPS)
                        await _wait_until_async(
                            lambda sid=session_id: _is_finished(owner, sid),
                            timeout=10.0,
                            what=f"{where}: finish after the speed change",
                        )
                    else:
                        assert row["runner_state"] == "FINISHED", (where, row)
                else:
                    assert speed_out == Outcome(CONFLICT, "FINISHED", ()), (where, speed_out)
                    assert row["runner_state"] == "FINISHED", (where, row)
                await _assert_tasks(supervisor, set(), where)
                after = await _trace(owner, session_id)
                _assert_append_only(before, after, where)
                lifecycle = _lifecycle(_delta(before, after))
                terminal = _terminal_events(after["events"])
                assert after["runner"]["runner_state"] == "FINISHED", where
                assert after["runner"]["stop_reason"] == "COMPLETED", where
                assert after["runner"]["sim_ms"] == 9000, where
                assert after["truth"]["installed_version"] == TARGET_VERSION, where
                assert after["telemetry"] == 10, where
                assert len(terminal) == 1 and terminal[0]["event_type"] == "SESSION_FINISHED", (
                    where,
                    _event_types(terminal),
                )
                assert after["events"][-1]["event_type"] == "SESSION_FINISHED", where
                assert "SESSION_CANCELLED" not in _event_types(after["events"]), where
                assert _event_types(after["events"]).count("SESSION_FINISHED") == 1, where
                assert _event_types(after["events"]).count("SPEED_CHANGED") == (
                    1 if speed_out.kind == "ok" else 0
                ), (where, speed_out, _event_types(after["events"]))

                if speed_out.kind == "ok":
                    # Serial order [speed, finishing tick].
                    assert _event_types(lifecycle) == [
                        "SPEED_CHANGED",
                        "SESSION_FINISHED",
                    ], (where, _event_types(lifecycle))
                    _assert_event(
                        lifecycle[0],
                        "SPEED_CHANGED",
                        8000,
                        {"old_speed": SPEED, "new_speed": 30},
                        where,
                    )
                    _assert_event(
                        lifecycle[1],
                        "SESSION_FINISHED",
                        9000,
                        {"observed_outcome": "COMPLETED"},
                        where,
                    )
                    assert after["runner"]["speed"] == "30", where
                else:
                    # Serial order [finishing tick, speed].
                    assert _event_types(lifecycle) == ["SESSION_FINISHED"], (
                        where,
                        _event_types(lifecycle),
                    )
                    _assert_event(
                        lifecycle[0],
                        "SESSION_FINISHED",
                        9000,
                        {"observed_outcome": "COMPLETED"},
                        where,
                    )
                    assert after["runner"]["speed"] == str(SPEED), where

    asyncio.run(scenario())


async def _is_finished(owner: asyncpg.Connection, session_id: UUID) -> bool:
    row = await _runner_row(owner, session_id)
    return row["runner_state"] == "FINISHED"


# --------------------------------------------------------------------------------------
# SIM-04 versions: the real cancel command before, near and at natural completion
# --------------------------------------------------------------------------------------


async def _technician_visible_version(urls: DatabaseUrls, session_id: UUID) -> str:
    """The vehicle version a technician sees through the technician.vehicles view."""

    async with connected(urls.technician_dsn) as connection:
        value = await connection.fetchval(
            "SELECT v.last_confirmed_version FROM technician.vehicles AS v "
            "JOIN technician.sessions AS s ON s.vehicle_id = v.id WHERE s.id = $1",
            session_id,
        )
    assert value is not None, f"technician view has no vehicle for session {session_id}"
    return str(value)


async def _observed_outcome(owner: asyncpg.Connection, session_id: UUID) -> str:
    value = await owner.fetchval(
        "SELECT observed_outcome FROM observed.session_summaries WHERE session_id = $1",
        session_id,
    )
    assert value is not None
    return str(value)


def test_cancel_versions_mid_run_last_ten_seconds_and_at_completion(
    control_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with (
            _supervised(control_urls, limits=RACE_LIMITS) as (
                supervisor,
                app_pool,
                _tech,
                clock,
            ),
            connected(control_urls.owner_dsn) as owner,
        ):
            scenario_id = await _scenario_id(owner)

            async def cancel_case(code: str, target_sim_ms: int) -> dict[str, Any]:
                session_id = await _start_short_session(
                    owner,
                    app_pool,
                    supervisor,
                    clock,
                    scenario_id,
                    code,
                    ticks=16000,
                    limits=RACE_LIMITS,
                )
                await _drive_to_sim(clock, owner, session_id, target_sim_ms)
                before = await _trace(owner, session_id)
                assert before["runner"]["runner_state"] == "RUNNING"
                assert before["runner"]["sim_ms"] == target_sim_ms
                outcome = await _invoke_command(supervisor, session_id, "cancel")
                assert outcome == Outcome("ok", "CANCELLED"), outcome
                await _assert_tasks(supervisor, set(), f"{code}: cancel")
                after = await _trace(owner, session_id)
                where = f"{code} cancel at sim_ms={target_sim_ms}"
                _assert_append_only(before, after, where)
                assert after["runner"]["runner_state"] == "CANCELLED", where
                assert after["runner"]["stop_reason"] == "CANCELLED", where
                assert after["runner"]["pause_reason"] is None, where
                assert after["runner"]["sim_ms"] == target_sim_ms, where
                full_row = await _runner_row(owner, session_id)
                assert full_row["finished_at"] is not None, where
                delta = _delta(before, after)
                assert _event_types(_lifecycle(delta)) == ["SESSION_CANCELLED"], (
                    where,
                    _event_types(delta),
                )
                _assert_event(_lifecycle(delta)[0], "SESSION_CANCELLED", target_sim_ms, {}, where)
                terminal = _terminal_events(after["events"])
                assert _event_types(terminal) == ["SESSION_CANCELLED"], where
                assert "SESSION_FINISHED" not in _event_types(after["events"]), where
                assert after["truth"]["installed_version"] == STARTING_VERSION, where
                shown = await _technician_visible_version(control_urls, session_id)
                assert shown == STARTING_VERSION, (where, shown)
                assert await _observed_outcome(owner, session_id) in {
                    "PENDING",
                    "UNCONFIRMED",
                }, where
                # No tick may happen after the cancel.
                clock.advance(3 * TICK_INTERVAL)
                await asyncio.sleep(0.005)
                assert await _trace(owner, session_id) == after, (
                    f"{where}: a tick happened after cancel"
                )
                return after

            # 1. In the middle of the run (7 simulated seconds of 16).
            await cancel_case("SYN-VER-MID", 7000)

            # 2. In the last ten seconds before completion: 11 of 16 -> 5 s left.
            remaining = 16000 - 11000
            assert 0 < remaining < 10_000, remaining
            await cancel_case("SYN-VER-LAST", 11000)

            # 3. At the same moment as the final tick, several interleavings.
            rng = random.Random(2026)
            seen: list[str] = []
            for attempt in range(6):
                code = f"SYN-VER-SAME-{attempt}"
                session_id = await _start_short_session(
                    owner,
                    app_pool,
                    supervisor,
                    clock,
                    scenario_id,
                    code,
                    ticks=16000,
                    limits=RACE_LIMITS,
                )
                await _drive_to_sim(clock, owner, session_id, 15000)
                before = await _trace(owner, session_id)
                await _wait_until(
                    lambda: clock.pending_sleeps == 1, what=f"{code}: waiting at 15000"
                )
                if attempt % 2 == 0:
                    advance_delay, cancel_delay = 0.0, rng.uniform(0.0005, 0.002)
                else:
                    advance_delay, cancel_delay = rng.uniform(0.0005, 0.002), 0.0
                where = f"same-moment attempt {attempt}"
                _, cancel_out = await asyncio.gather(
                    _delayed_advance(advance_delay, clock, TICK_INTERVAL),
                    _delayed_control(cancel_delay, supervisor, session_id, "cancel"),
                )
                await _settle_terminal(owner, supervisor, session_id, where=where)
                after = await _trace(owner, session_id)
                _assert_append_only(before, after, where)
                terminal = _terminal_events(after["events"])
                assert len(terminal) == 1, (where, _event_types(terminal))
                assert after["events"][-1]["event_type"] in TERMINAL_EVENTS, where
                assert _event_types(after["events"]).count("SESSION_CANCELLED") <= 1, where
                assert _event_types(after["events"]).count("SESSION_FINISHED") <= 1, where
                truth_version = after["truth"]["installed_version"]
                shown = await _technician_visible_version(control_urls, session_id)

                if cancel_out.kind == "ok":
                    # [cancel, final tick]: the finishing tick is rejected.
                    assert cancel_out == Outcome("ok", "CANCELLED"), (where, cancel_out)
                    assert after["runner"]["runner_state"] == "CANCELLED", where
                    assert after["runner"]["sim_ms"] == 15000, where
                    assert _event_types(terminal) == ["SESSION_CANCELLED"], where
                    assert "SESSION_FINISHED" not in _event_types(after["events"]), where
                    assert truth_version == STARTING_VERSION, (where, truth_version)
                    assert shown == STARTING_VERSION, (where, shown)
                    assert await _observed_outcome(owner, session_id) in {
                        "PENDING",
                        "UNCONFIRMED",
                    }, where
                    seen.append("CANCELLED")
                else:
                    # [final tick, cancel]: natural COMPLETED, cancel is 409.
                    assert cancel_out == Outcome(CONFLICT, "FINISHED", ()), (where, cancel_out)
                    assert after["runner"]["runner_state"] == "FINISHED", where
                    assert after["runner"]["stop_reason"] == "COMPLETED", where
                    assert after["runner"]["sim_ms"] == 16000, where
                    assert _event_types(terminal) == ["SESSION_FINISHED"], where
                    _assert_event(
                        terminal[0],
                        "SESSION_FINISHED",
                        16000,
                        {"observed_outcome": "COMPLETED"},
                        where,
                    )
                    assert "SESSION_CANCELLED" not in _event_types(after["events"]), where
                    assert truth_version == TARGET_VERSION, (where, truth_version)
                    assert shown == TARGET_VERSION, (where, shown)
                    assert await _observed_outcome(owner, session_id) == "COMPLETED", where
                    seen.append("FINISHED")
                # Exactly one right answer: installed truth and shown version agree.
                assert truth_version == shown, (where, truth_version, shown)

            assert set(seen) <= {"CANCELLED", "FINISHED"} and seen, seen

    asyncio.run(scenario())


def test_natural_finish_sets_target_version_in_truth_and_technician_view(
    control_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with (
            _supervised(control_urls, limits=RACE_LIMITS) as (
                supervisor,
                app_pool,
                _tech,
                clock,
            ),
            connected(control_urls.owner_dsn) as owner,
        ):
            scenario_id = await _scenario_id(owner)
            session_id = await _start_short_session(
                owner,
                app_pool,
                supervisor,
                clock,
                scenario_id,
                "SYN-VER-FINISH",
                ticks=16000,
                limits=RACE_LIMITS,
            )
            before = await _trace(owner, session_id)
            assert before["truth"]["installed_version"] == STARTING_VERSION
            await _drive_to_sim(clock, owner, session_id, 15000)
            clock.advance(TICK_INTERVAL + EPS)
            await _wait_until_async(
                lambda: _is_finished(owner, session_id),
                timeout=10.0,
                what="natural 16-tick run to finish",
            )
            await _assert_tasks(supervisor, set(), "after natural finish")

            after = await _trace(owner, session_id)
            assert after["runner"]["runner_state"] == "FINISHED"
            assert after["runner"]["stop_reason"] == "COMPLETED"
            assert after["runner"]["sim_ms"] == 16000
            assert after["truth"]["installed_version"] == TARGET_VERSION
            shown = await _technician_visible_version(control_urls, session_id)
            assert shown == TARGET_VERSION, shown
            assert await _observed_outcome(owner, session_id) == "COMPLETED"
            terminal = _terminal_events(after["events"])
            assert _event_types(terminal) == ["SESSION_FINISHED"], terminal
            assert after["events"][-1]["event_type"] == "SESSION_FINISHED"
            _assert_event(
                terminal[0],
                "SESSION_FINISHED",
                16000,
                {"observed_outcome": "COMPLETED"},
                "natural finish",
            )
            assert "SESSION_CANCELLED" not in _event_types(after["events"])

    asyncio.run(scenario())


# --------------------------------------------------------------------------------------
# Busy pool: all ten application connections held; every command is bounded
# --------------------------------------------------------------------------------------


def _waiting_for_pool_connection(pool: ApplicationPool) -> int:
    """How many callers are queued for a pooled connection right now."""

    queue = getattr(pool.engine.pool._pool, "_queue", None)
    return len(getattr(queue, "_getters", ()))


def test_busy_pool_every_command_times_out_without_loss_or_change(
    control_urls: DatabaseUrls,
) -> None:
    """Hold all ten application connections; every one of the 30 cells must time out.

    The commands cannot take a connection, so each waits for the 5 s command limit and
    raises TimeoutError (the API maps it to 503 DATABASE_UNAVAILABLE).  Afterwards every
    row and every task is unchanged, the ten connections come back, and the retried
    commands perform the exact control state table transition.
    """

    async def scenario() -> None:
        app_pool, tech_pool = _pools(control_urls)
        clock = ManualClock()
        held = contextlib.AsyncExitStack()
        held_open = False
        supervisor: RunnerSupervisor | None = None
        try:
            async with connected(control_urls.admin_dsn) as owner:
                scenario_id = await _scenario_id(owner)
                supervisor, cells = await _build_state_matrix(
                    app_pool, tech_pool, owner, scenario_id, clock, MATRIX_LIMITS
                )
                epoch = supervisor.epoch
                before = {
                    session_id: await _full_state(owner, session_id)
                    for session_id in cells.values()
                }
                expected_running = {
                    session_id for (state, _), session_id in cells.items() if state == "RUNNING"
                }
                await _assert_tasks(supervisor, expected_running, "before holding the pool")
                await _wait_until(
                    lambda: app_pool.engine.pool.checkedout() == 0,
                    what="no checked-out application connection before the hold",
                )

                for _ in range(10):
                    await held.enter_async_context(app_pool.begin())
                held_open = True
                assert app_pool.engine.pool.checkedout() == 10

                order = [(state, command) for state in STATES for command in COMMANDS]

                async def call(state: str, command: str) -> Outcome:
                    return await _invoke_command(
                        supervisor,
                        cells[(state, command)],
                        command,
                        new_speed=OTHER_SPEED[state] if command == "speed" else None,
                    )

                started = time.monotonic()
                results = await asyncio.gather(
                    *(call(state, command) for state, command in order),
                    return_exceptions=True,
                )
                elapsed = time.monotonic() - started

                # Every command was bounded by the 5 s command limit, well inside 10 s,
                # and none of them could reach the database while the pool was held.
                assert elapsed < 10.0, (
                    f"a command waited {elapsed:.2f}s with the pool fully checked out"
                )
                assert elapsed >= 4.5, (
                    f"commands gave up after {elapsed:.2f}s instead of waiting for the limit"
                )
                not_timeouts = [
                    (order[index], result)
                    for index, result in enumerate(results)
                    if not isinstance(result, TimeoutError)
                ]
                assert not not_timeouts, (
                    f"commands answered before the pool came back: {not_timeouts[:5]}"
                )

                # No row and no task changed while the connections were held.
                for state, command in order:
                    session_id = cells[(state, command)]
                    assert await _full_state(owner, session_id) == before[session_id], (
                        f"busy pool changed {state} x {command}"
                    )
                await _assert_tasks(supervisor, expected_running, "while the pool was held")
                assert app_pool.engine.pool.checkedout() == 10, "a held connection was lost"

                # Release all ten; no connection and no task may be lost.
                await held.aclose()
                held_open = False
                await _wait_until(
                    lambda: (
                        app_pool.engine.pool.checkedout() == 0
                        and _waiting_for_pool_connection(app_pool) == 0
                    ),
                    timeout=15.0,
                    what="all ten application connections returned to the pool",
                )
                assert app_pool.engine.pool.size() == 10, (
                    f"pool size after the hold: {app_pool.engine.pool.size()}"
                )
                await _assert_tasks(supervisor, expected_running, "after releasing the pool")

                # Retry the same 30 commands: each now performs its state-table transition.
                for state, command in order:
                    session_id = cells[(state, command)]
                    next_state = await _check_cell(
                        supervisor,
                        owner,
                        session_id,
                        state,
                        command,
                        before[session_id],
                        epoch=epoch,
                    )
                    assert next_state == _cell(state, command).next_state
                    if next_state == "RUNNING":
                        expected_running.add(session_id)
                    else:
                        expected_running.discard(session_id)
                    await _assert_tasks(
                        supervisor,
                        expected_running,
                        f"after retry {state} x {command}",
                    )

                for session_id in list(expected_running):
                    await supervisor.cancel_session(session_id)
                expected_running.clear()
                await _assert_tasks(supervisor, set(), "after cleaning the retried table")
                await _wait_until(
                    lambda: app_pool.engine.pool.checkedout() == 0,
                    what="no connection left after the retried table",
                )
                assert app_pool.engine.pool.size() == 10
                assert supervisor._tasks == {}
        finally:
            if held_open:
                await held.aclose()
            if supervisor is not None:
                await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())


# --------------------------------------------------------------------------------------
# An uncommitted takeover holds the ownership row an old-epoch command has to read
# --------------------------------------------------------------------------------------


def _squash_sql(query: object) -> str:
    return " ".join(str(query).split())


def _is_session_row_select(waiter: dict[str, Any]) -> bool:
    """The session-row SELECT FOR UPDATE of a command's lock and of a tick are the same."""

    query = _squash_sql(waiter["query"])
    return (
        query.startswith("SELECT * FROM runner.runner_states WHERE session_id =")
        and query.endswith("FOR UPDATE")
        and "ORDER BY" not in query
    )


async def _lock_waiting_queries(admin: asyncpg.Connection) -> list[dict[str, Any]]:
    """Every application backend waiting for a lock right now, with the pids blocking it."""

    rows = await admin.fetch(
        "SELECT pid, query, pg_blocking_pids(pid) AS blockers FROM pg_stat_activity "
        "WHERE datname = current_database() AND usename = 'ota_app' "
        "AND state = 'active' AND wait_event_type = 'Lock'"
    )
    return [dict(row) for row in rows]


async def _wait_for_pg_waiter(
    admin: asyncpg.Connection,
    classify: Callable[[dict[str, Any]], Any],
    *,
    what: str,
    timeout: float = 8.0,
) -> tuple[Any, dict[str, Any]]:
    """Poll pg_stat_activity until a waiting application backend satisfies ``classify``."""

    deadline = time.monotonic() + timeout
    last: list[dict[str, Any]] = []
    while True:
        last = await _lock_waiting_queries(admin)
        for waiter in last:
            verdict = classify(waiter)
            if verdict:
                return verdict, waiter
        if time.monotonic() > deadline:
            raise AssertionError(
                f"timed out after {timeout}s waiting for {what}; lock waiters: {last}"
            )
        await asyncio.sleep(0.005)


async def _sim_ms_at_least(
    connection: asyncpg.Connection, session_id: UUID, threshold: int
) -> bool:
    sim_ms = await connection.fetchval(
        "SELECT sim_ms FROM runner.runner_states WHERE session_id = $1", session_id
    )
    return sim_ms is not None and int(sim_ms) >= threshold


async def _async_control_request(
    client: httpx.AsyncClient,
    session_id: UUID,
    command: str,
    *,
    speed: int | str | None = None,
) -> httpx.Response:
    if command == "speed":
        return await client.patch(f"/sessions/{session_id}/speed", json={"speed": speed})
    return await client.post(f"/sessions/{session_id}/{command}")


@pytest.mark.parametrize(
    ("command", "new_speed"),
    [("pause", None), ("cancel", None), ("speed", 30)],
    ids=["pause", "cancel", "speed"],
)
def test_an_old_epoch_command_waits_for_an_uncommitted_takeover_and_answers_503(
    control_urls: DatabaseUrls,
    tmp_path: Path,
    command: str,
    new_speed: int | None,
) -> None:
    """A whole takeover holds the ownership row before it commits the raised epoch.

    The old-epoch pause, cancel or speed may not read the old epoch and go on: it waits
    for the ownership row, the takeover commits, and the command answers 503 without
    changing anything beyond the takeover's own restart pause.
    """

    async def scenario(session_id: UUID) -> None:
        takeover_pool = ApplicationPool(control_urls.app.render_as_string(hide_password=False))
        async_client = httpx.AsyncClient(base_url=server.api_url, timeout=30.0)
        admin: asyncpg.Connection | None = None
        owner: asyncpg.Connection | None = None
        takeover_task: asyncio.Task[int] | None = None
        command_task: asyncio.Task[httpx.Response] | None = None
        blocker_held = False
        try:
            admin = await asyncpg.connect(control_urls.admin_dsn)
            owner = await asyncpg.connect(control_urls.owner_dsn)
            # Warm the HTTP connection and the takeover pool before the timed window.
            warm = await async_client.get(f"/sessions/{session_id}")
            assert warm.status_code == 200, warm.text[:300]
            async with takeover_pool.connect() as connection:
                await connection.execute(text("SELECT 1"))
            old_epoch = int(await owner.fetchval("SELECT epoch FROM runner.runner_ownership"))

            # Take the row right after a tick commits, so the next tick is a full second
            # away.  A tick that did start would only block on the same held row.
            await _wait_until_async(
                lambda: _sim_ms_at_least(owner, session_id, 1000),
                timeout=10.0,
                what="the RUNNING session to advance one tick",
            )
            tick_observed = time.monotonic()
            await owner.execute("BEGIN")
            await owner.fetchrow(
                "SELECT runner_state FROM runner.runner_states WHERE session_id = $1 FOR UPDATE",
                session_id,
            )
            blocker_held = True
            blocker_pid = int(await owner.fetchval("SELECT pg_backend_pid()"))
            assert (await _runner_row(owner, session_id))["runner_state"] == "RUNNING"

            takeover_task = asyncio.create_task(
                take_over(takeover_pool, RestartReason.BACKEND_RESTART, limits=Limits())
            )
            _, takeover_waiter = await _wait_for_pg_waiter(
                admin,
                lambda waiter: (
                    blocker_pid in waiter["blockers"]
                    and "ORDER BY session_id FOR UPDATE" in _squash_sql(waiter["query"])
                ),
                what="the takeover to block on the held session row",
            )
            takeover_pid = int(takeover_waiter["pid"])
            assert not takeover_task.done(), "the takeover committed while the row was locked"
            assert (
                int(await admin.fetchval("SELECT epoch FROM runner.runner_ownership")) == old_epoch
            ), "the blocked takeover has already committed the raised epoch"
            baseline_row_pids = {
                int(waiter["pid"])
                for waiter in await _lock_waiting_queries(admin)
                if _is_session_row_select(waiter)
            }

            started = time.monotonic()
            command_task = asyncio.create_task(
                _async_control_request(async_client, session_id, command, speed=new_speed)
            )
            deadline = started + 4.0
            waited_on = ""
            command_waiter: dict[str, Any] | None = None
            waiters: list[dict[str, Any]] = []
            while command_waiter is None:
                waiters = await _lock_waiting_queries(admin)
                for waiter in waiters:
                    if "FROM runner.runner_ownership FOR SHARE" in _squash_sql(
                        waiter["query"]
                    ) and takeover_pid in set(waiter["blockers"]):
                        waited_on, command_waiter = "the ownership row", waiter
                        break
                if command_waiter is None:
                    row_waiters = [waiter for waiter in waiters if _is_session_row_select(waiter)]
                    new_row_waiters = [
                        waiter
                        for waiter in row_waiters
                        if int(waiter["pid"]) not in baseline_row_pids
                    ]
                    # Without the ownership row's FOR SHARE the command reads the old
                    # epoch and waits on the session row instead.  A tick of the same
                    # session can queue on that row too (the SELECT is the same), so
                    # accept a single new waiter only in the moment before the next
                    # tick can be due.  Otherwise two row waiters (one tick and the
                    # command), or a tick already waiting before the command, prove
                    # that the command has reached the lock.
                    tick_may_be_due = time.monotonic() - tick_observed >= 0.25
                    if new_row_waiters and (
                        not tick_may_be_due or baseline_row_pids or len(row_waiters) >= 2
                    ):
                        waited_on = "the session row"
                        command_waiter = new_row_waiters[0]
                if command_waiter is not None:
                    break
                if time.monotonic() > deadline:
                    raise AssertionError(
                        f"timed out after 4s waiting for the old-epoch {command} to wait for "
                        f"a lock; lock waiters: {waiters}"
                    )
                await asyncio.sleep(0.005)
            assert not command_task.done(), (
                f"the old-epoch {command} answered before the takeover committed"
            )
            assert command_waiter["pid"] != takeover_pid

            # Read the frozen state from inside the blocker transaction, then let the
            # takeover commit while the old command is still waiting.
            before = await _full_state(owner, session_id)
            assert before["runner"][0]["runner_state"] == "RUNNING", before["runner"]
            await owner.execute("ROLLBACK")
            blocker_held = False
            takeover_epoch = await asyncio.wait_for(takeover_task, timeout=10.0)
            response = await asyncio.wait_for(command_task, timeout=15.0)
            assert takeover_epoch == old_epoch + 1, (
                f"takeover epoch {takeover_epoch} is not old epoch {old_epoch} + 1"
            )
            assert response.status_code == 503, (
                f"the old-epoch {command} waited on {waited_on} and then answered "
                f"{response.status_code}: {response.text[:300]}"
            )
            assert_error(response, 503, "DATABASE_UNAVAILABLE")
            assert waited_on == "the ownership row", (
                f"the old-epoch {command} answered 503 after waiting on {waited_on}"
            )

            after = await _full_state(owner, session_id)
            before_runner = before["runner"][0]
            after_runner = after["runner"][0]
            assert after_runner["runner_state"] == "RESTART_PAUSED", after_runner
            assert after_runner["pause_reason"] == "BACKEND_RESTART", after_runner
            assert after_runner["owner_epoch"] == old_epoch + 1, after_runner
            assert after_runner["last_event_id"] == before_runner["last_event_id"] + 1, after_runner
            assert set(_changed_fields(before_runner, after_runner)) == {
                "runner_state",
                "pause_reason",
                "owner_epoch",
                "last_event_id",
                "last_public_id",
            }, _changed_fields(before_runner, after_runner)
            assert after_runner["sim_ms"] == before_runner["sim_ms"], after_runner
            assert after_runner["speed"] == before_runner["speed"], after_runner
            assert after_runner["started_at"] == before_runner["started_at"], after_runner
            assert after_runner["finished_at"] is None, after_runner
            assert after_runner["stop_reason"] is None, after_runner

            assert after["events"][: len(before["events"])] == before["events"], (
                "the takeover or the old command rewrote the event history"
            )
            _assert_contiguous_ids(
                [event["event_id"] for event in after["events"]], context=command
            )
            delta = after["events"][len(before["events"]) :]
            assert _event_types(delta) == ["RESTART_PAUSED"], _event_types(delta)
            restart_event = delta[0]
            assert restart_event["sim_ms"] == before_runner["sim_ms"], restart_event
            assert restart_event["payload"] == {
                "reason": "BACKEND_RESTART",
                "previous_state": "RUNNING",
            }, restart_event["payload"]
            assert restart_event["visibility"] == "ADMIN", restart_event
            assert restart_event["schema_version"] == 1, restart_event
            assert restart_event["recorded_at"] is not None, restart_event
            forbidden_events = {"SESSION_PAUSED", "SESSION_CANCELLED", "SPEED_CHANGED"}
            assert forbidden_events.isdisjoint(_event_types(after["events"])), (
                f"the old-epoch {command} wrote an event: {_event_types(after['events'])}"
            )
            for table in (
                "checkpoint",
                "telemetry",
                "findings",
                "transitions",
                "summary",
                "truth",
                "config",
                "session",
                "vehicle",
            ):
                assert after[table] == before[table], (
                    f"the takeover or old-epoch {command} changed {table}"
                )
        finally:
            if blocker_held and owner is not None:
                with contextlib.suppress(Exception):
                    await owner.execute("ROLLBACK")
            for task in (command_task, takeover_task):
                if task is not None and not task.done():
                    task.cancel()
            for task in (command_task, takeover_task):
                if task is not None:
                    with contextlib.suppress(BaseException):
                        await task
            await async_client.aclose()
            await takeover_pool.dispose()
            if owner is not None:
                await owner.close()
            if admin is not None:
                await admin.close()

    server = support.start_api_server(control_urls, tmp_path / f"takeover-wait-{command}.log")
    try:
        with httpx.Client(base_url=server.api_url, timeout=30.0) as client:
            session_id = UUID(_api_start_running(client, speed=1))
            asyncio.run(scenario(session_id))
    finally:
        server.stop()


# --------------------------------------------------------------------------------------
# Control locks: unknown ids and ended sessions leave nothing behind, a waiter keeps its lock
# --------------------------------------------------------------------------------------


def _control_lock_waiters(lock: asyncio.Lock | None) -> list[Any]:
    """The futures queued on one asyncio lock; empty while nobody waits."""

    return list(getattr(lock, "_waiters", None) or ())


def test_control_locks_leave_nothing_behind_for_unknown_session_ids(
    control_urls: DatabaseUrls,
) -> None:
    """A thousand unknown ids through every command path leave no control-lock entry."""

    async def scenario() -> None:
        app_pool, tech_pool = _pools(control_urls)
        supervisor: RunnerSupervisor | None = None
        try:
            supervisor = RunnerSupervisor(
                app_pool, tech_pool, limits=MATRIX_LIMITS, clock=ManualClock()
            )
            await supervisor.start()
            await _ready(supervisor)

            commands = ("start", "pause", "resume", "cancel", "speed")
            unknown_ids = [uuid.uuid4() for _ in range(1000)]
            for index, session_id in enumerate(unknown_ids):
                command = commands[index % len(commands)]
                with pytest.raises(SessionNotFound):
                    await _invoke_command(
                        supervisor,
                        session_id,
                        command,
                        new_speed=30 if command == "speed" else None,
                    )
                assert len(supervisor._control_locks) == 0, (
                    f"a control lock survived the failed {command} of unknown id {session_id}"
                )
            assert all(session_id not in supervisor._control_locks for session_id in unknown_ids)
            assert len(supervisor._control_locks) == 0
        finally:
            if supervisor is not None:
                await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())


def test_control_locks_leave_nothing_behind_after_sessions_end(
    control_urls: DatabaseUrls,
) -> None:
    """A cancelled run and a naturally finished run leave no entry for their session."""

    async def scenario() -> None:
        app_pool, tech_pool = _pools(control_urls)
        clock = ManualClock()
        supervisor: RunnerSupervisor | None = None
        try:
            supervisor = RunnerSupervisor(app_pool, tech_pool, limits=MATRIX_LIMITS, clock=clock)
            await supervisor.start()
            await _ready(supervisor)
            async with connected(control_urls.owner_dsn) as owner:
                scenario_id = await _scenario_id(owner)

                cancelled = await _new_session(
                    app_pool,
                    scenario_id,
                    "SYN-LOCK-CANCELLED",
                    speed=SPEED,
                    limits=MATRIX_LIMITS,
                )
                await supervisor.start_session(cancelled)
                await _wait_until(
                    lambda: clock.pending_sleeps == 1, what="the cancelled candidate sleeping"
                )
                # The start already returned: its lock was not kept for the idle session.
                assert len(supervisor._control_locks) == 0
                assert (await _runner_row(owner, cancelled))["runner_state"] == "RUNNING"
                await supervisor.cancel_session(cancelled)
                assert cancelled not in supervisor._control_locks
                assert len(supervisor._control_locks) == 0, (
                    f"the cancelled session left control locks: {list(supervisor._control_locks)}"
                )
                assert (await _runner_row(owner, cancelled))["runner_state"] == "CANCELLED"

                finished = await _new_session(
                    app_pool,
                    scenario_id,
                    "SYN-LOCK-FINISHED",
                    speed="instant",
                    limits=MATRIX_LIMITS,
                )
                await _shorten_config(owner, finished, 9000)
                await supervisor.start_session(finished)
                assert len(supervisor._control_locks) == 0
                await _wait_until_async(
                    lambda: _all_in_state(owner, [finished], "FINISHED"),
                    timeout=30.0,
                    what="the session to finish naturally",
                )
                await _assert_tasks(supervisor, set(), what="after the natural finish")
                assert finished not in supervisor._control_locks
                assert len(supervisor._control_locks) == 0, (
                    f"the finished session left control locks: {list(supervisor._control_locks)}"
                )
                assert (await _runner_row(owner, finished))["runner_state"] == "FINISHED"
        finally:
            if supervisor is not None:
                await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())


def test_a_waited_for_control_lock_is_kept_until_both_commands_finish(
    control_urls: DatabaseUrls,
) -> None:
    """A second command queued on the lock keeps it alive while the first waits in the DB."""

    async def scenario() -> None:
        app_pool, tech_pool = _pools(control_urls)
        clock = ManualClock()
        supervisor: RunnerSupervisor | None = None
        pause_task: asyncio.Task[Any] | None = None
        cancel_task: asyncio.Task[Any] | None = None
        try:
            supervisor = RunnerSupervisor(app_pool, tech_pool, limits=MATRIX_LIMITS, clock=clock)
            await supervisor.start()
            await _ready(supervisor)
            async with (
                connected(control_urls.owner_dsn) as owner,
                connected(control_urls.admin_dsn) as admin,
            ):
                scenario_id = await _scenario_id(owner)
                session_id = await _new_session(
                    app_pool,
                    scenario_id,
                    "SYN-LOCK-WAITED",
                    speed=SPEED,
                    limits=MATRIX_LIMITS,
                )
                await supervisor.start_session(session_id)
                await _wait_until(lambda: clock.pending_sleeps == 1, what="the candidate sleeping")
                before = await _full_state(owner, session_id)

                await owner.execute("BEGIN")
                await owner.fetchrow(
                    "SELECT session_id FROM runner.runner_states WHERE session_id = $1 FOR UPDATE",
                    session_id,
                )
                blocker_pid = int(await owner.fetchval("SELECT pg_backend_pid()"))

                pause_task = asyncio.create_task(supervisor.pause_session(session_id))
                await _wait_until(
                    lambda: (
                        session_id in supervisor._control_locks
                        and supervisor._control_locks[session_id].locked()
                    ),
                    timeout=5.0,
                    what="the pause to hold the control lock",
                )
                lock = supervisor._control_locks[session_id]
                _, pause_waiter = await _wait_for_pg_waiter(
                    admin,
                    lambda waiter: (
                        blocker_pid in waiter["blockers"]
                        and _squash_sql(waiter["query"]).startswith(
                            "SELECT * FROM runner.runner_states WHERE session_id ="
                        )
                    ),
                    what="the pause to block on the held session row",
                    timeout=4.0,
                )
                assert not pause_task.done()

                cancel_task = asyncio.create_task(supervisor.cancel_session(session_id))
                await _wait_until(
                    lambda: (
                        len(_control_lock_waiters(supervisor._control_locks.get(session_id))) == 1
                        and not cancel_task.done()
                    ),
                    timeout=5.0,
                    what="the cancel to wait on the same control lock",
                )
                # Force a collection: only real references may keep the entry alive.
                gc.collect()
                held = supervisor._control_locks.get(session_id)
                assert held is lock, "the waited-for control lock was removed or replaced"
                assert held.locked(), "the control lock is not held while pause waits in the DB"
                waiters = _control_lock_waiters(held)
                assert len(waiters) == 1 and not waiters[0].done(), waiters
                assert len(supervisor._control_locks) == 1, list(supervisor._control_locks)
                assert not pause_task.done() and not cancel_task.done()
                # The waiter has not touched the database: only pause waits on the row.
                waiting = await _lock_waiting_queries(admin)
                assert [int(waiter["pid"]) for waiter in waiting] == [int(pause_waiter["pid"])], (
                    waiting
                )
                # These are the test's own strong references; the map is weak, so drop
                # them before judging whether the finished commands left an entry behind.
                del lock, held, waiters

                await owner.execute("ROLLBACK")
                paused = await asyncio.wait_for(pause_task, timeout=10.0)
                cancelled = await asyncio.wait_for(cancel_task, timeout=10.0)
                assert paused.state is RunnerStatus.OPERATOR_PAUSED, paused
                assert cancelled.state is RunnerStatus.CANCELLED, cancelled

                after = await _full_state(owner, session_id)
                assert after["runner"][0]["runner_state"] == "CANCELLED", after["runner"]
                assert after["runner"][0]["stop_reason"] == "CANCELLED", after["runner"]
                delta = after["events"][len(before["events"]) :]
                assert _event_types(delta) == ["SESSION_PAUSED", "SESSION_CANCELLED"], _event_types(
                    delta
                )
                await _assert_tasks(supervisor, set(), what="after both commands finished")
                assert session_id not in supervisor._control_locks
                assert len(supervisor._control_locks) == 0, list(supervisor._control_locks)
        finally:
            pending = [
                task for task in (pause_task, cancel_task) if task is not None and not task.done()
            ]
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if supervisor is not None:
                await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())
