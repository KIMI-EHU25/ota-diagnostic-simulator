"""Process-level runner recovery: ``SIGKILL`` of the API server and a PostgreSQL crash.

Two tests run the real ``uvicorn ota_sim.api.app:app`` subprocess against the temporary
PostgreSQL server supplied by ``scripts/test-db.sh``, on a derived disposable database so
that a running session server of another test cannot hold the same ownership lock.

``test_twenty_sigkills_of_the_real_server_recover_four_running_sessions`` creates four
sessions in four scenarios, starts them, and then kills the server with ``SIGKILL``
twenty times: once immediately after the start requests are issued, eight times while a
new server process is still starting, and eleven times after the sessions advanced to
different simulated seconds. After every kill the next server takes ownership, the test
resumes the sessions and lets them finish.

``test_postgres_immediate_stop_pauses_running_sessions_then_resumes_to_the_reference``
stops the temporary PostgreSQL server with ``pg_ctl -m immediate`` while four sessions
are running, checks that the API process stays alive with readiness 503, starts the
server again on the same data directory, port and socket, and checks that the supervisor
recovers the lock on its own, pauses every running session with ``DATABASE_LOST`` once at
its unchanged second, does not resume anything by itself, and finishes the sessions
after an explicit resume.

Both crashed runs are compared with an uninterrupted run of the same four configurations
(same vehicles, scenarios, seeds, adopted versions and speed) by value.  The comparison
normalizes exactly the following, nothing else:

* Identifiers that are random per run are removed or replaced: finding ``id``, session
  UUIDs, vehicle UUIDs, and the ``vehicle_id`` inside the ``SESSION_CREATED`` event are
  replaced by the session's synthetic vehicle code.  ``occurrence_id`` is deterministic
  and is compared as stored.
* Wall-clock columns are excluded: ``observed.vehicles.created_at``,
  ``runner.update_sessions.created_at``, ``runner.runner_states.started_at`` and
  ``finished_at``, and ``runner.session_events.recorded_at``.
* ``runner.runner_states.owner_epoch`` and ``runner.runner_ownership.epoch`` are not
  compared: each takeover raises the epoch.
* ``runner.runner_states.last_event_id``, ``private.session_checkpoints.last_event_id``
  and ``runner.session_events.event_id`` are excluded from the value comparison because
  every successful resume inserts one administrative event.  They are checked
  structurally instead: event ids run ``1..last_event_id`` without a gap or repeat,
  ``last_event_id`` is the highest event id and the event count, the checkpoint stores
  the same cursor, the last event is the end event, and ``private.state_transitions``
  rows point at the matching ``STAGE_CHANGED`` event by id.
* ``RESTART_PAUSED`` and its immediately following ``SESSION_RESUMED`` are removed after
  they are validated as one adjacent pair at the same simulated second (reason
  ``BACKEND_RESTART`` after a killed process, ``DATABASE_LOST`` after the database crash,
  resume speed equal to the speed chosen at creation).  Everything that remains must be
  equal to the uninterrupted event sequence, including the single ``SESSION_CREATED``,
  the single ``SESSION_STARTED`` and the single ``SESSION_FINISHED`` event.

JSONB columns are decoded before comparison, so object key order is irrelevant.  The
random seeds are constants in this file and are also asserted against the stored
``private.simulation_configs.seed``.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import pathlib
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator, Sequence
from typing import Any

import asyncpg
import httpx
import pytest

from ota_sim import ENGINE_VERSION

from . import support
from .support import DatabaseUrls, connected

pytestmark = [pytest.mark.integration, pytest.mark.runner_process]

SPEED = 120
CASES: tuple[str, ...] = ("healthy", "actual_stall", "stale_display", "missing_telemetry")
SEEDS = {
    "healthy": 11_001,
    "actual_stall": 11_002,
    "stale_display": 11_003,
    "missing_telemetry": 11_004,
}
VEHICLE_CODES = {
    "healthy": "SYN-PROC-HEALTHY",
    "actual_stall": "SYN-PROC-ACTUALSTALL",
    "stale_display": "SYN-PROC-STALEDISPLAY",
    "missing_telemetry": "SYN-PROC-MISSINGTELEMETRY",
}
STARTING_VERSION = "SYN-1.4.0"
TARGET_VERSION = "SYN-1.5.0"

KILL_COUNT = 20
# Eight kills land in the startup window of a new server process.  The measured time
# from spawn to "Application startup complete" is at least 0.7 s; every delay is shorter
# and the test asserts the log does not contain that line.
STARTUP_KILL_DELAYS: tuple[float, ...] = (0.05, 0.18, 0.32, 0.44, 0.50, 0.12, 0.26, 0.38)
# Eleven further kills land after the sessions advanced to these simulated milliseconds.
# ``actual_stall`` ends at 740_000, so the last threshold keeps all four running.
PROGRESS_THRESHOLDS: tuple[int, ...] = (
    20_000,
    60_000,
    110_000,
    160_000,
    220_000,
    280_000,
    340_000,
    410_000,
    480_000,
    560_000,
    690_000,
)
CRASH_AT_MS = 240_000

TELEMETRY_COLUMNS = (
    "source_sequence",
    "source_sim_ms",
    "delivered_sim_ms",
    "heartbeat",
    "terminal_report",
    "reported_stage",
    "retained_bytes",
    "package_size_bytes",
    "displayed_progress_pct",
    "throughput_mbps",
    "connected",
    "retries",
    "latency_ms",
    "storage_available_bytes",
    "reported_version",
    "target_version",
    "failure_code",
)
FINDING_COLUMNS = (
    "occurrence_id",
    "code",
    "scope",
    "classification",
    "severity",
    "evidence_grade",
    "status",
    "status_reason",
    "first_seen_sim_ms",
    "detected_sim_ms",
    "last_seen_sim_ms",
    "resolved_sim_ms",
    "resolution",
    "sample_refs",
    "compared_values",
    "threshold",
    "suggested_next_check",
    "uncertainty",
    "evidence_history",
)
FINDING_JSON_COLUMNS = frozenset({"sample_refs", "compared_values", "evidence_history"})
CHECKPOINT_JSON_COLUMNS = ("sim_state", "rng_state", "delivery_state", "rule_memory")


# --------------------------------------------------------------------------------------
# Small utilities
# --------------------------------------------------------------------------------------


def _json_value(value: Any) -> Any:
    """Decode a JSONB value returned as text by asyncpg (already decoded values pass)."""

    if isinstance(value, (str, bytes, bytearray)):
        return json.loads(value)
    return value


def _case_for_session(specs: Sequence[SessionSpec], session_id: str) -> str:
    for spec in specs:
        if spec.session_id == session_id:
            return spec.case
    raise AssertionError(f"unexpected session id {session_id}")


def _short(value: Any, limit: int = 420) -> str:
    text = repr(value)
    return text if len(text) <= limit else text[:limit] + "…"


def _differences(left: Any, right: Any, path: str = "snapshot", limit: int = 4) -> list[str]:
    """Return at most ``limit`` human-readable differences between two JSON-like values."""

    if left == right:
        return []
    if isinstance(left, dict) and isinstance(right, dict):
        if set(left) != set(right):
            return [
                f"{path}: keys differ, actual-only={sorted(set(left) - set(right))}, "
                f"expected-only={sorted(set(right) - set(left))}"
            ]
        found: list[str] = []
        for key in left:
            found.extend(_differences(left[key], right[key], f"{path}.{key}", limit - len(found)))
            if len(found) >= limit:
                break
        return found
    if isinstance(left, list) and isinstance(right, list):
        if len(left) != len(right):
            return [f"{path}: length {len(left)} != expected {len(right)}"]
        found = []
        for index, (actual_item, expected_item) in enumerate(zip(left, right, strict=True)):
            found.extend(
                _differences(actual_item, expected_item, f"{path}[{index}]", limit - len(found))
            )
            if len(found) >= limit:
                break
        return found
    return [f"{path}: actual={_short(left)} expected={_short(right)}"]


def _assert_semantics_equal(actual: dict[str, Any], expected: dict[str, Any]) -> None:
    differences = _differences(actual, expected)
    assert not differences, "the recovered run differs from the uninterrupted reference:\n" + (
        "\n".join(differences)
    )


# --------------------------------------------------------------------------------------
# Session setup, snapshots and event normalization
# --------------------------------------------------------------------------------------


@dataclasses.dataclass
class SessionSpec:
    case: str
    seed: int
    vehicle_code: str
    session_id: str | None = None


@dataclasses.dataclass(frozen=True)
class Reference:
    snapshot: dict[str, Any]
    seeds: dict[str, int]
    cases: tuple[str, ...]


def _create_sessions(server: support.ApiServer) -> list[SessionSpec]:
    """Create the four vehicles and CREATED sessions through the public API."""

    specs = [
        SessionSpec(case=case, seed=SEEDS[case], vehicle_code=VEHICLE_CODES[case]) for case in CASES
    ]
    with httpx.Client(base_url=server.api_url, timeout=30.0) as client:
        scenario_ids = {case: support.scenario_id_by_slug(client, case) for case in CASES}
        for spec in specs:
            vehicle = support.create_vehicle(
                client, code=spec.vehicle_code, version=STARTING_VERSION
            )
            session = support.create_session(
                client,
                vehicle["id"],
                scenario_ids[spec.case],
                target_version=TARGET_VERSION,
                seed=spec.seed,
                speed=SPEED,
            )
            assert session["runner_state"] == "CREATED", session
            assert session["sim_ms"] == 0, session
            assert session["speed"] == SPEED, session
            assert session["target_version"] == TARGET_VERSION, session
            spec.session_id = str(session["id"])
    return specs


async def _read_runner_rows(
    db: asyncpg.Connection, specs: Sequence[SessionSpec]
) -> dict[str, dict[str, Any]]:
    rows = await db.fetch(
        "SELECT session_id, runner_state, pause_reason, stop_reason, speed, sim_ms, "
        "last_event_id, last_public_id, owner_epoch FROM runner.runner_states"
    )
    by_case: dict[str, dict[str, Any]] = {}
    for row in rows:
        case = _case_for_session(specs, str(row["session_id"]))
        by_case[case] = {
            "runner_state": row["runner_state"],
            "pause_reason": row["pause_reason"],
            "stop_reason": row["stop_reason"],
            "speed": row["speed"],
            "sim_ms": int(row["sim_ms"]),
            "last_event_id": int(row["last_event_id"]),
            "last_public_id": int(row["last_public_id"]),
            "owner_epoch": int(row["owner_epoch"]),
        }
    assert set(by_case) == set(CASES), f"unexpected session rows: {sorted(by_case)}"
    return by_case


async def _ownership_epoch(db: asyncpg.Connection) -> int:
    value = await db.fetchval("SELECT epoch FROM runner.runner_ownership")
    assert value is not None, "the ownership row is missing"
    return int(value)


async def _read_snapshot(db: asyncpg.Connection, specs: Sequence[SessionSpec]) -> dict[str, Any]:
    """Read every semantic table and validate the event/cursor invariants.

    The returned mapping contains only values that must be equal between a crashed and
    an uninterrupted run.  Random ids, wall times, epochs and event ids are either
    normalized or checked by the assertions below instead of being compared.
    """

    sid_by_case = {spec.case: spec.session_id for spec in specs}
    for case in CASES:
        assert sid_by_case[case] is not None, f"session for {case} was not created"

    vehicles = [
        [str(row["synthetic_code"]), str(row["profile"]), str(row["last_confirmed_version"])]
        for row in await db.fetch(
            "SELECT synthetic_code, profile, last_confirmed_version FROM observed.vehicles "
            "ORDER BY synthetic_code"
        )
    ]

    sessions: dict[str, dict[str, Any]] = {}
    for row in await db.fetch(
        "SELECT s.id, v.synthetic_code, s.starting_version, s.target_version, s.policy_hash, "
        "s.engine_version FROM runner.update_sessions AS s "
        "JOIN observed.vehicles AS v ON v.id = s.vehicle_id"
    ):
        case = _case_for_session(specs, str(row["id"]))
        assert row["synthetic_code"] == VEHICLE_CODES[case], row
        sessions[case] = {
            "starting_version": str(row["starting_version"]),
            "target_version": str(row["target_version"]),
            "policy_hash": str(row["policy_hash"]),
            "engine_version": str(row["engine_version"]),
        }
    assert set(sessions) == set(CASES), f"unexpected sessions: {sorted(sessions)}"

    runner_rows = await _read_runner_rows(db, specs)
    runner = {
        case: {
            "runner_state": row["runner_state"],
            "pause_reason": row["pause_reason"],
            "stop_reason": row["stop_reason"],
            "speed": row["speed"],
            "sim_ms": row["sim_ms"],
        }
        for case, row in runner_rows.items()
    }
    last_event_by_case = {case: row["last_event_id"] for case, row in runner_rows.items()}

    summaries: dict[str, dict[str, Any]] = {}
    for row in await db.fetch(
        "SELECT session_id, observed_outcome, duplicate_count, late_count "
        "FROM observed.session_summaries"
    ):
        case = _case_for_session(specs, str(row["session_id"]))
        summaries[case] = {
            "observed_outcome": row["observed_outcome"],
            "duplicate_count": int(row["duplicate_count"]),
            "late_count": int(row["late_count"]),
        }
    assert set(summaries) == set(CASES)

    telemetry: dict[str, list[dict[str, Any]]] = {case: [] for case in CASES}
    for row in await db.fetch(
        "SELECT * FROM observed.telemetry_samples ORDER BY session_id, source_sequence"
    ):
        case = _case_for_session(specs, str(row["session_id"]))
        record = dict(row)
        record.pop("session_id")
        telemetry[case].append({column: record[column] for column in TELEMETRY_COLUMNS})
    assert all(telemetry.values()), "no telemetry was stored"

    findings: dict[str, list[dict[str, Any]]] = {case: [] for case in CASES}
    for row in await db.fetch(
        "SELECT * FROM observed.findings ORDER BY session_id, code, occurrence_id"
    ):
        case = _case_for_session(specs, str(row["session_id"]))
        record = dict(row)
        record.pop("id")
        record.pop("session_id")
        findings[case].append(
            {
                column: _json_value(record[column])
                if column in FINDING_JSON_COLUMNS
                else record[column]
                for column in FINDING_COLUMNS
            }
        )

    events: dict[str, list[dict[str, Any]]] = {case: [] for case in CASES}
    by_id: dict[str, dict[int, dict[str, Any]]] = {case: {} for case in CASES}
    for row in await db.fetch(
        "SELECT session_id, event_id, sim_ms, event_type, visibility, schema_version, payload "
        "FROM runner.session_events ORDER BY session_id, event_id"
    ):
        case = _case_for_session(specs, str(row["session_id"]))
        event = {
            "event_id": int(row["event_id"]),
            "sim_ms": int(row["sim_ms"]),
            "event_type": row["event_type"],
            "visibility": row["visibility"],
            "schema_version": int(row["schema_version"]),
            "payload": _json_value(row["payload"]),
        }
        by_id[case][event["event_id"]] = event
        events[case].append(event)

    normalized_events: dict[str, list[dict[str, Any]]] = {}
    for case in CASES:
        case_events = events[case]
        ids = [event["event_id"] for event in case_events]
        assert ids == list(range(1, len(case_events) + 1)), (
            f"{case}: event ids are not 1..N without a gap or repeat: {ids[:10]}..{ids[-5:]}"
        )
        assert len(case_events) == last_event_by_case[case], (
            f"{case}: {len(case_events)} events but last_event_id is {last_event_by_case[case]}"
        )
        normalized: list[dict[str, Any]] = []
        for event in case_events:
            payload = event["payload"]
            if event["event_type"] == "SESSION_CREATED":
                # The vehicle UUID is random per run; the synthetic code is stable.
                payload = dict(payload)
                payload["vehicle_id"] = VEHICLE_CODES[case]
            normalized.append(
                {
                    "sim_ms": event["sim_ms"],
                    "event_type": event["event_type"],
                    "visibility": event["visibility"],
                    "schema_version": event["schema_version"],
                    "payload": payload,
                }
            )
        normalized_events[case] = normalized

    checkpoints: dict[str, dict[str, Any]] = {}
    for row in await db.fetch(
        "SELECT session_id, sim_ms, last_event_id, last_source_sequence, "
        "state_schema_version, sim_state, rng_state, delivery_state, rule_memory "
        "FROM private.session_checkpoints"
    ):
        case = _case_for_session(specs, str(row["session_id"]))
        assert int(row["sim_ms"]) == runner_rows[case]["sim_ms"], (
            f"{case}: checkpoint sim_ms {row['sim_ms']} != runner state "
            f"{runner_rows[case]['sim_ms']}"
        )
        assert int(row["last_event_id"]) == last_event_by_case[case], (
            f"{case}: checkpoint last_event_id {row['last_event_id']} != runner state "
            f"{last_event_by_case[case]}"
        )
        checkpoints[case] = {
            "sim_ms": int(row["sim_ms"]),
            "last_source_sequence": int(row["last_source_sequence"]),
            "state_schema_version": int(row["state_schema_version"]),
            **{column: _json_value(row[column]) for column in CHECKPOINT_JSON_COLUMNS},
        }
    assert set(checkpoints) == set(CASES)

    transitions: dict[str, list[list[Any]]] = {case: [] for case in CASES}
    for row in await db.fetch(
        "SELECT session_id, event_id, sim_ms, from_stage, to_stage, reason "
        "FROM private.state_transitions ORDER BY session_id, event_id"
    ):
        case = _case_for_session(specs, str(row["session_id"]))
        event_id = int(row["event_id"])
        event = by_id[case].get(event_id)
        assert event is not None, f"{case}: transition points at missing event {event_id}"
        assert event["event_type"] == "STAGE_CHANGED", (
            f"{case}: transition event {event_id} is {event['event_type']}"
        )
        assert event["visibility"] == "PRIVATE", event
        assert event["sim_ms"] == int(row["sim_ms"]), (event, dict(row))
        assert event["payload"] == {
            "from_stage": row["from_stage"],
            "to_stage": row["to_stage"],
        }, (event, dict(row))
        transitions[case].append(
            [int(row["sim_ms"]), row["from_stage"], row["to_stage"], row["reason"]]
        )
    for case in CASES:
        stage_changes = [
            event for event in normalized_events[case] if event["event_type"] == "STAGE_CHANGED"
        ]
        assert len(stage_changes) == len(transitions[case]), (
            f"{case}: {len(stage_changes)} STAGE_CHANGED events but "
            f"{len(transitions[case])} transition rows"
        )

    truths: dict[str, list[Any]] = {}
    for row in await db.fetch(
        "SELECT session_id, internal_outcome, failure_reason, installed_version "
        "FROM private.session_truth"
    ):
        case = _case_for_session(specs, str(row["session_id"]))
        truths[case] = [
            row["internal_outcome"],
            row["failure_reason"],
            str(row["installed_version"]),
        ]
    assert set(truths) == set(CASES)

    configs: dict[str, dict[str, Any]] = {}
    for row in await db.fetch(
        "SELECT session_id, scenario_preset_id, seed, config_schema_version, config "
        "FROM private.simulation_configs"
    ):
        case = _case_for_session(specs, str(row["session_id"]))
        config = _json_value(row["config"])
        assert int(row["seed"]) == SEEDS[case], (case, row["seed"])
        assert int(config["seed"]) == SEEDS[case], (case, config["seed"])
        configs[case] = {
            "scenario_preset_id": str(row["scenario_preset_id"]),
            "seed": int(row["seed"]),
            "config_schema_version": int(row["config_schema_version"]),
            "config": config,
        }
    assert set(configs) == set(CASES)

    return {
        "vehicles": vehicles,
        "sessions": sessions,
        "runner": runner,
        "summaries": summaries,
        "telemetry": telemetry,
        "findings": findings,
        "checkpoints": checkpoints,
        "transitions": transitions,
        "truth": truths,
        "configs": configs,
        "events": normalized_events,
    }


def _semantic_events(
    events: list[dict[str, Any]],
    *,
    case: str,
    speed: int,
    pause_reason: str | None,
) -> tuple[list[dict[str, Any]], list[int]]:
    """Validate and drop restart/resume pairs; return the remaining event sequence.

    Every ``RESTART_PAUSED`` must be immediately followed by ``SESSION_RESUMED`` at the
    same simulated millisecond, carry the expected reason and be the only kind of
    administrative event outside the created/started/finished trio.  The returned values
    are the simulated milliseconds of each validated pair.
    """

    semantic: list[dict[str, Any]] = []
    pairs: list[int] = []
    index = 0
    while index < len(events):
        event = events[index]
        kind = event["event_type"]
        if kind == "RESTART_PAUSED":
            assert pause_reason is not None, f"{case}: unexpected RESTART_PAUSED {event}"
            assert index + 1 < len(events), f"{case}: RESTART_PAUSED without a resume"
            resume = events[index + 1]
            assert resume["event_type"] == "SESSION_RESUMED", (
                f"{case}: RESTART_PAUSED is not followed by SESSION_RESUMED: {resume}"
            )
            assert event["sim_ms"] == resume["sim_ms"], (
                f"{case}: pause at {event['sim_ms']} but resume at {resume['sim_ms']}"
            )
            assert event["sim_ms"] % 1000 == 0, f"{case}: pause on a partial second"
            assert (event["visibility"], event["schema_version"]) == ("ADMIN", 1), event
            assert (resume["visibility"], resume["schema_version"]) == ("ADMIN", 2), resume
            assert event["payload"] == {
                "reason": pause_reason,
                "previous_state": "RUNNING",
            }, event
            assert resume["payload"] == {
                "speed": speed,
                "engine_version": ENGINE_VERSION,
            }, resume
            if pairs:
                assert event["sim_ms"] >= pairs[-1], (
                    f"{case}: restart/resume pairs are not in simulated-time order"
                )
            pairs.append(event["sim_ms"])
            index += 2
            continue
        assert kind != "SESSION_RESUMED", f"{case}: SESSION_RESUMED without a pause: {event}"
        semantic.append(event)
        index += 1
    return semantic, pairs


def _assert_admin_shape(
    semantic: list[dict[str, Any]],
    *,
    case: str,
    runner: dict[str, Any],
    summary: dict[str, Any],
    speed: int,
) -> None:
    """One created, one start, one end, and nothing else administrative."""

    assert len(semantic) >= 3, f"{case}: event sequence is too short"
    types = [event["event_type"] for event in semantic]
    assert types.count("SESSION_CREATED") == 1, (case, types[:10])
    assert types.count("SESSION_STARTED") == 1, (case, types[:10])
    assert types.count("SESSION_FINISHED") == 1, (case, types[:10])
    assert types[0] == "SESSION_CREATED", (case, types[:10])
    assert types[1] == "SESSION_STARTED", (case, types[:10])
    assert types[-1] == "SESSION_FINISHED", (case, types[-10:])
    created, started, finished = semantic[0], semantic[1], semantic[-1]
    assert created["sim_ms"] == 0, created
    assert started["sim_ms"] == 0, started
    assert created["visibility"] == "ADMIN", created
    assert started["visibility"] == "ADMIN", started
    assert finished["visibility"] == "ADMIN", finished
    assert created["payload"] == {
        "vehicle_id": VEHICLE_CODES[case],
        "starting_version": STARTING_VERSION,
        "target_version": TARGET_VERSION,
    }, created
    assert started["payload"] == {"speed": speed, "engine_version": ENGINE_VERSION}, started
    assert finished["sim_ms"] == runner["sim_ms"], (finished, runner)
    assert finished["payload"] == {"observed_outcome": summary["observed_outcome"]}, finished
    admin_types = [event["event_type"] for event in semantic if event["visibility"] == "ADMIN"]
    assert admin_types == ["SESSION_CREATED", "SESSION_STARTED", "SESSION_FINISHED"], (
        case,
        admin_types,
    )


def _comparison_view(
    snapshot: dict[str, Any], *, pause_reason: str | None, speed: int
) -> tuple[dict[str, Any], dict[str, list[int]]]:
    """Build the value-compared view: everything except event ids, with pairs removed."""

    view = {name: value for name, value in snapshot.items() if name != "events"}
    view["events"] = {}
    pairs: dict[str, list[int]] = {}
    for case in CASES:
        semantic, case_pairs = _semantic_events(
            snapshot["events"][case], case=case, speed=speed, pause_reason=pause_reason
        )
        _assert_admin_shape(
            semantic,
            case=case,
            runner=snapshot["runner"][case],
            summary=snapshot["summaries"][case],
            speed=speed,
        )
        view["events"][case] = semantic
        pairs[case] = case_pairs
    return view, pairs


# --------------------------------------------------------------------------------------
# Server process helpers
# --------------------------------------------------------------------------------------


def _spawn_without_waiting(urls: DatabaseUrls, log_path: pathlib.Path) -> support.ApiServer:
    """Start the uvicorn subprocess exactly like ``support.start_api_server`` does.

    This variant returns immediately after ``Popen`` so a test can kill the process
    while it is still starting, before it answers ``/health/live``.
    """

    port = support.free_port()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    server = support.ApiServer(urls=urls, port=port, log_path=log_path)
    server.log_handle = log_path.open("a", encoding="utf-8")
    server.process = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-m",
            "uvicorn",
            "ota_sim.api.app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=support.REPO_ROOT,
        env=support.manage_env(urls),
        stdout=server.log_handle,
        stderr=subprocess.STDOUT,
    )
    return server


def _kill9(server: support.ApiServer) -> tuple[int, str]:
    """SIGKILL the server process, reap it and return ``(pid, log)``."""

    process = server.process
    assert process is not None, "the server has no process"
    assert process.poll() is None, (
        f"the server exited with {process.returncode} before SIGKILL:\n{server.read_log()[-1500:]}"
    )
    pid = process.pid
    os.kill(pid, signal.SIGKILL)
    returncode = process.wait(timeout=30)
    assert returncode == -signal.SIGKILL, (
        f"SIGKILL was expected but the process returned {returncode}:\n{server.read_log()[-1500:]}"
    )
    server.stop()
    return pid, server.read_log()


def _uvicorn_processes_for_ports(ports: Sequence[int]) -> list[str]:
    """Return the ``ps`` lines of any uvicorn process still starting on our ports."""

    output = subprocess.run(
        ["ps", "-eo", "pid=,command="], capture_output=True, text=True, check=False
    ).stdout
    wanted = {f"--port {port}" for port in ports}
    leftovers: list[str] = []
    for line in output.splitlines():
        if "ota_sim.api.app:app" not in line:
            continue
        if any(marker in line for marker in wanted):
            leftovers.append(line.strip())
    return leftovers


def _assert_no_uvicorn_leftovers(ports: Sequence[int]) -> None:
    leftovers = _uvicorn_processes_for_ports(ports)
    assert not leftovers, "uvicorn processes were left behind:\n" + "\n".join(leftovers)


# --------------------------------------------------------------------------------------
# PostgreSQL topology and crash helpers
# --------------------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class PostgresTopology:
    data_directory: str
    port: int
    listen_addresses: str
    socket_directories: str
    pg_ctl: str


async def _discover_postgres(urls: DatabaseUrls) -> PostgresTopology:
    """Discover the running temporary cluster from SQL, not guessed from a fixed path."""

    async with connected(urls.maintenance_dsn, timeout=10.0) as connection:
        data_directory = str(await connection.fetchval("SHOW data_directory"))
        port = int(await connection.fetchval("SHOW port"))
        listen_addresses = str(await connection.fetchval("SHOW listen_addresses"))
        socket_directories = str(await connection.fetchval("SHOW unix_socket_directories"))
    assert port == urls.port, f"SHOW port {port} != the URL port {urls.port}"
    pg_ctl = shutil.which("pg_ctl")
    assert pg_ctl is not None, (
        "pg_ctl is not on PATH; the database crash test needs it to stop and start the "
        "temporary PostgreSQL 16 server discovered through SHOW data_directory"
    )
    assert pathlib.Path(data_directory).is_dir(), f"data directory {data_directory!r}"
    assert listen_addresses, "the cluster reports no listen_addresses"
    if socket_directories:
        assert pathlib.Path(socket_directories).is_dir(), socket_directories
    return PostgresTopology(
        data_directory=data_directory,
        port=port,
        listen_addresses=listen_addresses,
        socket_directories=socket_directories,
        pg_ctl=pg_ctl,
    )


def _postgres_accepts(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


def _run_pg_ctl(arguments: Sequence[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(list(arguments), capture_output=True, text=True, timeout=120, check=False)


def _stop_postgres(topology: PostgresTopology) -> str:
    """Immediate stop: terminate every backend without a shutdown checkpoint."""

    result = _run_pg_ctl(
        [
            topology.pg_ctl,
            "-D",
            topology.data_directory,
            "-m",
            "immediate",
            "-w",
            "-t",
            "30",
            "stop",
        ]
    )
    assert result.returncode == 0, (
        f"pg_ctl immediate stop failed with {result.returncode}: "
        f"{(result.stdout + result.stderr)[-800:]}"
    )
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline and _postgres_accepts(topology.port):
        time.sleep(0.05)
    assert not _postgres_accepts(topology.port), "PostgreSQL still accepts connections"
    return (result.stdout + result.stderr).strip()


def _start_postgres(topology: PostgresTopology, log_path: pathlib.Path) -> str:
    """Start the same data directory on the same port and socket; pg_ctl handles the pid."""

    log_path.parent.mkdir(parents=True, exist_ok=True)
    options = f"-p {topology.port} -c listen_addresses={topology.listen_addresses}"
    if topology.socket_directories:
        options += f" -k {topology.socket_directories}"
    result = _run_pg_ctl(
        [
            topology.pg_ctl,
            "-D",
            topology.data_directory,
            "-l",
            str(log_path),
            "-o",
            options,
            "-w",
            "-t",
            "60",
            "start",
        ]
    )
    assert result.returncode == 0, (
        f"pg_ctl start failed with {result.returncode}: "
        f"{(result.stdout + result.stderr)[-800:]}"
        f"\npg log:\n{log_path.read_text(errors='replace')[-1200:]}"
    )
    deadline = time.monotonic() + 20.0
    while time.monotonic() < deadline and not _postgres_accepts(topology.port):
        time.sleep(0.05)
    assert _postgres_accepts(topology.port), "restarted PostgreSQL does not accept connections"
    return (result.stdout + result.stderr).strip()


async def _ensure_postgres_running(
    topology: PostgresTopology, log_path: pathlib.Path, maintenance_dsn: str
) -> None:
    """Finally-block safety: leave the shared temporary cluster running."""

    if not _postgres_accepts(topology.port):
        _start_postgres(topology, log_path)
    deadline = time.monotonic() + 15.0
    while time.monotonic() < deadline:
        try:
            async with connected(maintenance_dsn, timeout=2.0) as connection:
                if await connection.fetchval("SELECT 1") == 1:
                    return
        except Exception:
            pass
        await asyncio.sleep(0.1)
    raise AssertionError("PostgreSQL did not accept a query after the recovery attempt")


# --------------------------------------------------------------------------------------
# Waiting for database states (never for a fixed time)
# --------------------------------------------------------------------------------------


async def _wait_for_progress(
    db: asyncpg.Connection,
    specs: Sequence[SessionSpec],
    threshold: int,
    *,
    timeout: float = 120.0,
) -> dict[str, dict[str, Any]]:
    """Wait until every session reached ``threshold`` simulated ms; none may be paused."""

    deadline = time.monotonic() + timeout
    last: dict[str, dict[str, Any]] = {}
    while True:
        last = await _read_runner_rows(db, specs)
        stuck = {
            case: (row["runner_state"], row["pause_reason"])
            for case, row in last.items()
            if row["runner_state"] not in ("RUNNING", "FINISHED")
        }
        assert not stuck, f"sessions are neither running nor finished at {threshold}: {stuck}"
        reached = all(
            row["sim_ms"] >= threshold or row["runner_state"] == "FINISHED" for row in last.values()
        )
        if reached:
            assert any(row["runner_state"] == "RUNNING" for row in last.values()), (
                f"all sessions finished before the kill at {threshold}: {last}"
            )
            return last
        assert time.monotonic() < deadline, (
            f"no session reached sim_ms {threshold} within {timeout}s: "
            f"{ {case: row['sim_ms'] for case, row in last.items()} }"
        )
        await asyncio.sleep(0.03)


async def _wait_for_finish(
    db: asyncpg.Connection, specs: Sequence[SessionSpec], *, timeout: float = 180.0
) -> dict[str, dict[str, Any]]:
    deadline = time.monotonic() + timeout
    last: dict[str, dict[str, Any]] = {}
    while True:
        last = await _read_runner_rows(db, specs)
        paused = {
            case: (row["runner_state"], row["pause_reason"], row["sim_ms"])
            for case, row in last.items()
            if row["runner_state"] not in ("RUNNING", "FINISHED")
        }
        assert not paused, f"a session stopped running without being asked: {paused}"
        if all(row["runner_state"] == "FINISHED" for row in last.values()):
            return last
        assert time.monotonic() < deadline, (
            f"the sessions did not finish within {timeout}s: "
            f"{ {case: (row['runner_state'], row['sim_ms']) for case, row in last.items()} }"
        )
        await asyncio.sleep(0.05)


async def _wait_for_http(
    client: httpx.AsyncClient,
    server: support.ApiServer,
    path: str,
    *,
    status: int,
    code: str | None = None,
    timeout: float = 45.0,
) -> httpx.Response:
    deadline = time.monotonic() + timeout
    last: httpx.Response | None = None
    while time.monotonic() < deadline:
        try:
            last = await client.get(server.api_url + path, timeout=20.0)
            if last.status_code == status and (code is None or last.json().get("code") == code):
                return last
        except (httpx.HTTPError, ValueError):
            last = None
        await asyncio.sleep(0.1)
    detail = "no response" if last is None else f"{last.status_code} {last.text[:300]}"
    raise AssertionError(f"{path} did not reach {status} {code or ''} within {timeout}s ({detail})")


# --------------------------------------------------------------------------------------
# The concurrent start requests followed by the first kill
# --------------------------------------------------------------------------------------


async def _start_and_kill_while_requests_are_in_flight(
    client: httpx.AsyncClient,
    server: support.ApiServer,
    specs: Sequence[SessionSpec],
) -> tuple[list[str], int]:
    """Issue all four start requests, wait 0.2 s, SIGKILL the server, settle the requests."""

    tasks = [
        asyncio.create_task(client.post(server.api_url + f"/sessions/{spec.session_id}/start"))
        for spec in specs
    ]
    await asyncio.wait(tasks, timeout=0.2)
    pid, _log = _kill9(server)
    try:
        outcomes = await asyncio.wait_for(
            asyncio.gather(*tasks, return_exceptions=True), timeout=20.0
        )
    except TimeoutError:
        for task in tasks:
            task.cancel()
        raise AssertionError("start requests did not settle after the server was killed") from None
    statuses: list[str] = []
    for outcome in outcomes:
        if isinstance(outcome, httpx.Response):
            statuses.append(str(outcome.status_code))
        else:
            assert isinstance(outcome, (httpx.HTTPError, OSError)), repr(outcome)
            statuses.append(type(outcome).__name__)
    assert all(status == "200" or not status.isdigit() for status in statuses), statuses
    return statuses, pid


# --------------------------------------------------------------------------------------
# Kill -9 scenario
# --------------------------------------------------------------------------------------


@dataclasses.dataclass
class KillReport:
    snapshot: dict[str, Any]
    kills: list[dict[str, Any]]
    ports: list[int]
    pairs: dict[str, list[int]]
    elapsed: float


async def _run_kill_scenario(urls: DatabaseUrls, tmp_path: pathlib.Path) -> KillReport:
    started = time.monotonic()
    servers: list[support.ApiServer] = []
    ports: list[int] = []
    kills: list[dict[str, Any]] = []
    launch_number = 0

    def launch(*, ready: bool) -> support.ApiServer:
        nonlocal launch_number
        launch_number += 1
        log_path = tmp_path / f"kill-server-{launch_number:02d}.log"
        server = (
            support.start_api_server(urls, log_path, timeout=60.0)
            if ready
            else _spawn_without_waiting(urls, log_path)
        )
        servers.append(server)
        ports.append(server.port)
        return server

    def record_kill(kind: str, server: support.ApiServer, **extra: Any) -> None:
        pid, log = _kill9(server)
        entry: dict[str, Any] = {"kind": kind, "pid": pid, "port": server.port, **extra}
        if kind == "during_server_startup":
            # A miss is not fatal to the scenario, but the test later requires that
            # several kills really landed before uvicorn completed its startup.
            entry["startup_complete"] = "Application startup complete" in log
        kills.append(entry)

    server = launch(ready=True)
    try:
        specs = _create_sessions(server)
        async with httpx.AsyncClient(timeout=30.0) as active_client:
            # Kill 1: four start requests in flight, SIGKILL 0.2 s later.
            statuses, start_kill_pid = await _start_and_kill_while_requests_are_in_flight(
                active_client, server, specs
            )
            kills.append(
                {
                    "kind": "after_start_request",
                    "pid": start_kill_pid,
                    "port": server.port,
                    "statuses": statuses,
                }
            )

            async with connected(urls.owner_dsn) as db:
                for index, threshold in enumerate(PROGRESS_THRESHOLDS):
                    if index < len(STARTUP_KILL_DELAYS):
                        startup = launch(ready=False)
                        await asyncio.sleep(STARTUP_KILL_DELAYS[index])
                        record_kill(
                            "during_server_startup",
                            startup,
                            delay=STARTUP_KILL_DELAYS[index],
                        )
                    server = launch(ready=True)
                    epoch, _ = await _reconcile(
                        active_client, db, server, specs, expected_pause_reason="BACKEND_RESTART"
                    )
                    reached = await _wait_for_progress(db, specs, threshold)
                    before = {
                        case: (row["runner_state"], row["sim_ms"]) for case, row in reached.items()
                    }
                    record_kill(
                        "after_progress",
                        server,
                        threshold=threshold,
                        states=before,
                        epoch=epoch,
                        min_sim=min(row["sim_ms"] for row in reached.values()),
                    )

                server = launch(ready=True)
                await _reconcile(
                    active_client, db, server, specs, expected_pause_reason="BACKEND_RESTART"
                )
                finished = await _wait_for_finish(db, specs, timeout=180.0)
                assert all(row["runner_state"] == "FINISHED" for row in finished.values())
                snapshot = await _read_snapshot(db, specs)
    finally:
        for item in servers:
            if item.process is not None:
                item.stop()

    elapsed = time.monotonic() - started
    assert len(kills) == KILL_COUNT, f"expected {KILL_COUNT} kills, recorded {len(kills)}"
    assert sum(1 for item in kills if item["kind"] == "during_server_startup") == len(
        STARTUP_KILL_DELAYS
    )
    assert sum(1 for item in kills if item["kind"] == "after_progress") == len(PROGRESS_THRESHOLDS)
    assert len({item["pid"] for item in kills}) == KILL_COUNT
    startup_before_complete = sum(
        1
        for item in kills
        if item["kind"] == "during_server_startup" and not item["startup_complete"]
    )
    assert startup_before_complete >= len(STARTUP_KILL_DELAYS) - 3, (
        "too many startup kills landed after uvicorn had already completed its startup: "
        f"{startup_before_complete} of {len(STARTUP_KILL_DELAYS)}"
    )
    _view, pairs = _comparison_view(snapshot, pause_reason="BACKEND_RESTART", speed=SPEED)
    return KillReport(snapshot=snapshot, kills=kills, ports=ports, pairs=pairs, elapsed=elapsed)


async def _reconcile(
    client: httpx.AsyncClient,
    db: asyncpg.Connection,
    server: support.ApiServer,
    specs: Sequence[SessionSpec],
    *,
    expected_pause_reason: str,
) -> tuple[int, dict[str, dict[str, Any]]]:
    """After a server is ready, resume/start each session from its durable state.

    A takeover must already have converted every RUNNING row of an older epoch into
    RESTART_PAUSED.  Resume and start are idempotent enough to read the row back.
    """

    epoch = await _ownership_epoch(db)
    rows = await _read_runner_rows(db, specs)
    for case in CASES:
        row = rows[case]
        if row["runner_state"] == "RUNNING":
            raise AssertionError(
                f"{case} is RUNNING after the new owner was ready; the takeover did not "
                f"pause it: {row}"
            )

    for spec in specs:
        assert spec.session_id is not None
        row = rows[spec.case]
        state = row["runner_state"]
        if state == "FINISHED":
            continue
        if state == "CREATED":
            response = await client.post(
                server.api_url + f"/sessions/{spec.session_id}/start", timeout=30.0
            )
            assert response.status_code == 200, (
                f"start {spec.case} failed: {response.status_code} {response.text[:500]}"
            )
            body = response.json()
            assert body["runner_state"] == "RUNNING", body
            assert body["sim_ms"] == 0, body
        elif state == "RESTART_PAUSED":
            assert row["pause_reason"] == expected_pause_reason, row
            response = await client.post(
                server.api_url + f"/sessions/{spec.session_id}/resume", timeout=30.0
            )
            assert response.status_code == 200, (
                f"resume {spec.case} failed: {response.status_code} {response.text[:500]}"
            )
            body = response.json()
            assert body["runner_state"] == "RUNNING", body
            assert body["pause_reason"] is None, body
            assert body["sim_ms"] == row["sim_ms"], (body, row)
            # The API answer carries the public event number; the raw row keeps both.
            assert body["last_event_id"] == row["last_public_id"] + 1, (body, row)
        else:
            raise AssertionError(f"{spec.case} cannot be resumed from {state}: {row}")

    after = await _read_runner_rows(db, specs)
    for case in CASES:
        row = after[case]
        if row["runner_state"] == "FINISHED":
            continue
        assert row["runner_state"] == "RUNNING", (case, row)
        assert row["owner_epoch"] == epoch, (case, row, epoch)
    return epoch, after


def test_twenty_sigkills_of_the_real_server_recover_four_running_sessions(
    runner_process_urls: DatabaseUrls,
    uninterrupted_reference: Reference,
    tmp_path: pathlib.Path,
) -> None:
    assert uninterrupted_reference.seeds == SEEDS
    assert uninterrupted_reference.cases == CASES
    support.reset_database(runner_process_urls)
    report = asyncio.run(_run_kill_scenario(runner_process_urls, tmp_path))

    kinds = [item["kind"] for item in report.kills]
    assert len(kinds) == KILL_COUNT
    assert kinds.count("after_start_request") == 1
    assert kinds.count("during_server_startup") == len(STARTUP_KILL_DELAYS)
    assert kinds.count("after_progress") == len(PROGRESS_THRESHOLDS)

    progress = [item for item in report.kills if item["kind"] == "after_progress"]
    assert [item["threshold"] for item in progress] == list(PROGRESS_THRESHOLDS)
    assert [item["min_sim"] for item in progress] == sorted(item["min_sim"] for item in progress)
    assert progress[0]["min_sim"] < 100_000, progress[0]
    assert progress[-1]["min_sim"] > 650_000, progress[-1]
    assert all(item["min_sim"] >= item["threshold"] for item in progress)

    for case in ("healthy", "stale_display", "missing_telemetry"):
        assert len(report.pairs[case]) >= 10, (case, report.pairs[case])
    assert len(report.pairs["actual_stall"]) >= 8, report.pairs["actual_stall"]
    assert sum(len(value) for value in report.pairs.values()) >= 40, report.pairs

    _assert_no_uvicorn_leftovers(report.ports)

    reference_view, reference_pairs = _comparison_view(
        uninterrupted_reference.snapshot, pause_reason=None, speed=SPEED
    )
    assert all(pairs == [] for pairs in reference_pairs.values())
    actual_view, _ = _comparison_view(report.snapshot, pause_reason="BACKEND_RESTART", speed=SPEED)
    _assert_semantics_equal(actual_view, reference_view)


# --------------------------------------------------------------------------------------
# Database crash scenario
# --------------------------------------------------------------------------------------


@dataclasses.dataclass
class CrashReport:
    snapshot: dict[str, Any]
    ports: list[int]
    pairs: dict[str, list[int]]
    elapsed: float
    pg_stop_output: str
    readiness_503_status: int
    live_status: int


async def _run_database_crash(
    urls: DatabaseUrls,
    tmp_path: pathlib.Path,
    reference_events: dict[str, list[dict[str, Any]]],
) -> CrashReport:
    topology = await _discover_postgres(urls)
    started = time.monotonic()
    server = support.start_api_server(urls, tmp_path / "crash-server.log", timeout=60.0)
    pg_stopped = False
    try:
        specs = _create_sessions(server)
        async with httpx.AsyncClient(base_url=server.api_url, timeout=30.0) as active_client:
            for spec in specs:
                response = await active_client.post(
                    f"/sessions/{spec.session_id}/start", timeout=30.0
                )
                assert response.status_code == 200, (
                    f"start {spec.case} failed: {response.status_code} {response.text[:500]}"
                )
                assert response.json()["runner_state"] == "RUNNING"

            async with connected(urls.owner_dsn) as db:
                await _wait_for_progress(db, specs, CRASH_AT_MS, timeout=120.0)
                # The sessions go on from the moment of this read, not from its answer.
                state_read_at = time.monotonic()
                row_before = await _read_runner_rows(db, specs)
                epoch_before = await _ownership_epoch(db)
                assert all(row["runner_state"] == "RUNNING" for row in row_before.values())
            # From here on the crash has to be undone in the finally block, whatever fails.
            pg_stop_output = _stop_postgres(topology)
            pg_stopped = True
            stop_time = time.monotonic()

            # While PostgreSQL is down: the process lives, liveness answers, readiness 503.
            unavailable = await _wait_for_http(
                active_client,
                server,
                "/health/ready",
                status=503,
                code="DATABASE_UNAVAILABLE",
                timeout=30.0,
            )
            assert unavailable.json()["code"] == "DATABASE_UNAVAILABLE"
            live = await active_client.get(server.api_url + "/health/live", timeout=10.0)
            assert live.status_code == 200, live.text
            assert server.process is not None and server.process.poll() is None, (
                f"the API process exited while the database was down:\n{server.read_log()[-2000:]}"
            )
            assert not _postgres_accepts(topology.port), "PostgreSQL still accepts connections"

            # The same data directory, port, socket and listen address come back.
            _start_postgres(topology, tmp_path / "postgres-restart.log")
            # The API process was never restarted: its PID stays the same and readiness
            # has to recover by itself after the supervisor reacquires the ownership lock.
            assert server.process is not None and server.process.poll() is None
            await _wait_for_http(
                active_client,
                server,
                "/health/ready",
                status=200,
                timeout=60.0,
            )
            async with connected(urls.owner_dsn) as db:
                epoch_after = await _ownership_epoch(db)
                assert epoch_after > epoch_before, (epoch_before, epoch_after)
                rows = await _read_runner_rows(db, specs)
                events: dict[str, list[dict[str, Any]]] = {case: [] for case in CASES}
                for row in await db.fetch(
                    "SELECT session_id, event_id, sim_ms, event_type, visibility, "
                    "schema_version, payload FROM runner.session_events "
                    "ORDER BY session_id, event_id"
                ):
                    case = _case_for_session(specs, str(row["session_id"]))
                    events[case].append(
                        {
                            "event_id": int(row["event_id"]),
                            "sim_ms": int(row["sim_ms"]),
                            "event_type": row["event_type"],
                            "visibility": row["visibility"],
                            "schema_version": int(row["schema_version"]),
                            "payload": _json_value(row["payload"]),
                        }
                    )
                checkpoints = {
                    _case_for_session(specs, str(row["session_id"])): row
                    for row in await db.fetch(
                        "SELECT session_id, sim_ms, last_event_id FROM private.session_checkpoints"
                    )
                }
                # How far a session could advance between the state read and the stop: SPEED
                # ticks of 1000 ms each second, one overdue tick and the one right after it.
                progress_cap = (int(SPEED * (stop_time - state_read_at)) + 2) * 1000

                for case in CASES:
                    before = row_before[case]
                    row = rows[case]
                    assert row["runner_state"] == "RESTART_PAUSED", (case, row)
                    assert row["pause_reason"] == "DATABASE_LOST", (case, row)
                    assert row["owner_epoch"] == epoch_after, (case, row, epoch_after)
                    assert before["sim_ms"] <= row["sim_ms"] <= before["sim_ms"] + progress_cap, (
                        f"{case}: sim_ms changed across the crash beyond the bound: "
                        f"{before['sim_ms']} -> {row['sim_ms']} (cap {progress_cap})"
                    )
                    case_events = events[case]
                    assert [e["event_id"] for e in case_events] == list(
                        range(1, len(case_events) + 1)
                    ), f"{case}: event ids are not 1..N"
                    assert len(case_events) == row["last_event_id"], (case, len(case_events))
                    pause_events = [e for e in case_events if e["event_type"] == "RESTART_PAUSED"]
                    assert len(pause_events) == 1, (case, pause_events)
                    assert not any(e["event_type"] == "SESSION_RESUMED" for e in case_events), (
                        f"{case}: a resume event exists before the API resume"
                    )
                    pause = case_events[-1]
                    assert pause["event_type"] == "RESTART_PAUSED", (case, pause)
                    assert pause["event_id"] == row["last_event_id"], (case, pause, row)
                    assert pause["sim_ms"] == row["sim_ms"], (case, pause, row)
                    assert pause["visibility"] == "ADMIN", pause
                    assert pause["schema_version"] == 1, pause
                    assert pause["payload"] == {
                        "reason": "DATABASE_LOST",
                        "previous_state": "RUNNING",
                    }, pause
                    assert int(checkpoints[case]["sim_ms"]) == row["sim_ms"], (case, row)
                    # The pause event raised the runner cursor by one; the checkpoint
                    # keeps the cursor of the last committed tick and may only lag it.
                    assert int(checkpoints[case]["last_event_id"]) == (row["last_event_id"] - 1), (
                        case,
                        row,
                    )

                # The events committed before the crash are a prefix of the reference
                # sequence (only the one pause event is new at this point).
                for case in CASES:
                    before_pause = events[case][:-1]
                    normalized_before = []
                    for event in before_pause:
                        payload = event["payload"]
                        if event["event_type"] == "SESSION_CREATED":
                            payload = dict(payload)
                            payload["vehicle_id"] = VEHICLE_CODES[case]
                        normalized_before.append(
                            {
                                "sim_ms": event["sim_ms"],
                                "event_type": event["event_type"],
                                "visibility": event["visibility"],
                                "schema_version": event["schema_version"],
                                "payload": payload,
                            }
                        )
                    expected_prefix = reference_events[case][: len(normalized_before)]
                    assert normalized_before == expected_prefix, (
                        f"{case}: the events committed before the crash are not a prefix "
                        "of the uninterrupted sequence"
                    )

                # No automatic resume: state, cursor and sim_ms stay put for longer
                # than a lock check and a task sweep.
                unchanged_before = {
                    case: (
                        rows[case]["runner_state"],
                        rows[case]["pause_reason"],
                        rows[case]["sim_ms"],
                        rows[case]["last_event_id"],
                    )
                    for case in CASES
                }
                await asyncio.sleep(1.2)
                rows_after = await _read_runner_rows(db, specs)
                unchanged_after = {
                    case: (
                        rows_after[case]["runner_state"],
                        rows_after[case]["pause_reason"],
                        rows_after[case]["sim_ms"],
                        rows_after[case]["last_event_id"],
                    )
                    for case in CASES
                }
                assert unchanged_after == unchanged_before, (
                    "a paused session changed without a resume request: "
                    f"{unchanged_before} -> {unchanged_after}"
                )
                paused_rows = rows

            # Resume through the API and let all four sessions finish.
            for spec in specs:
                response = await active_client.post(
                    f"/sessions/{spec.session_id}/resume", timeout=30.0
                )
                assert response.status_code == 200, (
                    f"resume {spec.case} failed: {response.status_code} {response.text[:500]}"
                )
                body = response.json()
                assert body["runner_state"] == "RUNNING", body
                assert body["pause_reason"] is None, body
                assert body["sim_ms"] == paused_rows[spec.case]["sim_ms"], (
                    spec.case,
                    body,
                    paused_rows[spec.case],
                )
                assert body["last_event_id"] == (paused_rows[spec.case]["last_public_id"] + 1), (
                    spec.case,
                    body,
                    paused_rows[spec.case],
                )
            async with connected(urls.owner_dsn) as db:
                finished = await _wait_for_finish(db, specs, timeout=180.0)
                assert all(row["runner_state"] == "FINISHED" for row in finished.values())
                snapshot = await _read_snapshot(db, specs)
            elapsed = time.monotonic() - started
            _view, pairs = _comparison_view(snapshot, pause_reason="DATABASE_LOST", speed=SPEED)
            for case in CASES:
                assert len(pairs[case]) == 1, (case, pairs[case])
            return CrashReport(
                snapshot=snapshot,
                ports=[server.port],
                pairs=pairs,
                elapsed=elapsed,
                pg_stop_output=pg_stop_output,
                readiness_503_status=unavailable.status_code,
                live_status=live.status_code,
            )
    finally:
        if pg_stopped or not _postgres_accepts(topology.port):
            await _ensure_postgres_running(
                topology,
                tmp_path / "postgres-finally.log",
                urls.maintenance_dsn,
            )
        server.stop()


def test_postgres_immediate_stop_pauses_running_sessions_then_resumes_to_reference(
    runner_process_urls: DatabaseUrls,
    uninterrupted_reference: Reference,
    tmp_path: pathlib.Path,
) -> None:
    assert uninterrupted_reference.seeds == SEEDS
    assert uninterrupted_reference.cases == CASES
    reference_view, reference_pairs = _comparison_view(
        uninterrupted_reference.snapshot, pause_reason=None, speed=SPEED
    )
    assert all(pairs == [] for pairs in reference_pairs.values())
    support.reset_database(runner_process_urls)
    report = asyncio.run(
        _run_database_crash(runner_process_urls, tmp_path, reference_view["events"])
    )
    assert report.readiness_503_status == 503
    assert report.live_status == 200
    assert report.pg_stop_output

    actual_view, _ = _comparison_view(report.snapshot, pause_reason="DATABASE_LOST", speed=SPEED)
    _assert_semantics_equal(actual_view, reference_view)
    _assert_no_uvicorn_leftovers(report.ports)


# --------------------------------------------------------------------------------------
# Fixtures
# --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def runner_process_urls(db_urls: DatabaseUrls) -> Iterator[DatabaseUrls]:
    """A dedicated disposable database for the two process tests.

    The session-scoped API server used by other integration tests keeps the ownership
    lock of the configured database while the whole pytest session runs.  Advisory locks
    and the ownership row are per database, so these tests use their own ``_test``
    database, created through manage's bootstrap and dropped afterwards.
    """

    name = support.derived_database_name(db_urls, "runner_process")
    urls = db_urls.with_database(name)
    support.drop_database(db_urls, name)
    support.bootstrap_session_database(urls)
    try:
        yield urls
    finally:
        support.drop_database(db_urls, name)


async def _run_uninterrupted(urls: DatabaseUrls, server: support.ApiServer) -> dict[str, Any]:
    specs = _create_sessions(server)
    async with httpx.AsyncClient(base_url=server.api_url, timeout=30.0) as client:
        for spec in specs:
            response = await client.post(
                server.api_url + f"/sessions/{spec.session_id}/start", timeout=30.0
            )
            assert response.status_code == 200, (
                f"start {spec.case} failed: {response.status_code} {response.text[:500]}"
            )
            assert response.json()["runner_state"] == "RUNNING"
        async with connected(urls.owner_dsn) as db:
            finished = await _wait_for_finish(db, specs, timeout=180.0)
            assert all(row["runner_state"] == "FINISHED" for row in finished.values())
            return await _read_snapshot(db, specs)


@pytest.fixture(scope="module")
def uninterrupted_reference(
    runner_process_urls: DatabaseUrls, tmp_path_factory: pytest.TempPathFactory
) -> Reference:
    """One uninterrupted run of the same four configurations, compared by both tests."""

    support.reset_database(runner_process_urls)
    log_path = tmp_path_factory.mktemp("runner-process-reference") / "server.log"
    server = support.start_api_server(runner_process_urls, log_path, timeout=60.0)
    try:
        snapshot = asyncio.run(_run_uninterrupted(runner_process_urls, server))
    finally:
        server.stop()
    return Reference(snapshot=snapshot, seeds=dict(SEEDS), cases=CASES)
