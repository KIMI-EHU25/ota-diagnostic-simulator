"""Runner limits, the reserved final event row and the complete event log.

Every test here runs against a disposable database derived from the configured test
database, so the tests may start and stop their own API server with small limit
overrides and drive the store directly with a deterministic tick loop.

The event-row rule under test is: a living session never has only the reserved final
row left, so limit N with last event number L means:

* a tick executes only if all its events fit up to N - 1;
* if a tick or a command (including start, pause, resume, a speed change, a restart
  pause or a takeover) brings L to N - 1 and the session is still alive, the same
  transaction also writes RESOURCE_LIMIT at N and finishes the session;
* an operation that does not fit below the reserved row is not executed and only
  RESOURCE_LIMIT is written, at L + 1;
* cancel always writes its own event at L + 1 and never RESOURCE_LIMIT;
* a limit lowered below the rows already stored ends the session at its next
  non-cancel event attempt and deletes nothing.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import time
from collections import Counter
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
from sqlalchemy import text

from ota_sim import ENGINE_VERSION
from ota_sim.api import writes
from ota_sim.persistence.events import (
    EventType,
    OwnerChangedPayload,
    RestartReason,
    append_event,
    payload_model_for,
)
from ota_sim.persistence.pools import ApplicationPool
from ota_sim.runner.controls import (
    cancel_session_transaction,
    pause_session_transaction,
    set_speed_transaction,
)
from ota_sim.runner.db import TakeoverFailure
from ota_sim.runner.limits import Limits
from ota_sim.runner.ownership import take_over
from ota_sim.runner.state import RunnerStatus
from ota_sim.runner.store import (
    LimitExceeded,
    TickRejected,
    commit_next_tick,
    load_runtime,
    mark_restart_paused,
    resume_session_transaction,
    start_session_transaction,
)

from . import support
from .support import DatabaseUrls, assert_error, connected

pytestmark = pytest.mark.integration

STARTING_VERSION = "SYN-1.4.0"
TARGET_VERSION = "SYN-1.5.0"
VEHICLE_PROFILE = "synthetic-sedan-lr-v1"
EVENT_LIMIT = 10
# The healthy case writes SESSION_STARTED, the t=0 telemetry and the first assessment.
START_EVENTS = 3
# Natural healthy runs write ASSESSMENT_CHANGED events; the tick-boundary tests use a
# larger budget so the same simulated seconds sit at N-3, N-2 and N-1 as before.
TICK_LIMIT = 13

ACTION_STORED = (
    "No session is deleted automatically; remove sessions or raise the configured limit."
)
ACTION_LIVE = "Pause or cancel a running session before starting or resuming another."
ACTION_BATCH = "Split the batch into at most {limit} sessions."

ALLOWED_ADMIN_KINDS = frozenset(
    {
        "SESSION_CREATED",
        "SESSION_STARTED",
        "SESSION_PAUSED",
        "SESSION_RESUMED",
        "SPEED_CHANGED",
        "RESTART_PAUSED",
        "SESSION_FINISHED",
        "SESSION_CANCELLED",
        "RESOURCE_LIMIT",
    }
)
OBSERVED_KINDS = frozenset(
    {
        "TELEMETRY_RECEIVED",
        "ASSESSMENT_CHANGED",
        "FINDING_OPENED",
        "FINDING_SUSPENDED",
        "FINDING_RESUMED",
        "FINDING_RECOVERED",
        "FINDING_ENDED_UNRESOLVED",
    }
)
LIMIT_ENV_DEFAULTS = {
    "OTA_MAX_SESSIONS": "1000",
    "OTA_MAX_LIVE_SESSIONS": "10",
    "OTA_MAX_BATCH_SESSIONS": "500",
    "OTA_MAX_TELEMETRY_SAMPLES": "20000",
    "OTA_MAX_EVENT_ROWS": "100000",
}
BUDGET = Limits(max_event_rows=EVENT_LIMIT)
TICK_BUDGET = Limits(max_event_rows=TICK_LIMIT)
FAILURE_TEXT = "ota_limits_test injected event failure"
HIDDEN_ADMIN_EPOCH = 918_273_645
HIDDEN_PRIVATE_EPOCH = 827_364_519
HIDDEN_PREVIOUS_EPOCH = 716_253_409


# --------------------------------------------------------------------------------------
# Disposable database and small bridges
# --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def limits_urls(db_urls: DatabaseUrls, database_ready: DatabaseUrls) -> Iterator[DatabaseUrls]:
    """A database of its own: these tests start their own API server with overrides."""

    database = support.derived_database_name(db_urls, "runner_limits")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        support.bootstrap_session_database(urls)
        yield urls
    finally:
        support.drop_database(db_urls, database)


@pytest.fixture(autouse=True)
def clean_limits_database(limits_urls: DatabaseUrls) -> Iterator[DatabaseUrls]:
    support.reset_database(limits_urls)
    yield limits_urls


def _run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


@contextlib.asynccontextmanager
async def _app_pool(urls: DatabaseUrls) -> AsyncIterator[ApplicationPool]:
    pool = ApplicationPool(urls.raw_env()["OTA_DATABASE_URL"])
    try:
        yield pool
    finally:
        await pool.dispose()


@contextlib.contextmanager
def _running_api(
    urls: DatabaseUrls, tmp_path: Any, *, name: str, **overrides: object
) -> Iterator[support.ApiServer]:
    env = {
        **LIMIT_ENV_DEFAULTS,
        **{key: str(value) for key, value in overrides.items()},
    }
    server = support.start_api_server(urls, tmp_path / f"{name}.log", extra_env=env)
    try:
        yield server
    finally:
        server.stop()


async def _execute(urls: DatabaseUrls, statement: str, *args: object) -> None:
    async with connected(urls.owner_dsn) as connection:
        await connection.execute(statement, *args)


async def _database_snapshot(urls: DatabaseUrls) -> dict[str, str]:
    """Every row of every data table as a deterministic digest, inside the running loop."""

    async with connected(urls.owner_dsn) as connection:
        return await support.snapshot_tables(connection)


@contextlib.asynccontextmanager
async def _slow_state_transition(
    urls: DatabaseUrls, *, name: str, when: str, seconds: float = 0.5
) -> AsyncIterator[None]:
    """Delay one runner-state transition after its transaction has counted live sessions.

    A BEFORE UPDATE trigger on runner.runner_states sleeps only for the transition under
    test.  It is installed after the limit edge has been arranged and before the
    concurrent commands start; trigger and function are always dropped in ``finally``.
    The live count runs before the UPDATE, so without the transaction-scoped limit
    advisory lock every command that counted before the first commit also passes the
    limit and reaches its delayed UPDATE; with the lock only the first one commits.
    """

    function = f"private.ota_test_{name}_sleep"
    trigger = f"ota_test_{name}_sleep"
    async with connected(urls.admin_dsn) as admin:
        await admin.execute(
            f"CREATE OR REPLACE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS "
            f"$$ BEGIN PERFORM pg_sleep({seconds}); RETURN NEW; END $$"
        )
        await admin.execute(f"DROP TRIGGER IF EXISTS {trigger} ON runner.runner_states")
        await admin.execute(
            f"CREATE TRIGGER {trigger} BEFORE UPDATE ON runner.runner_states FOR EACH ROW "
            f"WHEN ({when}) EXECUTE FUNCTION {function}()"
        )
    try:
        yield
    finally:
        async with connected(urls.admin_dsn) as admin:
            await admin.execute(f"DROP TRIGGER IF EXISTS {trigger} ON runner.runner_states")
            await admin.execute(f"DROP FUNCTION IF EXISTS {function}()")


# --------------------------------------------------------------------------------------
# Session creation and direct-store helpers
# --------------------------------------------------------------------------------------


async def _ownership_epoch(pool: ApplicationPool) -> int:
    async with pool.connect() as conn:
        value = (await conn.execute(text("SELECT epoch FROM runner.runner_ownership"))).scalar_one()
    return int(value)


async def _create_session(
    pool: ApplicationPool,
    *,
    case: str = "healthy",
    speed: int | str = "instant",
    limits: Limits | None = None,
    batch_size: int = 1,
) -> UUID:
    """Create a session for a fresh vehicle of its own, so runs cannot affect each other."""

    vehicle_id = await writes.create_vehicle(
        pool,
        synthetic_code=support.new_vehicle_code("SYN-LIM"),
        profile=VEHICLE_PROFILE,
        last_confirmed_version=STARTING_VERSION,
    )
    async with pool.connect() as conn:
        scenario_id = (
            await conn.execute(
                text("SELECT id FROM private.scenario_presets WHERE slug = :slug"),
                {"slug": case},
            )
        ).scalar_one()
    return await writes.create_session(
        pool,
        vehicle_id=vehicle_id,
        scenario_id=scenario_id,
        target_version=TARGET_VERSION,
        seed=42,
        speed=speed,
        limits=limits,
        batch_size=batch_size,
    )


async def _started_session(
    pool: ApplicationPool,
    *,
    case: str = "healthy",
    speed: int | str = "instant",
    limits: Limits | None = None,
) -> tuple[UUID, int, Any]:
    """Create and start a healthy-ish session, returning (session id, epoch, runtime)."""

    epoch = await _ownership_epoch(pool)
    session_id = await _create_session(pool, case=case, speed=speed, limits=limits)
    loaded = await start_session_transaction(
        pool, session_id=session_id, owner_epoch=epoch, limits=limits
    )
    assert loaded.runtime is not None, loaded.runner
    return session_id, epoch, loaded.runtime


async def _advance_to_sim(
    pool: ApplicationPool, runtime: Any, *, until_sim: int, limits: Limits | None = None
) -> None:
    """Commit ticks until the healthy runner clock reaches ``until_sim``."""

    while runtime.runner.sim_ms < until_sim:
        written = await commit_next_tick(pool, runtime, limits=limits)
        assert not written.finished, f"session finished at sim_ms={runtime.runner.sim_ms}"
    assert runtime.runner.sim_ms == until_sim


async def _fill_events_to(
    pool: ApplicationPool, session_id: UUID, target: int, *, sim_ms: int = 0
) -> None:
    """Place a living session exactly at event number ``target`` with a contiguous log.

    The fillers are well-formed PRIVATE OWNER_CHANGED rows, a kind the technician view
    never shows.  They only move the event cursor so one test can put a session at
    N-3, N-2 or N-1 without depending on how many events earlier ticks happened to write.
    """

    async with pool.connect() as conn:
        current = int(
            (
                await conn.execute(
                    text(
                        "SELECT last_event_id FROM runner.runner_states "
                        "WHERE session_id = :session_id"
                    ),
                    {"session_id": session_id},
                )
            ).scalar_one()
        )
    assert target >= current, (target, current)
    if target == current:
        return
    async with pool.begin() as conn:
        for _ in range(target - current):
            await append_event(
                conn,
                session_id,
                OwnerChangedPayload(owner_epoch=0, previous_epoch=None),
                visibility="PRIVATE",
                sim_ms=sim_ms,
            )


# --------------------------------------------------------------------------------------
# Read helpers and event assertions
# --------------------------------------------------------------------------------------


async def _read_session(pool: ApplicationPool, session_id: UUID) -> dict[str, Any]:
    """All rows that belong to one session, parsed into plain Python values for comparison."""

    async with pool.connect() as conn:
        runner = dict(
            (
                await conn.execute(
                    text("SELECT * FROM runner.runner_states WHERE session_id = :sid"),
                    {"sid": session_id},
                )
            )
            .mappings()
            .one()
        )
        events: list[dict[str, Any]] = []
        for row in (
            await conn.execute(
                text(
                    "SELECT event_id, sim_ms, recorded_at, event_type, visibility, "
                    "schema_version, payload FROM runner.session_events "
                    "WHERE session_id = :sid ORDER BY event_id"
                ),
                {"sid": session_id},
            )
        ).mappings():
            event = dict(row)
            raw_payload = event["payload"]
            event["payload"] = (
                json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
            )
            events.append(event)
        summary = dict(
            (
                await conn.execute(
                    text(
                        "SELECT observed_outcome, duplicate_count, late_count "
                        "FROM observed.session_summaries WHERE session_id = :sid"
                    ),
                    {"sid": session_id},
                )
            )
            .mappings()
            .one()
        )
        truth = dict(
            (
                await conn.execute(
                    text(
                        "SELECT internal_outcome, failure_reason, installed_version "
                        "FROM private.session_truth WHERE session_id = :sid"
                    ),
                    {"sid": session_id},
                )
            )
            .mappings()
            .one()
        )
        checkpoint_row = (
            (
                await conn.execute(
                    text("SELECT * FROM private.session_checkpoints WHERE session_id = :sid"),
                    {"sid": session_id},
                )
            )
            .mappings()
            .one_or_none()
        )
        telemetry = [
            dict(row)
            for row in (
                await conn.execute(
                    text(
                        "SELECT * FROM observed.telemetry_samples WHERE session_id = :sid "
                        "ORDER BY source_sequence"
                    ),
                    {"sid": session_id},
                )
            ).mappings()
        ]
        transitions = [
            dict(row)
            for row in (
                await conn.execute(
                    text(
                        "SELECT event_id, sim_ms, from_stage, to_stage, reason "
                        "FROM private.state_transitions WHERE session_id = :sid "
                        "ORDER BY event_id"
                    ),
                    {"sid": session_id},
                )
            ).mappings()
        ]
        findings = [
            dict(row)
            for row in (
                await conn.execute(
                    text(
                        "SELECT occurrence_id, code, status, status_reason, "
                        "first_seen_sim_ms, detected_sim_ms, resolved_sim_ms, resolution "
                        "FROM observed.findings WHERE session_id = :sid "
                        "ORDER BY occurrence_id"
                    ),
                    {"sid": session_id},
                )
            ).mappings()
        ]
        session_row = dict(
            (
                await conn.execute(
                    text("SELECT * FROM runner.update_sessions WHERE id = :sid"),
                    {"sid": session_id},
                )
            )
            .mappings()
            .one()
        )
        vehicle = dict(
            (
                await conn.execute(
                    text(
                        "SELECT v.id, v.synthetic_code, v.last_confirmed_version "
                        "FROM observed.vehicles AS v "
                        "JOIN runner.update_sessions AS s ON s.vehicle_id = v.id "
                        "WHERE s.id = :sid"
                    ),
                    {"sid": session_id},
                )
            )
            .mappings()
            .one()
        )
    return {
        "runner": runner,
        "events": events,
        "summary": summary,
        "truth": truth,
        "checkpoint": dict(checkpoint_row) if checkpoint_row is not None else None,
        "telemetry": telemetry,
        "transitions": transitions,
        "findings": findings,
        "session": session_row,
        "vehicle": vehicle,
    }


def _event_types(events: Sequence[Mapping[str, Any]]) -> list[str]:
    return [str(event["event_type"]) for event in events]


def _assert_contiguous_event_ids(events: Sequence[Mapping[str, Any]]) -> None:
    ids = [int(event["event_id"]) for event in events]
    assert ids == list(range(1, len(ids) + 1)), f"event ids are not contiguous: {ids}"


def _assert_prefix_unchanged(before: Mapping[str, Any], after: Mapping[str, Any]) -> None:
    """No earlier event was rewritten or deleted by the operation under test."""

    old = list(before["events"])
    assert list(after["events"])[: len(old)] == old


def _assert_typed_payload(event: Mapping[str, Any]) -> Any:
    """The stored payload validates against the typed model registered for its type."""

    model = payload_model_for(EventType(str(event["event_type"])), int(event["schema_version"]))
    parsed = model.model_validate(event["payload"])
    assert parsed.model_dump(mode="json") == event["payload"], event
    return parsed


def _assert_recorded_at_is_utc(event: Mapping[str, Any]) -> None:
    recorded_at = event["recorded_at"]
    assert isinstance(recorded_at, datetime), recorded_at
    assert recorded_at.tzinfo is not None, recorded_at
    assert recorded_at.utcoffset() == timedelta(0), recorded_at


def _assert_event(
    event: Mapping[str, Any],
    *,
    event_type: str,
    event_id: int,
    sim_ms: int,
    payload: Mapping[str, Any],
    visibility: str = "ADMIN",
    schema_version: int = 1,
) -> None:
    assert event["event_id"] == event_id, event
    assert event["event_type"] == event_type, event
    assert event["visibility"] == visibility, event
    assert event["schema_version"] == schema_version, event
    assert event["sim_ms"] == sim_ms, event
    assert event["payload"] == dict(payload), event
    _assert_recorded_at_is_utc(event)
    _assert_typed_payload(event)


def _assert_resource_limit_event(
    event: Mapping[str, Any],
    *,
    event_id: int,
    sim_ms: int,
    resource: str,
    limit: int,
    observed_outcome: str,
) -> None:
    _assert_event(
        event,
        event_type="RESOURCE_LIMIT",
        event_id=event_id,
        sim_ms=sim_ms,
        payload={
            "resource": resource,
            "limit": limit,
            "observed_outcome": observed_outcome,
        },
    )


def _assert_finished_by_limit(
    runner: Mapping[str, Any], *, last_event_id: int, sim_ms: int
) -> None:
    assert runner["runner_state"] == "FINISHED", runner
    assert runner["stop_reason"] == "RESOURCE_LIMIT", runner
    assert runner["pause_reason"] is None, runner
    assert runner["finished_at"] is not None, runner
    assert runner["last_event_id"] == last_event_id, runner
    assert runner["sim_ms"] == sim_ms, runner


# --------------------------------------------------------------------------------------
# Defaults and environment overrides
# --------------------------------------------------------------------------------------


def test_limit_defaults_and_environment_overrides() -> None:
    defaults = Limits()
    assert (
        defaults.max_sessions,
        defaults.max_live_sessions,
        defaults.max_batch_sessions,
        defaults.max_telemetry_samples,
        defaults.max_event_rows,
    ) == (1_000, 10, 500, 20_000, 100_000)
    assert Limits.from_environ({}) == defaults

    overridden = Limits.from_environ(
        {
            "OTA_MAX_SESSIONS": "11",
            "OTA_MAX_LIVE_SESSIONS": "2",
            "OTA_MAX_BATCH_SESSIONS": "3",
            "OTA_MAX_TELEMETRY_SAMPLES": "4",
            "OTA_MAX_EVENT_ROWS": "5",
        }
    )
    assert (
        overridden.max_sessions,
        overridden.max_live_sessions,
        overridden.max_batch_sessions,
        overridden.max_telemetry_samples,
        overridden.max_event_rows,
    ) == (11, 2, 3, 4, 5)


# --------------------------------------------------------------------------------------
# Telemetry sample limit (per session): the tick that would exceed is not executed
# --------------------------------------------------------------------------------------


def test_telemetry_limit_one_below_executes_the_sample_and_stays_alive(
    limits_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            limits = Limits(max_telemetry_samples=4)
            epoch = await _ownership_epoch(pool)
            session_id = await _create_session(pool, limits=limits)
            loaded = await start_session_transaction(
                pool, session_id=session_id, owner_epoch=epoch, limits=limits
            )
            runtime = loaded.runtime
            assert runtime is not None
            await _advance_to_sim(pool, runtime, until_sim=9_000, limits=limits)

            before = await _read_session(pool, session_id)
            assert len(before["telemetry"]) == 3 == limits.max_telemetry_samples - 1
            assert before["runner"]["sim_ms"] == 9_000
            assert before["runner"]["last_event_id"] == 10
            assert before["runner"]["runner_state"] == "RUNNING"

            written = await commit_next_tick(pool, runtime, limits=limits)
            assert written.finished is False
            assert written.last_event_id == 11

            after = await _read_session(pool, session_id)
            # The tick whose sample is within the budget executed: clock, sample and
            # its one telemetry event all advanced, and no limit was written.
            assert len(after["telemetry"]) == 4 == limits.max_telemetry_samples
            assert after["runner"]["sim_ms"] == 10_000
            assert after["runner"]["runner_state"] == "RUNNING"
            assert after["runner"]["stop_reason"] is None
            assert after["runner"]["last_event_id"] == 11
            assert _event_types(after["events"]) == [
                *_event_types(before["events"]),
                "TELEMETRY_RECEIVED",
            ]
            assert "RESOURCE_LIMIT" not in _event_types(after["events"])
            assert "SESSION_FINISHED" not in _event_types(after["events"])
            _assert_prefix_unchanged(before, after)
            _assert_contiguous_event_ids(after["events"])
            assert after["summary"] == before["summary"]
            assert after["truth"] == before["truth"]
            assert after["vehicle"] == before["vehicle"]

    _run(scenario())


def test_telemetry_limit_at_the_limit_rejects_the_next_sample_without_running_the_tick(
    limits_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            limits = Limits(max_telemetry_samples=4)
            epoch = await _ownership_epoch(pool)
            session_id = await _create_session(pool, limits=limits)
            loaded = await start_session_transaction(
                pool, session_id=session_id, owner_epoch=epoch, limits=limits
            )
            runtime = loaded.runtime
            assert runtime is not None
            # At sim 10,000 the fourth sample is stored (the limit).  Ticks without a
            # sample run on to sim 14,000; only the telemetry-bearing tick is refused.
            await _advance_to_sim(pool, runtime, until_sim=14_000, limits=limits)
            before = await _read_session(pool, session_id)
            assert len(before["telemetry"]) == 4 == limits.max_telemetry_samples
            assert before["runner"]["sim_ms"] == 14_000
            assert before["runner"]["last_event_id"] == 11
            assert before["runner"]["runner_state"] == "RUNNING"

            written = await commit_next_tick(pool, runtime, limits=limits)
            assert written.finished is True
            assert written.last_event_id == 12

            after = await _read_session(pool, session_id)
            # The tick that would store sample 5 was not executed at all: no clock, no
            # telemetry, no transition, finding or checkpoint change.
            assert after["runner"]["sim_ms"] == before["runner"]["sim_ms"] == 14_000
            assert after["telemetry"] == before["telemetry"]
            assert after["findings"] == before["findings"]
            assert len(after["telemetry"]) == 4
            assert after["checkpoint"] == before["checkpoint"]
            assert after["transitions"] == before["transitions"]
            assert after["findings"] == before["findings"]
            assert after["truth"] == before["truth"]
            assert after["vehicle"] == before["vehicle"]
            assert after["session"] == before["session"]
            # Exactly one reserved event was appended, at last + 1.
            assert after["runner"]["last_event_id"] == before["runner"]["last_event_id"] + 1 == 12
            assert _event_types(after["events"]) == [
                *_event_types(before["events"]),
                "RESOURCE_LIMIT",
            ]
            _assert_prefix_unchanged(before, after)
            _assert_contiguous_event_ids(after["events"])
            _assert_finished_by_limit(after["runner"], last_event_id=12, sim_ms=14_000)
            _assert_resource_limit_event(
                after["events"][-1],
                event_id=12,
                sim_ms=14_000,
                resource="telemetry_samples",
                limit=4,
                observed_outcome="UNCONFIRMED",
            )
            # recorded_at is only the UTC start time of the writing transaction, not an
            # ordering key: it is checked to be a UTC datetime, never compared to a
            # wall-clock reading taken around the call.

            # PENDING becomes UNCONFIRMED; no failure is invented and no SESSION_FINISHED
            # is written beside the limit event.
            assert before["summary"]["observed_outcome"] == "PENDING"
            assert after["summary"] == {**before["summary"], "observed_outcome": "UNCONFIRMED"}
            assert after["truth"]["internal_outcome"] == "PENDING"
            assert after["truth"]["failure_reason"] is None
            assert after["vehicle"]["last_confirmed_version"] == STARTING_VERSION
            assert "SESSION_FINISHED" not in _event_types(after["events"])

    _run(scenario())


def test_telemetry_limit_above_the_stored_count_ends_at_the_next_tick_without_deleting_samples(
    limits_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            epoch = await _ownership_epoch(pool)
            session_id = await _create_session(pool)
            loaded = await start_session_transaction(pool, session_id=session_id, owner_epoch=epoch)
            runtime = loaded.runtime
            assert runtime is not None
            await _advance_to_sim(pool, runtime, until_sim=14_000)
            before = await _read_session(pool, session_id)
            assert len(before["telemetry"]) == 4

            # The stored count is now one above the lowered limit: 4 samples, limit 3.
            lowered = Limits(max_telemetry_samples=3)
            written = await commit_next_tick(pool, runtime, limits=lowered)
            assert written.finished is True

            after = await _read_session(pool, session_id)
            assert len(after["telemetry"]) == 4 > lowered.max_telemetry_samples
            assert after["telemetry"] == before["telemetry"], "a limit must not delete samples"
            assert after["findings"] == before["findings"]
            assert after["runner"]["sim_ms"] == before["runner"]["sim_ms"] == 14_000
            assert after["checkpoint"] == before["checkpoint"]
            assert after["truth"] == before["truth"]
            assert after["vehicle"] == before["vehicle"]
            assert after["runner"]["last_event_id"] == before["runner"]["last_event_id"] + 1 == 12
            assert _event_types(after["events"]) == [
                *_event_types(before["events"]),
                "RESOURCE_LIMIT",
            ]
            _assert_prefix_unchanged(before, after)
            _assert_contiguous_event_ids(after["events"])
            _assert_finished_by_limit(after["runner"], last_event_id=12, sim_ms=14_000)
            _assert_resource_limit_event(
                after["events"][-1],
                event_id=12,
                sim_ms=14_000,
                resource="telemetry_samples",
                limit=3,
                observed_outcome="UNCONFIRMED",
            )
            assert after["summary"] == {**before["summary"], "observed_outcome": "UNCONFIRMED"}
            assert "SESSION_FINISHED" not in _event_types(after["events"])

    _run(scenario())


def test_telemetry_limit_keeps_a_confirmed_completed_outcome(limits_urls: DatabaseUrls) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            limits = Limits(max_telemetry_samples=4)
            epoch = await _ownership_epoch(pool)
            session_id = await _create_session(pool, limits=limits)
            loaded = await start_session_transaction(
                pool, session_id=session_id, owner_epoch=epoch, limits=limits
            )
            runtime = loaded.runtime
            assert runtime is not None
            await _advance_to_sim(pool, runtime, until_sim=10_000, limits=limits)

            # Arrange the delivered confirmation a terminal report would have committed:
            # a stored COMPLETED summary, completed truth and the confirmed vehicle version.
            # Reload so the live runtime carries the same observed outcome as the row.
            async with pool.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE observed.session_summaries SET observed_outcome = 'COMPLETED' "
                        "WHERE session_id = :sid"
                    ),
                    {"sid": session_id},
                )
                await conn.execute(
                    text(
                        "UPDATE private.session_truth SET internal_outcome = 'COMPLETED', "
                        "failure_reason = NULL, installed_version = :version "
                        "WHERE session_id = :sid"
                    ),
                    {"sid": session_id, "version": TARGET_VERSION},
                )
                await conn.execute(
                    text(
                        "UPDATE observed.vehicles SET last_confirmed_version = :version WHERE id = "
                        "(SELECT vehicle_id FROM runner.update_sessions WHERE id = :sid)"
                    ),
                    {"sid": session_id, "version": TARGET_VERSION},
                )
            loaded = await load_runtime(pool, session_id, expected_epoch=epoch)
            runtime = loaded.runtime
            assert runtime is not None
            assert runtime.observed_outcome == "COMPLETED"
            await _advance_to_sim(pool, runtime, until_sim=14_000, limits=limits)
            before = await _read_session(pool, session_id)
            assert before["summary"]["observed_outcome"] == "COMPLETED"
            assert before["truth"]["internal_outcome"] == "COMPLETED"
            assert before["vehicle"]["last_confirmed_version"] == TARGET_VERSION

            written = await commit_next_tick(pool, runtime, limits=limits)
            assert written.finished is True
            after = await _read_session(pool, session_id)
            _assert_finished_by_limit(after["runner"], last_event_id=12, sim_ms=14_000)
            assert _event_types(after["events"]) == [
                *_event_types(before["events"]),
                "RESOURCE_LIMIT",
            ]
            _assert_resource_limit_event(
                after["events"][-1],
                event_id=12,
                sim_ms=14_000,
                resource="telemetry_samples",
                limit=4,
                observed_outcome="COMPLETED",
            )
            # The delivered confirmation survives the limit; nothing else about truth or
            # the vehicle version changes and no SESSION_FINISHED appears beside the limit.
            assert after["summary"] == before["summary"]
            assert after["summary"]["observed_outcome"] == "COMPLETED"
            assert after["truth"] == before["truth"]
            assert after["vehicle"] == before["vehicle"]
            assert after["vehicle"]["last_confirmed_version"] == TARGET_VERSION
            assert "SESSION_FINISHED" not in _event_types(after["events"])
            assert after["telemetry"] == before["telemetry"]
            assert after["findings"] == before["findings"]

    _run(scenario())


# --------------------------------------------------------------------------------------
# Event-row budget: tick boundaries at L = N-3, N-2, N-1
# --------------------------------------------------------------------------------------


def test_tick_reads_the_event_budget_at_n_minus_three_and_stays_alive(
    limits_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, _epoch, runtime = await _started_session(pool, limits=TICK_BUDGET)
            # The natural healthy run is at sim 9,000 with last_event_id 10 = N-3; the
            # next tick plans one event (the telemetry heartbeat at sim 10,000).
            await _advance_to_sim(pool, runtime, until_sim=9_000, limits=TICK_BUDGET)
            before = await _read_session(pool, session_id)
            assert before["runner"]["last_event_id"] == TICK_LIMIT - 3 == 10
            assert len(before["events"]) == 10

            written = await commit_next_tick(pool, runtime, limits=TICK_BUDGET)
            assert written.finished is False
            assert written.last_event_id == TICK_LIMIT - 2 == 11
            after = await _read_session(pool, session_id)
            # L = N-3 with one event stays alive at L = N-2 (at least the next command
            # and the reserved row still fit).
            assert after["runner"]["sim_ms"] == 10_000
            assert after["runner"]["runner_state"] == "RUNNING"
            assert after["runner"]["last_event_id"] == 11
            assert after["runner"]["stop_reason"] is None
            # A living session always keeps at least two rows free: L <= N - 2.
            assert after["runner"]["last_event_id"] <= TICK_LIMIT - 2
            assert _event_types(after["events"]) == [
                *_event_types(before["events"]),
                "TELEMETRY_RECEIVED",
            ]
            _assert_event(
                after["events"][-1],
                event_type="TELEMETRY_RECEIVED",
                event_id=11,
                sim_ms=10_000,
                visibility="OBSERVED",
                payload={
                    "source_sequence": 4,
                    "source_sim_ms": 10_000,
                    "delivered_sim_ms": 10_000,
                    "reported_stage": "PRECHECK",
                    "heartbeat": True,
                    "terminal_report": False,
                },
            )
            assert "RESOURCE_LIMIT" not in _event_types(after["events"])
            assert "SESSION_FINISHED" not in _event_types(after["events"])
            assert len(after["telemetry"]) == 4
            _assert_prefix_unchanged(before, after)
            _assert_contiguous_event_ids(after["events"])

    _run(scenario())


def test_tick_at_n_minus_two_executes_and_then_writes_the_reserved_limit(
    limits_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, _epoch, runtime = await _started_session(pool, limits=TICK_BUDGET)
            await _advance_to_sim(pool, runtime, until_sim=14_000, limits=TICK_BUDGET)
            before = await _read_session(pool, session_id)
            assert before["runner"]["last_event_id"] == TICK_LIMIT - 2 == 11
            assert before["runner"]["sim_ms"] == 14_000
            assert len(before["events"]) == 11

            written = await commit_next_tick(pool, runtime, limits=TICK_BUDGET)
            assert written.finished is True
            assert written.last_event_id == TICK_LIMIT == 13
            after = await _read_session(pool, session_id)
            # The tick itself fits and runs: clock, sample, checkpoint and its normal
            # event at N-1 are all committed.
            assert after["runner"]["sim_ms"] == 15_000
            assert len(after["telemetry"]) == 5
            assert after["telemetry"][-1]["source_sim_ms"] == 15_000
            assert after["checkpoint"]["sim_ms"] == 15_000
            assert after["checkpoint"]["last_event_id"] == 12
            # ... and the same transaction uses the reserved row for RESOURCE_LIMIT.
            assert _event_types(after["events"])[-2:] == ["TELEMETRY_RECEIVED", "RESOURCE_LIMIT"]
            assert after["events"][-2]["event_id"] == 12
            assert after["events"][-2]["sim_ms"] == 15_000
            assert after["runner"]["last_event_id"] == 13
            _assert_finished_by_limit(after["runner"], last_event_id=13, sim_ms=15_000)
            _assert_resource_limit_event(
                after["events"][-1],
                event_id=13,
                sim_ms=15_000,
                resource="event_rows",
                limit=TICK_LIMIT,
                observed_outcome="UNCONFIRMED",
            )
            assert "SESSION_FINISHED" not in _event_types(after["events"])
            assert after["truth"] == before["truth"]
            assert after["vehicle"] == before["vehicle"]
            assert after["summary"] == {**before["summary"], "observed_outcome": "UNCONFIRMED"}
            _assert_prefix_unchanged(before, after)
            _assert_contiguous_event_ids(after["events"])

    _run(scenario())


def test_tick_at_n_minus_one_is_not_executed_and_only_the_limit_is_written(
    limits_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, _epoch, runtime = await _started_session(pool, limits=TICK_BUDGET)
            await _fill_events_to(pool, session_id, TICK_LIMIT - 1)
            before = await _read_session(pool, session_id)
            assert before["runner"]["last_event_id"] == TICK_LIMIT - 1 == 12
            assert len(before["events"]) == 12
            assert before["runner"]["sim_ms"] == 0

            # The next tick plans a stage transition, a telemetry event and an
            # assessment: it cannot fit below the reserved row, so it must not execute.
            written = await commit_next_tick(pool, runtime, limits=TICK_BUDGET)
            assert written.finished is True
            assert written.last_event_id == TICK_LIMIT == 13
            after = await _read_session(pool, session_id)
            assert after["runner"]["sim_ms"] == before["runner"]["sim_ms"] == 0
            assert after["telemetry"] == before["telemetry"]
            assert after["findings"] == before["findings"]
            assert after["checkpoint"] == before["checkpoint"]
            assert after["transitions"] == before["transitions"] == []
            assert after["findings"] == before["findings"] == []
            assert after["truth"] == before["truth"]
            assert after["vehicle"] == before["vehicle"]
            assert _event_types(after["events"]) == [
                *_event_types(before["events"]),
                "RESOURCE_LIMIT",
            ]
            _assert_prefix_unchanged(before, after)
            _assert_contiguous_event_ids(after["events"])
            _assert_finished_by_limit(after["runner"], last_event_id=13, sim_ms=0)
            _assert_resource_limit_event(
                after["events"][-1],
                event_id=13,
                sim_ms=0,
                resource="event_rows",
                limit=TICK_LIMIT,
                observed_outcome="UNCONFIRMED",
            )
            assert after["summary"] == {**before["summary"], "observed_outcome": "UNCONFIRMED"}
            assert "SESSION_FINISHED" not in _event_types(after["events"])

    _run(scenario())


def test_three_event_tick_at_n_minus_four_fits_and_then_finishes(
    limits_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, _epoch, runtime = await _started_session(pool, limits=TICK_BUDGET)
            await _fill_events_to(pool, session_id, TICK_LIMIT - 4)
            before = await _read_session(pool, session_id)
            assert before["runner"]["last_event_id"] == 9
            assert before["runner"]["sim_ms"] == 0

            # The tick to sim 1,000 writes STAGE_CHANGED, TELEMETRY and the changed
            # assessment: 9 + 3 = N-1.
            written = await commit_next_tick(pool, runtime, limits=TICK_BUDGET)
            assert written.finished is True
            after = await _read_session(pool, session_id)
            assert after["runner"]["sim_ms"] == 1_000
            assert len(after["telemetry"]) == 2
            assert after["checkpoint"]["sim_ms"] == 1_000
            assert after["checkpoint"]["last_event_id"] == 12
            assert _event_types(after["events"])[-4:] == [
                "STAGE_CHANGED",
                "TELEMETRY_RECEIVED",
                "ASSESSMENT_CHANGED",
                "RESOURCE_LIMIT",
            ]
            assert [event["event_id"] for event in after["events"][-4:]] == [10, 11, 12, 13]
            assert after["events"][-4]["sim_ms"] == 1_000
            assert after["events"][-4]["visibility"] == "PRIVATE"
            assert after["events"][-3]["sim_ms"] == 1_000
            assert after["events"][-3]["visibility"] == "OBSERVED"
            assert after["events"][-2]["visibility"] == "OBSERVED"
            assert after["events"][-2]["schema_version"] == 1
            assert len(after["transitions"]) == 1
            assert after["transitions"][0]["event_id"] == 10
            _assert_finished_by_limit(after["runner"], last_event_id=13, sim_ms=1_000)
            _assert_resource_limit_event(
                after["events"][-1],
                event_id=13,
                sim_ms=1_000,
                resource="event_rows",
                limit=TICK_LIMIT,
                observed_outcome="UNCONFIRMED",
            )
            assert "SESSION_FINISHED" not in _event_types(after["events"])
            _assert_prefix_unchanged(before, after)
            _assert_contiguous_event_ids(after["events"])

    _run(scenario())


def test_three_event_tick_that_does_not_fit_below_the_reserved_row_is_not_executed(
    limits_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, _epoch, runtime = await _started_session(pool, limits=TICK_BUDGET)
            await _fill_events_to(pool, session_id, TICK_LIMIT - 2)
            before = await _read_session(pool, session_id)
            assert before["runner"]["last_event_id"] == 11

            # Three events at L = N-2 would occupy N-1, N and N+1: the tick is not
            # executed and only RESOURCE_LIMIT is written, at L + 1 = N-1 (not at N).
            written = await commit_next_tick(pool, runtime, limits=TICK_BUDGET)
            assert written.finished is True
            assert written.last_event_id == 12
            after = await _read_session(pool, session_id)
            assert after["runner"]["sim_ms"] == before["runner"]["sim_ms"] == 0
            assert after["telemetry"] == before["telemetry"]
            assert after["findings"] == before["findings"]
            assert after["checkpoint"] == before["checkpoint"]
            assert after["transitions"] == []
            assert _event_types(after["events"]) == [
                *_event_types(before["events"]),
                "RESOURCE_LIMIT",
            ]
            assert after["events"][-1]["event_id"] == 12 == TICK_LIMIT - 1
            _assert_prefix_unchanged(before, after)
            _assert_contiguous_event_ids(after["events"])
            _assert_finished_by_limit(after["runner"], last_event_id=12, sim_ms=0)
            _assert_resource_limit_event(
                after["events"][-1],
                event_id=12,
                sim_ms=0,
                resource="event_rows",
                limit=TICK_LIMIT,
                observed_outcome="UNCONFIRMED",
            )
            assert after["summary"] == {**before["summary"], "observed_outcome": "UNCONFIRMED"}
            assert "SESSION_FINISHED" not in _event_types(after["events"])

    _run(scenario())


# --------------------------------------------------------------------------------------
# Event-row budget: every command at L = N-3, N-2, N-1
# --------------------------------------------------------------------------------------

BOUNDARIES = pytest.mark.parametrize(
    "last_event_id",
    [EVENT_LIMIT - 3, EVENT_LIMIT - 2, EVENT_LIMIT - 1],
    ids=["n_minus_3", "n_minus_2", "n_minus_1"],
)


def _assert_event_limit_tail(
    before: Mapping[str, Any], after: Mapping[str, Any], *, expected_tail: Sequence[str]
) -> None:
    assert _event_types(after["events"]) == [
        *_event_types(before["events"]),
        *expected_tail,
    ]
    _assert_prefix_unchanged(before, after)
    _assert_contiguous_event_ids(after["events"])
    assert "SESSION_FINISHED" not in _event_types(after["events"])


@BOUNDARIES
def test_pause_command_event_budget_at_n_minus_three_two_and_one(
    limits_urls: DatabaseUrls, last_event_id: int
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, epoch, _runtime = await _started_session(pool, limits=BUDGET)
            await _fill_events_to(pool, session_id, last_event_id)
            before = await _read_session(pool, session_id)
            assert before["runner"]["runner_state"] == "RUNNING"

            outcome = await pause_session_transaction(
                pool, session_id=session_id, owner_epoch=epoch, limits=BUDGET
            )
            after = await _read_session(pool, session_id)
            assert outcome.changed is True
            assert after["runner"]["runner_state"] == outcome.state.state.value
            assert after["runner"]["last_event_id"] == outcome.state.last_event_id
            assert after["truth"] == before["truth"]
            assert after["vehicle"] == before["vehicle"]
            assert after["telemetry"] == before["telemetry"]
            assert after["findings"] == before["findings"]

            if last_event_id == EVENT_LIMIT - 3:
                # The pause fits and leaves L = N-2: still alive and paused.
                _assert_event_limit_tail(before, after, expected_tail=["SESSION_PAUSED"])
                _assert_event(
                    after["events"][-1],
                    event_type="SESSION_PAUSED",
                    event_id=8,
                    sim_ms=0,
                    payload={"reason": "OPERATOR"},
                )
                assert outcome.state.state is RunnerStatus.OPERATOR_PAUSED
                assert after["runner"]["runner_state"] == "OPERATOR_PAUSED"
                assert after["runner"]["pause_reason"] == "OPERATOR"
                assert after["runner"]["stop_reason"] is None
                assert after["runner"]["last_event_id"] <= EVENT_LIMIT - 2
                assert after["summary"]["observed_outcome"] == "PENDING"
            elif last_event_id == EVENT_LIMIT - 2:
                # The pause fits exactly up to N-1; the same transaction then ends the
                # session with RESOURCE_LIMIT at N and the answer is the real FINISHED.
                _assert_event_limit_tail(
                    before, after, expected_tail=["SESSION_PAUSED", "RESOURCE_LIMIT"]
                )
                _assert_event(
                    after["events"][-2],
                    event_type="SESSION_PAUSED",
                    event_id=9,
                    sim_ms=0,
                    payload={"reason": "OPERATOR"},
                )
                _assert_resource_limit_event(
                    after["events"][-1],
                    event_id=10,
                    sim_ms=0,
                    resource="event_rows",
                    limit=EVENT_LIMIT,
                    observed_outcome="UNCONFIRMED",
                )
                assert outcome.state.state is RunnerStatus.FINISHED
                _assert_finished_by_limit(after["runner"], last_event_id=10, sim_ms=0)
                assert after["summary"]["observed_outcome"] == "UNCONFIRMED"
            else:
                # Only the reserved row was left: the pause is not executed and only
                # RESOURCE_LIMIT at N is written; no SESSION_PAUSED appears.
                _assert_event_limit_tail(before, after, expected_tail=["RESOURCE_LIMIT"])
                _assert_resource_limit_event(
                    after["events"][-1],
                    event_id=10,
                    sim_ms=0,
                    resource="event_rows",
                    limit=EVENT_LIMIT,
                    observed_outcome="UNCONFIRMED",
                )
                assert outcome.state.state is RunnerStatus.FINISHED
                assert "SESSION_PAUSED" not in _event_types(after["events"])
                _assert_finished_by_limit(after["runner"], last_event_id=10, sim_ms=0)
                assert after["summary"]["observed_outcome"] == "UNCONFIRMED"
            assert ("RESOURCE_LIMIT" in _event_types(after["events"])) == (
                last_event_id != EVENT_LIMIT - 3
            )

    _run(scenario())


@BOUNDARIES
def test_resume_command_event_budget_at_n_minus_three_two_and_one(
    limits_urls: DatabaseUrls, last_event_id: int
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, epoch, _runtime = await _started_session(pool, limits=BUDGET)
            paused = await pause_session_transaction(
                pool, session_id=session_id, owner_epoch=epoch, limits=BUDGET
            )
            assert paused.state.state is RunnerStatus.OPERATOR_PAUSED
            await _fill_events_to(pool, session_id, last_event_id)
            before = await _read_session(pool, session_id)
            assert before["runner"]["runner_state"] == "OPERATOR_PAUSED"

            state = await resume_session_transaction(
                pool, session_id=session_id, owner_epoch=epoch, limits=BUDGET
            )
            after = await _read_session(pool, session_id)
            assert after["runner"]["runner_state"] == state.state.value
            assert after["runner"]["last_event_id"] == state.last_event_id
            assert after["truth"] == before["truth"]
            assert after["vehicle"] == before["vehicle"]
            assert after["telemetry"] == before["telemetry"]
            assert after["findings"] == before["findings"]

            if last_event_id == EVENT_LIMIT - 3:
                _assert_event_limit_tail(before, after, expected_tail=["SESSION_RESUMED"])
                _assert_event(
                    after["events"][-1],
                    event_type="SESSION_RESUMED",
                    event_id=8,
                    sim_ms=0,
                    payload={"speed": "instant", "engine_version": ENGINE_VERSION},
                    schema_version=2,
                )
                assert state.state is RunnerStatus.RUNNING
                assert after["runner"]["runner_state"] == "RUNNING"
                assert after["runner"]["pause_reason"] is None
                assert after["runner"]["stop_reason"] is None
                assert after["runner"]["owner_epoch"] == epoch
                assert after["runner"]["last_event_id"] <= EVENT_LIMIT - 2
                assert after["summary"]["observed_outcome"] == "PENDING"
            elif last_event_id == EVENT_LIMIT - 2:
                _assert_event_limit_tail(
                    before, after, expected_tail=["SESSION_RESUMED", "RESOURCE_LIMIT"]
                )
                _assert_event(
                    after["events"][-2],
                    event_type="SESSION_RESUMED",
                    event_id=9,
                    sim_ms=0,
                    payload={"speed": "instant", "engine_version": ENGINE_VERSION},
                    schema_version=2,
                )
                _assert_resource_limit_event(
                    after["events"][-1],
                    event_id=10,
                    sim_ms=0,
                    resource="event_rows",
                    limit=EVENT_LIMIT,
                    observed_outcome="UNCONFIRMED",
                )
                assert state.state is RunnerStatus.FINISHED
                _assert_finished_by_limit(after["runner"], last_event_id=10, sim_ms=0)
                assert after["runner"]["owner_epoch"] == epoch
                assert after["summary"]["observed_outcome"] == "UNCONFIRMED"
            else:
                _assert_event_limit_tail(before, after, expected_tail=["RESOURCE_LIMIT"])
                _assert_resource_limit_event(
                    after["events"][-1],
                    event_id=10,
                    sim_ms=0,
                    resource="event_rows",
                    limit=EVENT_LIMIT,
                    observed_outcome="UNCONFIRMED",
                )
                assert state.state is RunnerStatus.FINISHED
                assert "SESSION_RESUMED" not in _event_types(after["events"])
                _assert_finished_by_limit(after["runner"], last_event_id=10, sim_ms=0)
                assert after["summary"]["observed_outcome"] == "UNCONFIRMED"

    _run(scenario())


@BOUNDARIES
def test_speed_change_command_event_budget_at_n_minus_three_two_and_one(
    limits_urls: DatabaseUrls, last_event_id: int
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, epoch, _runtime = await _started_session(pool, speed=1, limits=BUDGET)
            await _fill_events_to(pool, session_id, last_event_id)
            before = await _read_session(pool, session_id)
            assert before["runner"]["speed"] == "1"

            outcome = await set_speed_transaction(
                pool, session_id=session_id, owner_epoch=epoch, speed=5, limits=BUDGET
            )
            after = await _read_session(pool, session_id)
            assert after["runner"]["runner_state"] == outcome.state.state.value
            assert after["runner"]["last_event_id"] == outcome.state.last_event_id
            assert after["truth"] == before["truth"]
            assert after["vehicle"] == before["vehicle"]
            assert after["telemetry"] == before["telemetry"]
            assert after["findings"] == before["findings"]

            if last_event_id == EVENT_LIMIT - 3:
                _assert_event_limit_tail(before, after, expected_tail=["SPEED_CHANGED"])
                _assert_event(
                    after["events"][-1],
                    event_type="SPEED_CHANGED",
                    event_id=8,
                    sim_ms=0,
                    payload={"old_speed": 1, "new_speed": 5},
                )
                assert outcome.state.state is RunnerStatus.RUNNING
                assert after["runner"]["runner_state"] == "RUNNING"
                assert after["runner"]["speed"] == "5"
                assert after["runner"]["stop_reason"] is None
                assert after["runner"]["last_event_id"] <= EVENT_LIMIT - 2
                assert after["summary"]["observed_outcome"] == "PENDING"
            elif last_event_id == EVENT_LIMIT - 2:
                _assert_event_limit_tail(
                    before, after, expected_tail=["SPEED_CHANGED", "RESOURCE_LIMIT"]
                )
                _assert_event(
                    after["events"][-2],
                    event_type="SPEED_CHANGED",
                    event_id=9,
                    sim_ms=0,
                    payload={"old_speed": 1, "new_speed": 5},
                )
                _assert_resource_limit_event(
                    after["events"][-1],
                    event_id=10,
                    sim_ms=0,
                    resource="event_rows",
                    limit=EVENT_LIMIT,
                    observed_outcome="UNCONFIRMED",
                )
                assert outcome.state.state is RunnerStatus.FINISHED
                # The speed change was executed before the reserved row ended the session.
                assert after["runner"]["speed"] == "5"
                _assert_finished_by_limit(after["runner"], last_event_id=10, sim_ms=0)
                assert after["summary"]["observed_outcome"] == "UNCONFIRMED"
            else:
                _assert_event_limit_tail(before, after, expected_tail=["RESOURCE_LIMIT"])
                _assert_resource_limit_event(
                    after["events"][-1],
                    event_id=10,
                    sim_ms=0,
                    resource="event_rows",
                    limit=EVENT_LIMIT,
                    observed_outcome="UNCONFIRMED",
                )
                assert outcome.state.state is RunnerStatus.FINISHED
                # The speed change was not executed: the stored speed is unchanged.
                assert after["runner"]["speed"] == "1"
                assert "SPEED_CHANGED" not in _event_types(after["events"])
                _assert_finished_by_limit(after["runner"], last_event_id=10, sim_ms=0)
                assert after["summary"]["observed_outcome"] == "UNCONFIRMED"

    _run(scenario())


@BOUNDARIES
def test_cancel_command_event_budget_at_n_minus_three_two_and_one(
    limits_urls: DatabaseUrls, last_event_id: int
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, epoch, _runtime = await _started_session(pool, limits=BUDGET)
            await _fill_events_to(pool, session_id, last_event_id)
            before = await _read_session(pool, session_id)

            outcome = await cancel_session_transaction(
                pool, session_id=session_id, owner_epoch=epoch
            )
            after = await _read_session(pool, session_id)
            # Cancel always writes its own event at L + 1 and never RESOURCE_LIMIT,
            # including at L = N-1 where that event lands on row N.
            _assert_event_limit_tail(before, after, expected_tail=["SESSION_CANCELLED"])
            _assert_event(
                after["events"][-1],
                event_type="SESSION_CANCELLED",
                event_id=last_event_id + 1,
                sim_ms=0,
                payload={},
            )
            assert outcome.changed is True
            assert outcome.state.state is RunnerStatus.CANCELLED
            assert after["runner"]["runner_state"] == "CANCELLED"
            assert after["runner"]["stop_reason"] == "CANCELLED"
            assert after["runner"]["pause_reason"] is None
            assert after["runner"]["finished_at"] is not None
            assert after["runner"]["last_event_id"] == last_event_id + 1
            assert "RESOURCE_LIMIT" not in _event_types(after["events"])
            assert after["summary"]["observed_outcome"] == "PENDING"
            assert after["truth"] == before["truth"]
            assert after["vehicle"] == before["vehicle"]

    _run(scenario())


@BOUNDARIES
def test_takeover_event_budget_at_n_minus_three_two_and_one(
    limits_urls: DatabaseUrls, last_event_id: int
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, epoch, _runtime = await _started_session(pool, limits=BUDGET)
            await _fill_events_to(pool, session_id, last_event_id)
            before = await _read_session(pool, session_id)

            new_epoch = await take_over(pool, RestartReason.BACKEND_RESTART, limits=BUDGET)
            after = await _read_session(pool, session_id)
            assert new_epoch == epoch + 1
            assert after["runner"]["owner_epoch"] == new_epoch
            assert after["truth"] == before["truth"]
            assert after["vehicle"] == before["vehicle"]
            assert after["telemetry"] == before["telemetry"]
            assert after["findings"] == before["findings"]

            if last_event_id == EVENT_LIMIT - 3:
                # The restart pause fits and leaves a living RESTART_PAUSED session at N-2.
                _assert_event_limit_tail(before, after, expected_tail=["RESTART_PAUSED"])
                _assert_event(
                    after["events"][-1],
                    event_type="RESTART_PAUSED",
                    event_id=8,
                    sim_ms=0,
                    payload={"reason": "BACKEND_RESTART", "previous_state": "RUNNING"},
                )
                assert after["runner"]["runner_state"] == "RESTART_PAUSED"
                assert after["runner"]["pause_reason"] == "BACKEND_RESTART"
                assert after["runner"]["stop_reason"] is None
                assert after["runner"]["last_event_id"] <= EVENT_LIMIT - 2
                assert after["summary"]["observed_outcome"] == "PENDING"
            elif last_event_id == EVENT_LIMIT - 2:
                # RESTART_PAUSED at N-1 and RESOURCE_LIMIT at N in the same takeover.
                _assert_event_limit_tail(
                    before, after, expected_tail=["RESTART_PAUSED", "RESOURCE_LIMIT"]
                )
                _assert_event(
                    after["events"][-2],
                    event_type="RESTART_PAUSED",
                    event_id=9,
                    sim_ms=0,
                    payload={"reason": "BACKEND_RESTART", "previous_state": "RUNNING"},
                )
                _assert_resource_limit_event(
                    after["events"][-1],
                    event_id=10,
                    sim_ms=0,
                    resource="event_rows",
                    limit=EVENT_LIMIT,
                    observed_outcome="UNCONFIRMED",
                )
                _assert_finished_by_limit(after["runner"], last_event_id=10, sim_ms=0)
                assert after["summary"]["observed_outcome"] == "UNCONFIRMED"
            else:
                # Only RESOURCE_LIMIT at N: the restart pause itself is not written.
                _assert_event_limit_tail(before, after, expected_tail=["RESOURCE_LIMIT"])
                _assert_resource_limit_event(
                    after["events"][-1],
                    event_id=10,
                    sim_ms=0,
                    resource="event_rows",
                    limit=EVENT_LIMIT,
                    observed_outcome="UNCONFIRMED",
                )
                assert "RESTART_PAUSED" not in _event_types(after["events"])
                _assert_finished_by_limit(after["runner"], last_event_id=10, sim_ms=0)
                assert after["summary"]["observed_outcome"] == "UNCONFIRMED"

    _run(scenario())


@pytest.mark.parametrize(
    ("last_event_id", "lowered"),
    [(EVENT_LIMIT - 3, False), (EVENT_LIMIT - 2, False), (EVENT_LIMIT - 1, False), (12, True)],
    ids=["n_minus_3", "n_minus_2", "n_minus_1", "lowered_below_stored"],
)
def test_task_pause_restart_event_budget_at_n_minus_three_two_and_one(
    limits_urls: DatabaseUrls, last_event_id: int, lowered: bool
) -> None:
    """The runner's own RESTART_PAUSED (task pause) obeys the same event budget."""

    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, epoch, _runtime = await _started_session(pool, limits=BUDGET)
            await _fill_events_to(pool, session_id, last_event_id)
            before = await _read_session(pool, session_id)

            paused = await mark_restart_paused(
                pool,
                session_id=session_id,
                owner_epoch=epoch,
                reason=RestartReason.BACKEND_RESTART,
                limits=Limits(max_event_rows=EVENT_LIMIT),
            )
            after = await _read_session(pool, session_id)
            assert paused is True
            assert after["truth"] == before["truth"]
            assert after["vehicle"] == before["vehicle"]
            assert after["telemetry"] == before["telemetry"]
            assert after["findings"] == before["findings"]
            assert after["transitions"] == before["transitions"]

            if last_event_id == EVENT_LIMIT - 3:
                # The reason event fits at N-2: a living RESTART_PAUSED session.
                _assert_event_limit_tail(before, after, expected_tail=["RESTART_PAUSED"])
                _assert_event(
                    after["events"][-1],
                    event_type="RESTART_PAUSED",
                    event_id=8,
                    sim_ms=0,
                    payload={"reason": "BACKEND_RESTART", "previous_state": "RUNNING"},
                )
                assert after["runner"]["runner_state"] == "RESTART_PAUSED"
                assert after["runner"]["pause_reason"] == "BACKEND_RESTART"
                assert after["runner"]["stop_reason"] is None
                assert after["runner"]["last_event_id"] == 8
                assert after["summary"]["observed_outcome"] == "PENDING"
            elif last_event_id == EVENT_LIMIT - 2:
                # The reason event is written at N-1 and the reserved row finishes it.
                _assert_event_limit_tail(
                    before, after, expected_tail=["RESTART_PAUSED", "RESOURCE_LIMIT"]
                )
                _assert_event(
                    after["events"][-2],
                    event_type="RESTART_PAUSED",
                    event_id=9,
                    sim_ms=0,
                    payload={"reason": "BACKEND_RESTART", "previous_state": "RUNNING"},
                )
                _assert_resource_limit_event(
                    after["events"][-1],
                    event_id=10,
                    sim_ms=0,
                    resource="event_rows",
                    limit=EVENT_LIMIT,
                    observed_outcome="UNCONFIRMED",
                )
                _assert_finished_by_limit(after["runner"], last_event_id=10, sim_ms=0)
                assert after["summary"]["observed_outcome"] == "UNCONFIRMED"
            else:
                # N-1 or a limit lowered below the stored rows: no reason event is
                # written into an impossible budget; only RESOURCE_LIMIT at last+1.
                _assert_event_limit_tail(before, after, expected_tail=["RESOURCE_LIMIT"])
                expected_id = 13 if lowered else 10
                assert after["events"][-1]["event_id"] == expected_id
                _assert_resource_limit_event(
                    after["events"][-1],
                    event_id=expected_id,
                    sim_ms=0,
                    resource="event_rows",
                    limit=EVENT_LIMIT,
                    observed_outcome="UNCONFIRMED",
                )
                assert "RESTART_PAUSED" not in _event_types(after["events"])
                _assert_finished_by_limit(after["runner"], last_event_id=expected_id, sim_ms=0)
                assert after["summary"]["observed_outcome"] == "UNCONFIRMED"

    _run(scenario())


# A start writes three events: SESSION_STARTED, the t=0 telemetry and the first
# assessment.  The fitting boundary is therefore N-4, not N-3.
START_BOUNDARIES = pytest.mark.parametrize(
    "last_event_id",
    [EVENT_LIMIT - 4, EVENT_LIMIT - 3, EVENT_LIMIT - 2, EVENT_LIMIT - 1],
    ids=["n_minus_4", "n_minus_3", "n_minus_2", "n_minus_1"],
)


@START_BOUNDARIES
def test_start_command_event_budget_at_n_minus_four_three_two_and_one(
    limits_urls: DatabaseUrls, last_event_id: int
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            epoch = await _ownership_epoch(pool)
            session_id = await _create_session(pool, limits=BUDGET)
            await _fill_events_to(pool, session_id, last_event_id)
            before = await _read_session(pool, session_id)
            assert before["runner"]["runner_state"] == "CREATED"
            assert len(before["events"]) == last_event_id

            loaded = await start_session_transaction(
                pool, session_id=session_id, owner_epoch=epoch, limits=BUDGET
            )
            after = await _read_session(pool, session_id)
            assert after["runner"]["runner_state"] == loaded.runner.state.value
            assert after["runner"]["last_event_id"] == loaded.runner.last_event_id
            assert after["truth"] == before["truth"]
            assert after["vehicle"] == before["vehicle"]
            assert after["findings"] == before["findings"] == []

            if last_event_id == EVENT_LIMIT - 4:
                # The three start events fit exactly up to N-1, then the same
                # transaction ends the session with RESOURCE_LIMIT at N.
                _assert_event_limit_tail(
                    before,
                    after,
                    expected_tail=[
                        "SESSION_STARTED",
                        "TELEMETRY_RECEIVED",
                        "ASSESSMENT_CHANGED",
                        "RESOURCE_LIMIT",
                    ],
                )
                _assert_event(
                    after["events"][-4],
                    event_type="SESSION_STARTED",
                    event_id=7,
                    sim_ms=0,
                    payload={"speed": "instant", "engine_version": ENGINE_VERSION},
                    schema_version=2,
                )
                assert after["events"][-3]["event_id"] == 8
                assert after["events"][-3]["visibility"] == "OBSERVED"
                assert after["events"][-2]["event_id"] == 9
                assert after["events"][-2]["event_type"] == "ASSESSMENT_CHANGED"
                assert after["events"][-2]["visibility"] == "OBSERVED"
                _assert_resource_limit_event(
                    after["events"][-1],
                    event_id=10,
                    sim_ms=0,
                    resource="event_rows",
                    limit=EVENT_LIMIT,
                    observed_outcome="UNCONFIRMED",
                )
                assert loaded.runtime is None
                _assert_finished_by_limit(after["runner"], last_event_id=10, sim_ms=0)
                assert after["runner"]["owner_epoch"] == epoch
                assert after["runner"]["started_at"] is not None
                assert after["checkpoint"] is not None
                assert after["checkpoint"]["sim_ms"] == 0
                assert len(after["telemetry"]) == 1
                assert after["summary"]["observed_outcome"] == "UNCONFIRMED"
            elif last_event_id == EVENT_LIMIT - 3:
                # The start events do not fit below the reserved row: the start is not
                # executed and only RESOURCE_LIMIT is written at L + 1 = N-2.
                _assert_event_limit_tail(before, after, expected_tail=["RESOURCE_LIMIT"])
                _assert_resource_limit_event(
                    after["events"][-1],
                    event_id=8,
                    sim_ms=0,
                    resource="event_rows",
                    limit=EVENT_LIMIT,
                    observed_outcome="UNCONFIRMED",
                )
                assert loaded.runtime is None
                assert "SESSION_STARTED" not in _event_types(after["events"])
                _assert_finished_by_limit(after["runner"], last_event_id=8, sim_ms=0)
                assert after["runner"]["owner_epoch"] == epoch
                assert after["runner"]["started_at"] is None
                assert after["checkpoint"] is None
                assert after["telemetry"] == []
                assert after["summary"]["observed_outcome"] == "UNCONFIRMED"
            elif last_event_id == EVENT_LIMIT - 2:
                _assert_event_limit_tail(before, after, expected_tail=["RESOURCE_LIMIT"])
                _assert_resource_limit_event(
                    after["events"][-1],
                    event_id=9,
                    sim_ms=0,
                    resource="event_rows",
                    limit=EVENT_LIMIT,
                    observed_outcome="UNCONFIRMED",
                )
                assert loaded.runtime is None
                assert "SESSION_STARTED" not in _event_types(after["events"])
                _assert_finished_by_limit(after["runner"], last_event_id=9, sim_ms=0)
                assert after["runner"]["owner_epoch"] == epoch
                assert after["runner"]["started_at"] is None
                assert after["checkpoint"] is None
                assert after["telemetry"] == []
                assert after["summary"]["observed_outcome"] == "UNCONFIRMED"
            else:
                _assert_event_limit_tail(before, after, expected_tail=["RESOURCE_LIMIT"])
                _assert_resource_limit_event(
                    after["events"][-1],
                    event_id=10,
                    sim_ms=0,
                    resource="event_rows",
                    limit=EVENT_LIMIT,
                    observed_outcome="UNCONFIRMED",
                )
                assert loaded.runtime is None
                assert "SESSION_STARTED" not in _event_types(after["events"])
                _assert_finished_by_limit(after["runner"], last_event_id=10, sim_ms=0)
                assert after["runner"]["owner_epoch"] == epoch
                assert after["runner"]["started_at"] is None
                assert after["checkpoint"] is None
                assert after["telemetry"] == []
                assert after["summary"]["observed_outcome"] == "UNCONFIRMED"

    _run(scenario())


# --------------------------------------------------------------------------------------
# A lowered limit below the rows already stored
# --------------------------------------------------------------------------------------


def test_a_lowered_event_limit_ends_the_next_tick_without_running_it(
    limits_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, _epoch, runtime = await _started_session(pool)
            await _advance_to_sim(pool, runtime, until_sim=14_000)
            await _fill_events_to(pool, session_id, 12, sim_ms=14_000)
            before = await _read_session(pool, session_id)
            assert before["runner"]["last_event_id"] == 12
            assert len(before["events"]) == 12
            assert before["runner"]["sim_ms"] == 14_000
            assert len(before["telemetry"]) == 4

            lowered = Limits(max_event_rows=EVENT_LIMIT)
            written = await commit_next_tick(pool, runtime, limits=lowered)
            assert written.finished is True
            assert written.last_event_id == 13
            after = await _read_session(pool, session_id)
            # Already above the lowered budget: the telemetry-bearing tick is not run.
            assert after["runner"]["sim_ms"] == 14_000
            assert len(after["telemetry"]) == 4
            assert after["telemetry"] == before["telemetry"]
            assert after["findings"] == before["findings"]
            assert after["checkpoint"] == before["checkpoint"]
            assert after["transitions"] == before["transitions"]
            # Nothing already stored was deleted, and the next id is 12 + 1 (above N).
            _assert_event_limit_tail(before, after, expected_tail=["RESOURCE_LIMIT"])
            assert after["events"][-1]["event_id"] == 13 > EVENT_LIMIT
            _assert_finished_by_limit(after["runner"], last_event_id=13, sim_ms=14_000)
            _assert_resource_limit_event(
                after["events"][-1],
                event_id=13,
                sim_ms=14_000,
                resource="event_rows",
                limit=EVENT_LIMIT,
                observed_outcome="UNCONFIRMED",
            )
            assert after["summary"] == {**before["summary"], "observed_outcome": "UNCONFIRMED"}
            assert after["truth"] == before["truth"]
            assert after["vehicle"] == before["vehicle"]

    _run(scenario())


@pytest.mark.parametrize(
    ("command", "expected_event"),
    [
        ("pause", "SESSION_PAUSED"),
        ("speed", "SPEED_CHANGED"),
        ("resume", "SESSION_RESUMED"),
        ("takeover", "RESTART_PAUSED"),
    ],
)
def test_a_lowered_event_limit_ends_the_next_command_at_its_next_event(
    limits_urls: DatabaseUrls, command: str, expected_event: str
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, epoch, _runtime = await _started_session(pool)
            if command == "resume":
                paused = await pause_session_transaction(
                    pool, session_id=session_id, owner_epoch=epoch
                )
                assert paused.state.state is RunnerStatus.OPERATOR_PAUSED
            await _fill_events_to(pool, session_id, 12)
            before = await _read_session(pool, session_id)
            assert before["runner"]["last_event_id"] == 12
            lowered = Limits(max_event_rows=EVENT_LIMIT)

            if command == "pause":
                await pause_session_transaction(
                    pool, session_id=session_id, owner_epoch=epoch, limits=lowered
                )
            elif command == "speed":
                await set_speed_transaction(
                    pool, session_id=session_id, owner_epoch=epoch, speed=5, limits=lowered
                )
            elif command == "resume":
                await resume_session_transaction(
                    pool, session_id=session_id, owner_epoch=epoch, limits=lowered
                )
            else:
                await take_over(pool, RestartReason.BACKEND_RESTART, limits=lowered)

            after = await _read_session(pool, session_id)
            # The normal event is not written; RESOURCE_LIMIT is appended at last + 1.
            assert expected_event not in _event_types(after["events"])
            assert _event_types(after["events"]) == [
                *_event_types(before["events"]),
                "RESOURCE_LIMIT",
            ]
            _assert_prefix_unchanged(before, after)
            _assert_contiguous_event_ids(after["events"])
            assert after["events"][-1]["event_id"] == 13 > EVENT_LIMIT
            assert after["runner"]["last_event_id"] == 13
            _assert_finished_by_limit(after["runner"], last_event_id=13, sim_ms=0)
            _assert_resource_limit_event(
                after["events"][-1],
                event_id=13,
                sim_ms=0,
                resource="event_rows",
                limit=EVENT_LIMIT,
                observed_outcome="UNCONFIRMED",
            )
            assert after["summary"] == {**before["summary"], "observed_outcome": "UNCONFIRMED"}
            assert after["truth"] == before["truth"]
            assert after["vehicle"] == before["vehicle"]
            assert after["telemetry"] == before["telemetry"]
            assert after["findings"] == before["findings"]
            assert after["transitions"] == before["transitions"]
            assert "SESSION_FINISHED" not in _event_types(after["events"])
            if command == "speed":
                # The speed change never happened.
                assert after["runner"]["speed"] == before["runner"]["speed"] == "instant"
            if command == "takeover":
                assert after["runner"]["owner_epoch"] == before["runner"]["owner_epoch"] + 1
            if command == "resume":
                assert after["runner"]["pause_reason"] is None

    _run(scenario())


def test_a_lowered_event_limit_cancel_still_writes_its_own_event_and_deletes_nothing(
    limits_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, epoch, _runtime = await _started_session(pool)
            await _fill_events_to(pool, session_id, 12)
            before = await _read_session(pool, session_id)
            assert before["runner"]["last_event_id"] == 12
            assert before["runner"]["runner_state"] == "RUNNING"

            outcome = await cancel_session_transaction(
                pool, session_id=session_id, owner_epoch=epoch
            )
            after = await _read_session(pool, session_id)
            assert outcome.state.state is RunnerStatus.CANCELLED
            assert after["runner"]["runner_state"] == "CANCELLED"
            assert after["runner"]["stop_reason"] == "CANCELLED"
            assert after["runner"]["last_event_id"] == 13
            assert after["runner"]["finished_at"] is not None
            # Cancel always fits its own event at last + 1 (above the lowered N) and
            # never writes RESOURCE_LIMIT or deletes earlier rows.
            _assert_event_limit_tail(before, after, expected_tail=["SESSION_CANCELLED"])
            assert after["events"][-1]["event_id"] == 13 > EVENT_LIMIT
            _assert_event(
                after["events"][-1],
                event_type="SESSION_CANCELLED",
                event_id=13,
                sim_ms=0,
                payload={},
            )
            assert "RESOURCE_LIMIT" not in _event_types(after["events"])
            assert after["summary"]["observed_outcome"] == "PENDING"
            assert after["truth"] == before["truth"]
            assert after["vehicle"] == before["vehicle"]
            assert len(after["telemetry"]) == len(before["telemetry"]) == 1

    _run(scenario())


def test_noop_commands_do_not_trigger_the_event_budget(limits_urls: DatabaseUrls) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            # A RUNNING session at L = N-1: an unchanged start and an unchanged speed
            # must leave it alive; the first real change then uses the reserved row.
            session_id, epoch, _runtime = await _started_session(pool, speed=1, limits=BUDGET)
            await _fill_events_to(pool, session_id, EVENT_LIMIT - 1)
            before = await _read_session(pool, session_id)

            loaded = await start_session_transaction(
                pool, session_id=session_id, owner_epoch=epoch, limits=BUDGET
            )
            assert loaded.runtime is None
            assert loaded.runner.state is RunnerStatus.RUNNING
            unchanged = await set_speed_transaction(
                pool, session_id=session_id, owner_epoch=epoch, speed=1, limits=BUDGET
            )
            assert unchanged.changed is False
            assert unchanged.state.state is RunnerStatus.RUNNING
            after_noop = await _read_session(pool, session_id)
            assert after_noop["runner"] == before["runner"]
            assert after_noop["events"] == before["events"]
            assert after_noop["summary"] == before["summary"]

            outcome = await pause_session_transaction(
                pool, session_id=session_id, owner_epoch=epoch, limits=BUDGET
            )
            after_pause = await _read_session(pool, session_id)
            assert outcome.state.state is RunnerStatus.FINISHED
            _assert_event_limit_tail(before, after_pause, expected_tail=["RESOURCE_LIMIT"])
            _assert_finished_by_limit(after_pause["runner"], last_event_id=10, sim_ms=0)

            # A paused session at L = N-1: a repeated pause stays alive and unchanged.
            paused_session, paused_epoch, _ = await _started_session(pool, limits=BUDGET)
            await pause_session_transaction(
                pool, session_id=paused_session, owner_epoch=paused_epoch, limits=BUDGET
            )
            await _fill_events_to(pool, paused_session, EVENT_LIMIT - 1)
            paused_before = await _read_session(pool, paused_session)
            assert paused_before["runner"]["runner_state"] == "OPERATOR_PAUSED"

            repeated = await pause_session_transaction(
                pool, session_id=paused_session, owner_epoch=paused_epoch, limits=BUDGET
            )
            paused_after = await _read_session(pool, paused_session)
            assert repeated.changed is False
            assert repeated.state.state is RunnerStatus.OPERATOR_PAUSED
            assert paused_after["runner"] == paused_before["runner"]
            assert paused_after["events"] == paused_before["events"]
            assert "RESOURCE_LIMIT" not in _event_types(paused_after["events"])

            resumed = await resume_session_transaction(
                pool, session_id=paused_session, owner_epoch=paused_epoch, limits=BUDGET
            )
            resumed_after = await _read_session(pool, paused_session)
            assert resumed.state is RunnerStatus.FINISHED
            assert _event_types(resumed_after["events"]) == [
                *_event_types(paused_before["events"]),
                "RESOURCE_LIMIT",
            ]
            _assert_finished_by_limit(resumed_after["runner"], last_event_id=10, sim_ms=0)

    _run(scenario())


# --------------------------------------------------------------------------------------
# A failed last-event transaction leaves none of its events
# --------------------------------------------------------------------------------------


async def _arm_event_failure(urls: DatabaseUrls, session_id: UUID, *, condition: str) -> None:
    """Make the next matching INSERT into runner.session_events raise inside its transaction."""

    ddl = f"""
    CREATE OR REPLACE FUNCTION private.ota_limits_test_fail_event() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.session_id = '{session_id}'::uuid AND ({condition}) THEN
            RAISE EXCEPTION '{FAILURE_TEXT}' USING ERRCODE = 'P0001';
        END IF;
        RETURN NEW;
    END $$;
    DROP TRIGGER IF EXISTS ota_limits_test_fail_event ON runner.session_events;
    CREATE TRIGGER ota_limits_test_fail_event BEFORE INSERT ON runner.session_events
    FOR EACH ROW EXECUTE FUNCTION private.ota_limits_test_fail_event();
    """
    async with connected(urls.owner_dsn) as conn:
        await conn.execute(ddl)


async def _disarm_event_failure(urls: DatabaseUrls) -> None:
    ddl = """
    DROP TRIGGER IF EXISTS ota_limits_test_fail_event ON runner.session_events;
    DROP FUNCTION IF EXISTS private.ota_limits_test_fail_event();
    """
    async with connected(urls.owner_dsn) as conn:
        await conn.execute(ddl)


@pytest.mark.parametrize(
    "condition",
    ["NEW.event_type = 'RESOURCE_LIMIT'", "NEW.event_id = 12"],
    ids=["resource_limit_insert", "last_normal_event_insert"],
)
def test_a_failed_last_event_rolls_back_the_whole_tick(
    limits_urls: DatabaseUrls, condition: str
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, epoch, runtime = await _started_session(pool, limits=TICK_BUDGET)
            await _advance_to_sim(pool, runtime, until_sim=14_000, limits=TICK_BUDGET)
            before = await _read_session(pool, session_id)
            assert before["runner"]["last_event_id"] == 11
            before_snapshot = await _database_snapshot(limits_urls)
            await _arm_event_failure(limits_urls, session_id, condition=condition)
            try:
                with pytest.raises(Exception, match=FAILURE_TEXT):
                    await commit_next_tick(pool, runtime, limits=TICK_BUDGET)
                after_failure = await _read_session(pool, session_id)
                assert after_failure == before
                assert await _database_snapshot(limits_urls) == before_snapshot
            finally:
                await _disarm_event_failure(limits_urls)

            # Retrying with the real last events works and ends the session exactly once.
            loaded = await load_runtime(pool, session_id, expected_epoch=epoch)
            assert loaded.runtime is not None
            written = await commit_next_tick(pool, loaded.runtime, limits=TICK_BUDGET)
            assert written.finished is True
            assert written.last_event_id == 13
            after_retry = await _read_session(pool, session_id)
            _assert_event_limit_tail(
                before,
                after_retry,
                expected_tail=["TELEMETRY_RECEIVED", "RESOURCE_LIMIT"],
            )
            assert after_retry["runner"]["sim_ms"] == 15_000
            assert len(after_retry["telemetry"]) == 5
            _assert_finished_by_limit(after_retry["runner"], last_event_id=13, sim_ms=15_000)

    _run(scenario())


def test_a_failed_limit_event_rolls_back_a_pause_command(limits_urls: DatabaseUrls) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, epoch, _runtime = await _started_session(pool, limits=BUDGET)
            await _fill_events_to(pool, session_id, EVENT_LIMIT - 2)
            before = await _read_session(pool, session_id)
            before_snapshot = await _database_snapshot(limits_urls)
            await _arm_event_failure(
                limits_urls, session_id, condition="NEW.event_type = 'RESOURCE_LIMIT'"
            )
            try:
                # At L = N-2 the pause would write SESSION_PAUSED, then RESOURCE_LIMIT.
                with pytest.raises(Exception, match=FAILURE_TEXT):
                    await pause_session_transaction(
                        pool, session_id=session_id, owner_epoch=epoch, limits=BUDGET
                    )
                after_failure = await _read_session(pool, session_id)
                assert after_failure == before
                assert after_failure["runner"]["runner_state"] == "RUNNING"
                assert "SESSION_PAUSED" not in _event_types(after_failure["events"])
                assert await _database_snapshot(limits_urls) == before_snapshot
            finally:
                await _disarm_event_failure(limits_urls)

            outcome = await pause_session_transaction(
                pool, session_id=session_id, owner_epoch=epoch, limits=BUDGET
            )
            assert outcome.state.state is RunnerStatus.FINISHED
            after_retry = await _read_session(pool, session_id)
            _assert_event_limit_tail(
                before, after_retry, expected_tail=["SESSION_PAUSED", "RESOURCE_LIMIT"]
            )
            _assert_finished_by_limit(after_retry["runner"], last_event_id=10, sim_ms=0)

    _run(scenario())


def test_a_failed_limit_event_rolls_back_a_takeover(limits_urls: DatabaseUrls) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, epoch, _runtime = await _started_session(pool, limits=BUDGET)
            await _fill_events_to(pool, session_id, EVENT_LIMIT - 2)
            before = await _read_session(pool, session_id)
            before_snapshot = await _database_snapshot(limits_urls)
            await _arm_event_failure(
                limits_urls, session_id, condition="NEW.event_type = 'RESOURCE_LIMIT'"
            )
            try:
                with pytest.raises(TakeoverFailure) as raised:
                    await take_over(pool, RestartReason.BACKEND_RESTART, limits=BUDGET)
                assert FAILURE_TEXT in str(raised.value.cause)
                after_failure = await _read_session(pool, session_id)
                assert after_failure == before
                assert after_failure["runner"]["runner_state"] == "RUNNING"
                # The epoch increment and the RESTART_PAUSED event were rolled back too.
                assert await _ownership_epoch(pool) == epoch
                assert "RESTART_PAUSED" not in _event_types(after_failure["events"])
                assert await _database_snapshot(limits_urls) == before_snapshot
            finally:
                await _disarm_event_failure(limits_urls)

            new_epoch = await take_over(pool, RestartReason.BACKEND_RESTART, limits=BUDGET)
            assert new_epoch == epoch + 1
            after_retry = await _read_session(pool, session_id)
            _assert_event_limit_tail(
                before, after_retry, expected_tail=["RESTART_PAUSED", "RESOURCE_LIMIT"]
            )
            _assert_finished_by_limit(after_retry["runner"], last_event_id=10, sim_ms=0)
            assert after_retry["runner"]["owner_epoch"] == new_epoch

    _run(scenario())


# --------------------------------------------------------------------------------------
# The observed outcome rule for any RESOURCE_LIMIT
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("stored_outcome", "expected_outcome"),
    [
        ("PENDING", "UNCONFIRMED"),
        ("UNCONFIRMED", "UNCONFIRMED"),
        ("COMPLETED", "COMPLETED"),
        ("FAILED", "FAILED"),
        ("CANCELLED", "CANCELLED"),
    ],
    ids=["pending", "unconfirmed", "completed", "failed", "cancelled"],
)
def test_resource_limit_keeps_a_confirmed_outcome_and_otherwise_ends_unconfirmed(
    limits_urls: DatabaseUrls, stored_outcome: str, expected_outcome: str
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, epoch, _runtime = await _started_session(pool, limits=BUDGET)
            await _fill_events_to(pool, session_id, EVENT_LIMIT - 2)
            async with pool.begin() as conn:
                await conn.execute(
                    text(
                        "UPDATE observed.session_summaries SET observed_outcome = :outcome "
                        "WHERE session_id = :sid"
                    ),
                    {"sid": session_id, "outcome": stored_outcome},
                )
                if stored_outcome in {"COMPLETED", "FAILED", "CANCELLED"}:
                    failure = "TRANSFER_TIMEOUT" if stored_outcome == "FAILED" else None
                    installed = (
                        TARGET_VERSION if stored_outcome == "COMPLETED" else STARTING_VERSION
                    )
                    await conn.execute(
                        text(
                            "UPDATE private.session_truth SET internal_outcome = :outcome, "
                            "failure_reason = :failure, installed_version = :installed "
                            "WHERE session_id = :sid"
                        ),
                        {
                            "sid": session_id,
                            "outcome": stored_outcome,
                            "failure": failure,
                            "installed": installed,
                        },
                    )
                    if stored_outcome == "COMPLETED":
                        await conn.execute(
                            text(
                                "UPDATE observed.vehicles SET last_confirmed_version = :version "
                                "WHERE id = (SELECT vehicle_id FROM runner.update_sessions "
                                "WHERE id = :sid)"
                            ),
                            {"sid": session_id, "version": TARGET_VERSION},
                        )
            before = await _read_session(pool, session_id)
            assert before["summary"]["observed_outcome"] == stored_outcome

            # The pause fits exactly at N-1 and the reserved row at N ends the session.
            outcome = await pause_session_transaction(
                pool, session_id=session_id, owner_epoch=epoch, limits=BUDGET
            )
            after = await _read_session(pool, session_id)
            assert outcome.state.state is RunnerStatus.FINISHED
            _assert_event_limit_tail(
                before, after, expected_tail=["SESSION_PAUSED", "RESOURCE_LIMIT"]
            )
            _assert_resource_limit_event(
                after["events"][-1],
                event_id=10,
                sim_ms=0,
                resource="event_rows",
                limit=EVENT_LIMIT,
                observed_outcome=expected_outcome,
            )
            _assert_finished_by_limit(after["runner"], last_event_id=10, sim_ms=0)
            assert after["summary"]["observed_outcome"] == expected_outcome
            # No truth or vehicle version change is invented by the limit.
            assert after["truth"] == before["truth"]
            assert after["vehicle"] == before["vehicle"]
            assert "SESSION_FINISHED" not in _event_types(after["events"])

    _run(scenario())


# --------------------------------------------------------------------------------------
# API helpers: a real uvicorn subprocess with small limit overrides
# --------------------------------------------------------------------------------------


def _session_body(vehicle_id: str, scenario_id: str, *, speed: int | str = 1) -> dict[str, Any]:
    return {
        "vehicle_id": vehicle_id,
        "scenario_id": scenario_id,
        "target_version": TARGET_VERSION,
        "speed": speed,
    }


def _assert_limit_response(
    response: httpx.Response,
    *,
    limit: str,
    limit_value: int,
    current: int,
    action: str,
) -> None:
    body = assert_error(response, 429, "LIMIT_EXCEEDED")
    assert body["details"] == {
        "limit": limit,
        "limit_value": limit_value,
        "current": current,
        "action": action,
    }
    assert body["message"] == (f"Limit {limit} reached: {current} of {limit_value}. {action}")


async def _api_create_vehicle(client: httpx.AsyncClient) -> dict[str, Any]:
    response = await client.post("/vehicles", json=support.vehicle_payload())
    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == support.VEHICLE_FIELDS
    return body


async def _api_scenario_id(client: httpx.AsyncClient, slug: str) -> str:
    response = await client.get("/scenarios", params={"limit": 200})
    assert response.status_code == 200, response.text
    for item in response.json()["items"]:
        if item["slug"] == slug:
            return str(item["id"])
    raise AssertionError(f"seeded scenario {slug!r} was not listed")


async def _api_list_sessions(client: httpx.AsyncClient) -> list[dict[str, Any]]:
    response = await client.get("/sessions", params={"limit": 200})
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"items", "next_cursor"}
    return body["items"]


async def _table_counts(pool: ApplicationPool) -> dict[str, int]:
    queries = {
        "sessions": "SELECT count(*) FROM runner.update_sessions",
        "states": "SELECT count(*) FROM runner.runner_states",
        "summaries": "SELECT count(*) FROM observed.session_summaries",
        "configs": "SELECT count(*) FROM private.simulation_configs",
        "truths": "SELECT count(*) FROM private.session_truth",
        "events": "SELECT count(*) FROM runner.session_events",
        "checkpoints": "SELECT count(*) FROM private.session_checkpoints",
        "telemetry": "SELECT count(*) FROM observed.telemetry_samples",
        "findings": "SELECT count(*) FROM observed.findings",
        "transitions": "SELECT count(*) FROM private.state_transitions",
    }
    async with pool.connect() as conn:
        return {
            key: int((await conn.execute(text(sql))).scalar_one()) for key, sql in queries.items()
        }


async def _runner_state_counts(pool: ApplicationPool) -> dict[str, int]:
    async with pool.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT runner_state, count(*) AS n FROM runner.runner_states "
                    "GROUP BY runner_state"
                )
            )
        ).mappings()
        return {str(row["runner_state"]): int(row["n"]) for row in rows}


async def _live_count(pool: ApplicationPool) -> int:
    return (await _runner_state_counts(pool)).get("RUNNING", 0)


async def _session_row_counts(pool: ApplicationPool) -> list[dict[str, Any]]:
    async with pool.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    """
                    SELECT s.id,
                           (SELECT count(*)::int FROM runner.runner_states AS r
                             WHERE r.session_id = s.id) AS states,
                           (SELECT count(*)::int FROM observed.session_summaries AS m
                             WHERE m.session_id = s.id) AS summaries,
                           (SELECT count(*)::int FROM private.simulation_configs AS c
                             WHERE c.session_id = s.id) AS configs,
                           (SELECT count(*)::int FROM private.session_truth AS t
                             WHERE t.session_id = s.id) AS truths,
                           (SELECT count(*)::int FROM runner.session_events AS e
                             WHERE e.session_id = s.id) AS events
                    FROM runner.update_sessions AS s
                    ORDER BY s.created_at, s.id
                    """
                )
            )
        ).mappings()
        return [dict(row) for row in rows]


async def _seeded_references(pool: ApplicationPool) -> tuple[UUID, UUID]:
    async with pool.connect() as conn:
        vehicle_id = (
            await conn.execute(
                text("SELECT id FROM observed.vehicles WHERE synthetic_code = 'SYN-VEH-001'")
            )
        ).scalar_one()
        scenario_id = (
            await conn.execute(
                text("SELECT id FROM private.scenario_presets WHERE slug = 'healthy'")
            )
        ).scalar_one()
    return UUID(str(vehicle_id)), UUID(str(scenario_id))


def _snapshot_row_counts(snapshot: Mapping[str, str]) -> dict[str, int]:
    return {name: int(value.split(":", 1)[0]) for name, value in snapshot.items()}


def _snapshot_delta(before: Mapping[str, str], after: Mapping[str, str]) -> dict[str, int]:
    old = _snapshot_row_counts(before)
    new = _snapshot_row_counts(after)
    assert set(old) == set(new)
    return {name: new[name] - old[name] for name in old if new[name] != old[name]}


EXPECTED_CREATE_DELTA = {
    "private.simulation_configs": 1,
    "private.session_truth": 1,
    "observed.session_summaries": 1,
    "runner.runner_states": 1,
    "runner.session_events": 1,
    "runner.update_sessions": 1,
}


# --------------------------------------------------------------------------------------
# Stored sessions limit: one below, at, above and twenty parallel creations
# --------------------------------------------------------------------------------------


def test_stored_session_limit_allows_one_below_and_rejects_at_the_limit(
    limits_urls: DatabaseUrls, tmp_path: Any
) -> None:
    async def scenario() -> None:
        with _running_api(
            limits_urls, tmp_path, name="stored-boundary", OTA_MAX_SESSIONS=3
        ) as server:
            async with (
                httpx.AsyncClient(base_url=server.api_url, timeout=30.0) as client,
                _app_pool(limits_urls) as pool,
            ):
                vehicle = await _api_create_vehicle(client)
                scenario_id = await _api_scenario_id(client, "healthy")
                body = _session_body(vehicle["id"], scenario_id)
                created: list[dict[str, Any]] = []
                for _ in range(2):
                    response = await client.post("/sessions", json=body)
                    assert response.status_code == 201, response.text
                    created.append(response.json())
                assert (await _table_counts(pool))["sessions"] == 2 == 3 - 1

                # One below the limit: count 2 is the last value at which a create is
                # accepted.  It reaches the limit exactly and stores a complete CREATED row.
                accepted = await client.post("/sessions", json=body)
                assert accepted.status_code == 201, accepted.text
                assert set(accepted.json()) == support.SESSION_FIELDS
                assert accepted.json()["runner_state"] == "CREATED"
                created.append(accepted.json())
                assert (await _table_counts(pool))["sessions"] == 3

                # At the limit: 429, and no row of any table changes.
                before = await _database_snapshot(limits_urls)
                refused = await client.post("/sessions", json=body)
                _assert_limit_response(
                    refused,
                    limit="stored_sessions",
                    limit_value=3,
                    current=3,
                    action=ACTION_STORED,
                )
                assert await _database_snapshot(limits_urls) == before

                counts = await _table_counts(pool)
                assert counts["sessions"] == counts["states"] == counts["summaries"] == 3
                assert counts["configs"] == counts["truths"] == counts["events"] == 3
                assert counts["checkpoints"] == counts["telemetry"] == 0

                # Nothing is deleted: all three sessions are still listed and readable.
                items = await _api_list_sessions(client)
                assert {item["id"] for item in items} == {row["id"] for row in created}
                for row in created:
                    read = await client.get(f"/sessions/{row['id']}")
                    assert read.status_code == 200, read.text
                    assert read.json()["runner_state"] == "CREATED"

    _run(scenario())


def test_stored_session_limit_above_the_limit_after_a_lower_override_rejects_and_deletes_nothing(
    limits_urls: DatabaseUrls, tmp_path: Any
) -> None:
    async def scenario() -> None:
        with _running_api(limits_urls, tmp_path, name="stored-high", OTA_MAX_SESSIONS=5) as first:
            async with httpx.AsyncClient(base_url=first.api_url, timeout=30.0) as client:
                vehicle = await _api_create_vehicle(client)
                scenario_id = await _api_scenario_id(client, "healthy")
                body = _session_body(vehicle["id"], scenario_id)
                for _ in range(4):
                    response = await client.post("/sessions", json=body)
                    assert response.status_code == 201, response.text

        # The same stored sessions now sit above a limit lowered to 2.
        with _running_api(limits_urls, tmp_path, name="stored-low", OTA_MAX_SESSIONS=2) as second:
            async with (
                httpx.AsyncClient(base_url=second.api_url, timeout=30.0) as client,
                _app_pool(limits_urls) as pool,
            ):
                assert (await _table_counts(pool))["sessions"] == 4
                before = await _database_snapshot(limits_urls)
                refused = await client.post("/sessions", json=body)
                _assert_limit_response(
                    refused,
                    limit="stored_sessions",
                    limit_value=2,
                    current=4,
                    action=ACTION_STORED,
                )
                assert await _database_snapshot(limits_urls) == before

                counts = await _table_counts(pool)
                assert counts["sessions"] == counts["states"] == counts["summaries"] == 4
                assert counts["configs"] == counts["truths"] == counts["events"] == 4
                items = await _api_list_sessions(client)
                assert len(items) == 4

    _run(scenario())


def test_twenty_parallel_session_creations_at_the_edge_store_exactly_the_limit(
    limits_urls: DatabaseUrls, tmp_path: Any
) -> None:
    async def scenario() -> None:
        with _running_api(
            limits_urls, tmp_path, name="stored-parallel", OTA_MAX_SESSIONS=3
        ) as server:
            async with (
                httpx.AsyncClient(base_url=server.api_url, timeout=30.0) as client,
                _app_pool(limits_urls) as pool,
            ):
                vehicle = await _api_create_vehicle(client)
                scenario_id = await _api_scenario_id(client, "healthy")
                body = _session_body(vehicle["id"], scenario_id)
                precreated: list[str] = []
                for _ in range(2):
                    response = await client.post("/sessions", json=body)
                    assert response.status_code == 201, response.text
                    precreated.append(response.json()["id"])
                assert (await _table_counts(pool))["sessions"] == 2 == 3 - 1

                before = await _database_snapshot(limits_urls)
                # Slow each would-be insert after its transaction has counted.  Without
                # the transaction-scoped limit advisory lock all 20 transactions count
                # 2 and then insert; the lock makes the first insert finish and commit
                # before the next count, so the edge is genuinely exercised.
                async with connected(limits_urls.admin_dsn) as admin:
                    await admin.execute(
                        "CREATE OR REPLACE FUNCTION private.ota_test_slow_session_insert() "
                        "RETURNS trigger LANGUAGE plpgsql AS $$ "
                        "BEGIN PERFORM pg_sleep(0.25); RETURN NEW; END $$"
                    )
                    await admin.execute(
                        "DROP TRIGGER IF EXISTS ota_test_slow_session_insert "
                        "ON runner.update_sessions"
                    )
                    await admin.execute(
                        "CREATE TRIGGER ota_test_slow_session_insert "
                        "BEFORE INSERT ON runner.update_sessions FOR EACH ROW "
                        "EXECUTE FUNCTION private.ota_test_slow_session_insert()"
                    )
                try:
                    responses = await asyncio.gather(
                        *(client.post("/sessions", json=body) for _ in range(20))
                    )
                finally:
                    async with connected(limits_urls.admin_dsn) as admin:
                        await admin.execute(
                            "DROP TRIGGER IF EXISTS ota_test_slow_session_insert "
                            "ON runner.update_sessions"
                        )
                        await admin.execute(
                            "DROP FUNCTION IF EXISTS private.ota_test_slow_session_insert()"
                        )
                accepted = [response for response in responses if response.status_code == 201]
                refused = [response for response in responses if response.status_code == 429]
                assert len(accepted) == 1, [
                    (response.status_code, response.text[:200]) for response in responses
                ]
                assert len(refused) == 19
                for response in refused:
                    _assert_limit_response(
                        response,
                        limit="stored_sessions",
                        limit_value=3,
                        current=3,
                        action=ACTION_STORED,
                    )
                winner = accepted[0].json()
                assert set(winner) == support.SESSION_FIELDS
                assert winner["runner_state"] == "CREATED"

                # Exactly one complete six-row session (and its creation event) was added;
                # refused requests left no partial row of any kind.
                after = await _database_snapshot(limits_urls)
                assert _snapshot_delta(before, after) == EXPECTED_CREATE_DELTA
                counts = await _table_counts(pool)
                assert counts["sessions"] == counts["states"] == counts["summaries"] == 3
                assert counts["configs"] == counts["truths"] == counts["events"] == 3
                assert counts["checkpoints"] == counts["telemetry"] == 0
                integrity = await _session_row_counts(pool)
                assert len(integrity) == 3
                for row in integrity:
                    assert (
                        row["states"],
                        row["summaries"],
                        row["configs"],
                        row["truths"],
                        row["events"],
                    ) == (1, 1, 1, 1, 1)
                items = await _api_list_sessions(client)
                assert {item["id"] for item in items} == {
                    *precreated,
                    winner["id"],
                }
                assert all(item["runner_state"] == "CREATED" for item in items)

    _run(scenario())


# --------------------------------------------------------------------------------------
# Sessions per batch: one creation-function check, no route
# --------------------------------------------------------------------------------------


def test_batch_limit_is_checked_before_creation_one_below_at_and_above(
    limits_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            vehicle_id, scenario_id = await _seeded_references(pool)

            async def create(batch_size: int, limits: Limits | None = None) -> UUID:
                return await writes.create_session(
                    pool,
                    vehicle_id=vehicle_id,
                    scenario_id=scenario_id,
                    target_version=TARGET_VERSION,
                    seed=42,
                    speed=1,
                    limits=limits,
                    batch_size=batch_size,
                )

            # Defaults: 499 and 500 pass the gate; 501 is refused before any database work.
            assert Limits().max_batch_sessions == 500
            for batch_size in (499, 500):
                await create(batch_size)
            before = await _database_snapshot(limits_urls)
            with pytest.raises(LimitExceeded) as raised:
                await create(501)
            error = raised.value
            assert (error.limit, error.limit_value, error.current) == (
                "batch_sessions",
                500,
                501,
            )
            assert error.action == "Split the batch into at most 500 sessions."
            assert await _database_snapshot(limits_urls) == before
            assert (await _table_counts(pool))["sessions"] == 2

            # Small override: batch 2 and batch 3 are accepted, batch 4 is refused.
            small = Limits(max_batch_sessions=3)
            for batch_size in (2, 3):
                await create(batch_size, small)
            assert (await _table_counts(pool))["sessions"] == 4
            before = await _database_snapshot(limits_urls)
            with pytest.raises(LimitExceeded) as raised:
                await create(4, small)
            error = raised.value
            assert (error.limit, error.limit_value, error.current) == (
                "batch_sessions",
                3,
                4,
            )
            assert error.action == "Split the batch into at most 3 sessions."
            assert error.current == 4
            assert await _database_snapshot(limits_urls) == before
            assert (await _table_counts(pool))["sessions"] == 4

    _run(scenario())


def test_batch_creation_has_no_api_route(
    api_server: support.ApiServer, api_client: httpx.Client
) -> None:
    spec_response = httpx.get(api_server.base_url + "/openapi.json", timeout=30.0)
    assert spec_response.status_code == 200, spec_response.text
    spec = spec_response.json()
    batch_paths = [path for path in spec["paths"] if "batch" in path.lower()]
    assert batch_paths == [], f"a batch route is exposed: {batch_paths}"

    # The path is not routed: no batch creation can be requested over HTTP.
    response = api_client.post("/sessions/batch", json={})
    assert response.status_code in {404, 405}, (response.status_code, response.text[:300])
    assert support.list_items(api_client, "/sessions", limit=200) == []


# --------------------------------------------------------------------------------------
# Live sessions limit: start and resume only, with a prepopulated above-limit state
# --------------------------------------------------------------------------------------


def test_live_limit_start_allows_one_below_and_rejects_at_the_limit(
    limits_urls: DatabaseUrls, tmp_path: Any
) -> None:
    async def scenario() -> None:
        with _running_api(
            limits_urls, tmp_path, name="live-start", OTA_MAX_LIVE_SESSIONS=2
        ) as server:
            async with (
                httpx.AsyncClient(base_url=server.api_url, timeout=30.0) as client,
                _app_pool(limits_urls) as pool,
            ):
                vehicle = await _api_create_vehicle(client)
                scenario_id = await _api_scenario_id(client, "healthy")
                body = _session_body(vehicle["id"], scenario_id)
                created: list[str] = []
                for _ in range(3):
                    response = await client.post("/sessions", json=body)
                    assert response.status_code == 201, response.text
                    created.append(response.json()["id"])
                a, b, c = created

                # One below the limit: start A (live 0 -> 1), then start B at live 1.
                first = await client.post(f"/sessions/{a}/start")
                assert first.status_code == 200, first.text
                assert first.json()["runner_state"] == "RUNNING"
                assert await _live_count(pool) == 1
                second = await client.post(f"/sessions/{b}/start")
                assert second.status_code == 200, second.text
                assert second.json()["runner_state"] == "RUNNING"
                assert await _live_count(pool) == 2

                # At the limit: 429, state and log of C unchanged, no checkpoint stored.
                before_c = await _read_session(pool, UUID(c))
                refused = await client.post(f"/sessions/{c}/start")
                _assert_limit_response(
                    refused,
                    limit="live_sessions",
                    limit_value=2,
                    current=2,
                    action=ACTION_LIVE,
                )
                after_c = await _read_session(pool, UUID(c))
                assert after_c == before_c
                assert after_c["runner"]["runner_state"] == "CREATED"
                assert after_c["runner"]["last_event_id"] == 1
                assert _event_types(after_c["events"]) == ["SESSION_CREATED"]
                assert after_c["checkpoint"] is None
                assert after_c["telemetry"] == []
                assert await _live_count(pool) == 2

                # A same-state start or resume of a RUNNING session is still a 200 no-op.
                re_start = await client.post(f"/sessions/{a}/start")
                assert re_start.status_code == 200, re_start.text
                assert re_start.json()["runner_state"] == "RUNNING"
                re_resume = await client.post(f"/sessions/{b}/resume")
                assert re_resume.status_code == 200, re_resume.text
                assert re_resume.json()["runner_state"] == "RUNNING"
                events_a = (await _read_session(pool, UUID(a)))["events"]
                assert _event_types(events_a).count("SESSION_STARTED") == 1
                assert "SESSION_RESUMED" not in _event_types(events_a)
                events_b = (await _read_session(pool, UUID(b)))["events"]
                assert _event_types(events_b).count("SESSION_STARTED") == 1
                assert "SESSION_RESUMED" not in _event_types(events_b)
                assert await _live_count(pool) == 2

                # Pausing A frees a slot; C starts; resuming A is then refused at the cap.
                paused_a = await client.post(f"/sessions/{a}/pause")
                assert paused_a.status_code == 200, paused_a.text
                assert paused_a.json()["runner_state"] == "OPERATOR_PAUSED"
                assert await _live_count(pool) == 1
                started_c = await client.post(f"/sessions/{c}/start")
                assert started_c.status_code == 200, started_c.text
                assert started_c.json()["runner_state"] == "RUNNING"
                assert await _live_count(pool) == 2

                before_a = await _read_session(pool, UUID(a))
                refused_resume = await client.post(f"/sessions/{a}/resume")
                _assert_limit_response(
                    refused_resume,
                    limit="live_sessions",
                    limit_value=2,
                    current=2,
                    action=ACTION_LIVE,
                )
                after_a = await _read_session(pool, UUID(a))
                assert after_a == before_a
                assert after_a["runner"]["runner_state"] == "OPERATOR_PAUSED"
                assert "SESSION_RESUMED" not in _event_types(after_a["events"])
                assert await _live_count(pool) == 2

                # Pausing C frees the slot again; resuming A now works.
                paused_c = await client.post(f"/sessions/{c}/pause")
                assert paused_c.status_code == 200, paused_c.text
                assert await _live_count(pool) == 1
                resumed_a = await client.post(f"/sessions/{a}/resume")
                assert resumed_a.status_code == 200, resumed_a.text
                assert resumed_a.json()["runner_state"] == "RUNNING"
                assert await _live_count(pool) == 2
                events_a = (await _read_session(pool, UUID(a)))["events"]
                assert _event_types(events_a).count("SESSION_STARTED") == 1
                assert _event_types(events_a).count("SESSION_PAUSED") == 1
                assert _event_types(events_a).count("SESSION_RESUMED") == 1

                # Nothing is deleted: all three sessions still exist.
                items = await _api_list_sessions(client)
                assert {item["id"] for item in items} == {a, b, c}

    _run(scenario())


def test_live_limit_resume_at_and_above_the_limit(limits_urls: DatabaseUrls, tmp_path: Any) -> None:
    async def scenario() -> None:
        with _running_api(
            limits_urls, tmp_path, name="live-resume", OTA_MAX_LIVE_SESSIONS=2
        ) as server:
            async with (
                httpx.AsyncClient(base_url=server.api_url, timeout=30.0) as client,
                _app_pool(limits_urls) as pool,
            ):
                vehicle = await _api_create_vehicle(client)
                scenario_id = await _api_scenario_id(client, "healthy")
                body = _session_body(vehicle["id"], scenario_id)
                ids: list[str] = []
                for _ in range(5):
                    response = await client.post("/sessions", json=body)
                    assert response.status_code == 201, response.text
                    ids.append(response.json()["id"])
                a, b, c, d, e = ids

                async def start(session_id: str) -> None:
                    response = await client.post(f"/sessions/{session_id}/start")
                    assert response.status_code == 200, response.text
                    assert response.json()["runner_state"] == "RUNNING"

                async def pause(session_id: str) -> None:
                    response = await client.post(f"/sessions/{session_id}/pause")
                    assert response.status_code == 200, response.text
                    assert response.json()["runner_state"] == "OPERATOR_PAUSED"

                async def resume(session_id: str) -> httpx.Response:
                    return await client.post(f"/sessions/{session_id}/resume")

                await start(a)
                await start(b)
                assert await _live_count(pool) == 2
                await pause(a)
                assert await _live_count(pool) == 1
                await start(c)
                assert await _live_count(pool) == 2
                await pause(c)
                assert await _live_count(pool) == 1
                resumed_a = await resume(a)
                assert resumed_a.status_code == 200, resumed_a.text
                assert resumed_a.json()["runner_state"] == "RUNNING"
                assert await _live_count(pool) == 2

                # At the limit: resuming C is refused with its state and log unchanged.
                before_c = await _read_session(pool, UUID(c))
                refused = await resume(c)
                _assert_limit_response(
                    refused,
                    limit="live_sessions",
                    limit_value=2,
                    current=2,
                    action=ACTION_LIVE,
                )
                after_c = await _read_session(pool, UUID(c))
                assert after_c == before_c
                assert after_c["runner"]["runner_state"] == "OPERATOR_PAUSED"
                assert "SESSION_RESUMED" not in _event_types(after_c["events"])
                assert await _live_count(pool) == 2

                # Prepopulate one RUNNING row directly so the live count is above the limit.
                # D has no task: its owner_epoch is 0, not the server's epoch, so the sweep
                # does not adopt it, but the count of RUNNING rows includes it.
                await _execute(
                    limits_urls,
                    "UPDATE runner.runner_states SET runner_state = 'RUNNING' "
                    "WHERE session_id = $1",
                    UUID(d),
                )
                assert await _live_count(pool) == 3 > 2
                before_d = await _read_session(pool, UUID(d))
                assert before_d["runner"]["runner_state"] == "RUNNING"
                assert _event_types(before_d["events"]) == ["SESSION_CREATED"]

                before_e = await _read_session(pool, UUID(e))
                refused_start = await client.post(f"/sessions/{e}/start")
                _assert_limit_response(
                    refused_start,
                    limit="live_sessions",
                    limit_value=2,
                    current=3,
                    action=ACTION_LIVE,
                )
                after_e = await _read_session(pool, UUID(e))
                assert after_e == before_e
                assert after_e["runner"]["runner_state"] == "CREATED"
                assert await _live_count(pool) == 3

                before_c = await _read_session(pool, UUID(c))
                refused_above = await resume(c)
                _assert_limit_response(
                    refused_above,
                    limit="live_sessions",
                    limit_value=2,
                    current=3,
                    action=ACTION_LIVE,
                )
                assert await _read_session(pool, UUID(c)) == before_c
                assert await _live_count(pool) == 3

                # Pausing B frees one slot: the count falls to 2, still at the limit.
                await pause(b)
                assert await _live_count(pool) == 2
                before_c = await _read_session(pool, UUID(c))
                refused_at = await resume(c)
                _assert_limit_response(
                    refused_at,
                    limit="live_sessions",
                    limit_value=2,
                    current=2,
                    action=ACTION_LIVE,
                )
                assert await _read_session(pool, UUID(c)) == before_c
                assert await _live_count(pool) == 2

                # Pausing A frees a second slot: resuming C now succeeds.
                await pause(a)
                assert await _live_count(pool) == 1
                resumed_c = await resume(c)
                assert resumed_c.status_code == 200, resumed_c.text
                assert resumed_c.json()["runner_state"] == "RUNNING"
                assert await _live_count(pool) == 2
                events_c = (await _read_session(pool, UUID(c)))["events"]
                assert _event_types(events_c).count("SESSION_STARTED") == 1
                assert _event_types(events_c).count("SESSION_PAUSED") == 1
                assert _event_types(events_c).count("SESSION_RESUMED") == 1
                assert await _read_session(pool, UUID(d)) == before_d
                assert await _read_session(pool, UUID(e)) == before_e

                # Nothing is deleted.
                items = await _api_list_sessions(client)
                assert {item["id"] for item in items} == set(ids)

    _run(scenario())


def test_live_limit_is_enforced_only_by_start_and_resume(
    limits_urls: DatabaseUrls, tmp_path: Any
) -> None:
    async def scenario() -> None:
        with _running_api(
            limits_urls, tmp_path, name="live-other-commands", OTA_MAX_LIVE_SESSIONS=2
        ) as server:
            async with (
                httpx.AsyncClient(base_url=server.api_url, timeout=30.0) as client,
                _app_pool(limits_urls) as pool,
            ):
                vehicle = await _api_create_vehicle(client)
                scenario_id = await _api_scenario_id(client, "healthy")
                body = _session_body(vehicle["id"], scenario_id)
                ids: list[str] = []
                for _ in range(4):
                    response = await client.post("/sessions", json=body)
                    assert response.status_code == 201, response.text
                    ids.append(response.json()["id"])
                a, b, c, d = ids

                async def start(session_id: str) -> None:
                    response = await client.post(f"/sessions/{session_id}/start")
                    assert response.status_code == 200, response.text
                    assert response.json()["runner_state"] == "RUNNING"
                    assert await _live_count(pool) >= 1

                async def pause(session_id: str) -> None:
                    response = await client.post(f"/sessions/{session_id}/pause")
                    assert response.status_code == 200, response.text
                    assert response.json()["runner_state"] == "OPERATOR_PAUSED"

                await start(a)
                await start(b)
                assert await _live_count(pool) == 2

                # At the cap, a speed change is accepted and stays RUNNING.
                speed = await client.patch(f"/sessions/{a}/speed", json={"speed": 5})
                assert speed.status_code == 200, speed.text
                assert speed.json()["runner_state"] == "RUNNING"
                assert speed.json()["speed"] == 5
                assert speed.json()["requested_speed"] == 5
                assert await _live_count(pool) == 2

                # Pause at the cap works and frees a slot.
                await pause(a)
                assert await _live_count(pool) == 1
                # Cancel at the cap works and frees a slot.
                cancelled = await client.post(f"/sessions/{b}/cancel")
                assert cancelled.status_code == 200, cancelled.text
                assert cancelled.json()["runner_state"] == "CANCELLED"
                assert await _live_count(pool) == 0

                # The freed slots accept a start and a resume; then the cap is full again.
                await start(c)
                assert await _live_count(pool) == 1
                resumed = await client.post(f"/sessions/{a}/resume")
                assert resumed.status_code == 200, resumed.text
                assert resumed.json()["runner_state"] == "RUNNING"
                assert await _live_count(pool) == 2

                # A repeated cancel of CANCELLED is an unchanged 200, not a 409 or 429.
                repeated = await client.post(f"/sessions/{b}/cancel")
                assert repeated.status_code == 200, repeated.text
                assert repeated.json()["runner_state"] == "CANCELLED"
                assert (
                    _event_types((await _read_session(pool, UUID(b)))["events"]).count(
                        "SESSION_CANCELLED"
                    )
                    == 1
                )

                # Pause and resume again at the cap, then cancel and start another session.
                await pause(c)
                assert await _live_count(pool) == 1
                resumed_c = await client.post(f"/sessions/{c}/resume")
                assert resumed_c.status_code == 200, resumed_c.text
                assert await _live_count(pool) == 2
                cancelled_a = await client.post(f"/sessions/{a}/cancel")
                assert cancelled_a.status_code == 200, cancelled_a.text
                assert await _live_count(pool) == 1
                await start(d)
                assert await _live_count(pool) == 2

                events_a = (await _read_session(pool, UUID(a)))["events"]
                assert [
                    event["payload"] for event in events_a if event["event_type"] == "SPEED_CHANGED"
                ] == [{"old_speed": 1, "new_speed": 5}]
                assert _event_types(events_a).count("SESSION_STARTED") == 1
                assert _event_types(events_a).count("SESSION_PAUSED") == 1
                assert _event_types(events_a).count("SESSION_RESUMED") == 1
                assert _event_types(events_a).count("SESSION_CANCELLED") == 1
                assert _event_types(events_a).count("RESOURCE_LIMIT") == 0
                events_b = (await _read_session(pool, UUID(b)))["events"]
                assert _event_types(events_b).count("SESSION_CANCELLED") == 1
                events_c = (await _read_session(pool, UUID(c)))["events"]
                assert _event_types(events_c).count("SESSION_STARTED") == 1
                assert _event_types(events_c).count("SESSION_PAUSED") == 1
                assert _event_types(events_c).count("SESSION_RESUMED") == 1
                events_d = (await _read_session(pool, UUID(d)))["events"]
                assert _event_types(events_d).count("SESSION_STARTED") == 1

                items = await _api_list_sessions(client)
                assert {item["id"] for item in items} == set(ids)

    _run(scenario())


def test_twenty_parallel_starts_at_the_edge_start_exactly_the_limit(
    limits_urls: DatabaseUrls, tmp_path: Any
) -> None:
    async def scenario() -> None:
        with _running_api(
            limits_urls, tmp_path, name="live-parallel-starts", OTA_MAX_LIVE_SESSIONS=2
        ) as server:
            async with (
                httpx.AsyncClient(base_url=server.api_url, timeout=30.0) as client,
                _app_pool(limits_urls) as pool,
            ):
                vehicle = await _api_create_vehicle(client)
                scenario_id = await _api_scenario_id(client, "healthy")
                body = _session_body(vehicle["id"], scenario_id)

                existing = await client.post("/sessions", json=body)
                assert existing.status_code == 201, existing.text
                a = existing.json()["id"]
                started = await client.post(f"/sessions/{a}/start")
                assert started.status_code == 200, started.text
                assert started.json()["runner_state"] == "RUNNING"
                assert await _live_count(pool) == 1 == 2 - 1

                candidates: list[str] = []
                for _ in range(20):
                    response = await client.post("/sessions", json=body)
                    assert response.status_code == 201, response.text
                    candidates.append(response.json()["id"])
                before = {
                    session_id: await _read_session(pool, UUID(session_id))
                    for session_id in candidates
                }
                assert all(
                    snapshot["runner"]["runner_state"] == "CREATED" for snapshot in before.values()
                )

                # Delay CREATED -> RUNNING after the transaction's live count. Without the
                # limit advisory lock every concurrent start counts 1 before any of these
                # UPDATEs commits, so more than one is accepted and the edge is not safe.
                async with _slow_state_transition(
                    limits_urls,
                    name="twenty_starts_edge",
                    when="OLD.runner_state = 'CREATED' AND NEW.runner_state = 'RUNNING'",
                ):
                    responses = await asyncio.gather(
                        *(client.post(f"/sessions/{session_id}/start") for session_id in candidates)
                    )
                accepted = [response for response in responses if response.status_code == 200]
                refused = [response for response in responses if response.status_code == 429]
                assert len(accepted) == 1, [
                    (response.status_code, response.text[:200]) for response in responses
                ]
                assert len(refused) == 19
                for response in refused:
                    _assert_limit_response(
                        response,
                        limit="live_sessions",
                        limit_value=2,
                        current=2,
                        action=ACTION_LIVE,
                    )
                winner = accepted[0].json()
                winner_id = winner["id"]
                assert winner_id in candidates
                assert winner["runner_state"] == "RUNNING"
                assert await _live_count(pool) == 2

                for session_id in candidates:
                    after = await _read_session(pool, UUID(session_id))
                    if session_id == winner_id:
                        assert after["runner"]["runner_state"] == "RUNNING"
                        assert after["runner"]["last_event_id"] >= 3
                        assert _event_types(after["events"]).count("SESSION_STARTED") == 1
                        assert after["checkpoint"] is not None
                        assert len(after["telemetry"]) >= 1
                    else:
                        # A refused start changes nothing in the runner state, its event
                        # log, its checkpoint or its telemetry.
                        assert after == before[session_id]
                        assert after["runner"]["runner_state"] == "CREATED"
                        assert after["runner"]["last_event_id"] == 1
                        assert _event_types(after["events"]) == ["SESSION_CREATED"]
                        assert after["checkpoint"] is None
                        assert after["telemetry"] == []

                # No checkpoint or telemetry row belongs to a refused session.
                async with pool.connect() as conn:
                    checkpoints = set(
                        (
                            await conn.execute(
                                text("SELECT session_id FROM private.session_checkpoints")
                            )
                        )
                        .scalars()
                        .all()
                    )
                    telemetry_sessions = set(
                        (
                            await conn.execute(
                                text("SELECT DISTINCT session_id FROM observed.telemetry_samples")
                            )
                        )
                        .scalars()
                        .all()
                    )
                assert checkpoints == {UUID(a), UUID(winner_id)}
                assert telemetry_sessions <= {UUID(a), UUID(winner_id)}

                integrity = await _session_row_counts(pool)
                assert len(integrity) == 21
                for row in integrity:
                    assert (
                        row["states"],
                        row["summaries"],
                        row["configs"],
                        row["truths"],
                    ) == (1, 1, 1, 1)
                assert len(await _api_list_sessions(client)) == 21

    _run(scenario())


def test_twenty_parallel_resumes_at_the_edge_resume_exactly_one(
    limits_urls: DatabaseUrls, tmp_path: Any
) -> None:
    async def scenario() -> None:
        with _running_api(
            limits_urls, tmp_path, name="live-parallel-resumes", OTA_MAX_LIVE_SESSIONS=2
        ) as server:
            async with (
                httpx.AsyncClient(base_url=server.api_url, timeout=30.0) as client,
                _app_pool(limits_urls) as pool,
            ):
                vehicle = await _api_create_vehicle(client)
                scenario_id = await _api_scenario_id(client, "healthy")
                body = _session_body(vehicle["id"], scenario_id)

                existing = await client.post("/sessions", json=body)
                assert existing.status_code == 201, existing.text
                a = existing.json()["id"]
                started = await client.post(f"/sessions/{a}/start")
                assert started.status_code == 200, started.text
                assert started.json()["runner_state"] == "RUNNING"

                paused_ids: list[str] = []
                for _ in range(20):
                    created = await client.post("/sessions", json=body)
                    assert created.status_code == 201, created.text
                    session_id = created.json()["id"]
                    began = await client.post(f"/sessions/{session_id}/start")
                    assert began.status_code == 200, began.text
                    assert began.json()["runner_state"] == "RUNNING"
                    stopped = await client.post(f"/sessions/{session_id}/pause")
                    assert stopped.status_code == 200, stopped.text
                    assert stopped.json()["runner_state"] == "OPERATOR_PAUSED"
                    paused_ids.append(session_id)
                assert await _live_count(pool) == 1
                state_counts = await _runner_state_counts(pool)
                assert state_counts == {"RUNNING": 1, "OPERATOR_PAUSED": 20}, state_counts

                before = {
                    session_id: await _read_session(pool, UUID(session_id))
                    for session_id in paused_ids
                }
                # Delay the paused -> RUNNING update after the transaction's live count.
                # Without the limit advisory lock every concurrent resume counts 1 before
                # any of these UPDATEs commits, so more than one is accepted.
                async with _slow_state_transition(
                    limits_urls,
                    name="twenty_resumes_edge",
                    when=(
                        "OLD.runner_state IN ('OPERATOR_PAUSED', 'RESTART_PAUSED') "
                        "AND NEW.runner_state = 'RUNNING'"
                    ),
                ):
                    responses = await asyncio.gather(
                        *(
                            client.post(f"/sessions/{session_id}/resume")
                            for session_id in paused_ids
                        )
                    )
                accepted = [response for response in responses if response.status_code == 200]
                refused = [response for response in responses if response.status_code == 429]
                assert len(accepted) == 1, [
                    (response.status_code, response.text[:200]) for response in responses
                ]
                assert len(refused) == 19
                for response in refused:
                    _assert_limit_response(
                        response,
                        limit="live_sessions",
                        limit_value=2,
                        current=2,
                        action=ACTION_LIVE,
                    )
                winner = accepted[0].json()
                winner_id = winner["id"]
                assert winner_id in paused_ids
                assert winner["runner_state"] == "RUNNING"
                assert await _live_count(pool) == 2

                for session_id in paused_ids:
                    after = await _read_session(pool, UUID(session_id))
                    if session_id == winner_id:
                        assert after["runner"]["runner_state"] == "RUNNING"
                        assert after["checkpoint"] is not None
                        assert _event_types(after["events"]).count("SESSION_RESUMED") == 1
                        assert "SESSION_STARTED" in _event_types(after["events"])
                    else:
                        # A refused resume changes nothing at all.
                        assert after == before[session_id]
                        assert after["runner"]["runner_state"] == "OPERATOR_PAUSED"
                        assert "SESSION_RESUMED" not in _event_types(after["events"])

                state_counts = await _runner_state_counts(pool)
                assert state_counts == {"RUNNING": 2, "OPERATOR_PAUSED": 19}, state_counts
                integrity = await _session_row_counts(pool)
                assert len(integrity) == 21
                for row in integrity:
                    assert (
                        row["states"],
                        row["summaries"],
                        row["configs"],
                        row["truths"],
                    ) == (1, 1, 1, 1)
                assert len(await _api_list_sessions(client)) == 21

    _run(scenario())


def test_a_start_and_a_resume_for_the_last_free_place_have_one_winner(
    limits_urls: DatabaseUrls, tmp_path: Any
) -> None:
    """A start and a resume race for the one free live place; exactly one is accepted.

    One session is already RUNNING with a limit of two. A CREATED session asks to
    start and an OPERATOR_PAUSED session asks to resume at the same time. A BEFORE
    UPDATE trigger delays both transitions after their transaction has counted the
    live sessions, so without the transaction-scoped limit advisory lock both
    commands would count the one free place and both would commit. With the lock
    one finishes and the other reads the full limit and answers 429 without changing
    a row, an event or a task. The order is controlled by the slow trigger as in the
    two parallel start and resume tests above.
    """

    async def scenario() -> None:
        with _running_api(
            limits_urls, tmp_path, name="live-start-resume-edge", OTA_MAX_LIVE_SESSIONS=2
        ) as server:
            async with (
                httpx.AsyncClient(base_url=server.api_url, timeout=30.0) as client,
                _app_pool(limits_urls) as pool,
            ):
                vehicle = await _api_create_vehicle(client)
                scenario_id = await _api_scenario_id(client, "healthy")
                body = _session_body(vehicle["id"], scenario_id)

                existing = await client.post("/sessions", json=body)
                assert existing.status_code == 201, existing.text
                a = existing.json()["id"]
                started = await client.post(f"/sessions/{a}/start")
                assert started.status_code == 200, started.text
                assert started.json()["runner_state"] == "RUNNING"
                assert await _live_count(pool) == 1 == 2 - 1

                created = await client.post("/sessions", json=body)
                assert created.status_code == 201, created.text
                start_candidate = created.json()["id"]

                paused = await client.post("/sessions", json=body)
                assert paused.status_code == 201, paused.text
                resume_candidate = paused.json()["id"]
                began = await client.post(f"/sessions/{resume_candidate}/start")
                assert began.status_code == 200, began.text
                stopped = await client.post(f"/sessions/{resume_candidate}/pause")
                assert stopped.status_code == 200, stopped.text
                assert stopped.json()["runner_state"] == "OPERATOR_PAUSED"
                assert await _live_count(pool) == 1

                before = {
                    session_id: await _read_session(pool, UUID(session_id))
                    for session_id in (start_candidate, resume_candidate)
                }

                # Delay both ways into RUNNING after the transaction's live count.
                async with _slow_state_transition(
                    limits_urls,
                    name="start_resume_edge",
                    when=(
                        "(OLD.runner_state = 'CREATED' "
                        "OR OLD.runner_state IN ('OPERATOR_PAUSED', 'RESTART_PAUSED')) "
                        "AND NEW.runner_state = 'RUNNING'"
                    ),
                ):
                    responses = await asyncio.gather(
                        client.post(f"/sessions/{start_candidate}/start"),
                        client.post(f"/sessions/{resume_candidate}/resume"),
                    )

                accepted = [response for response in responses if response.status_code == 200]
                refused = [response for response in responses if response.status_code == 429]
                assert len(accepted) == 1, [
                    (response.status_code, response.text[:200]) for response in responses
                ]
                assert len(refused) == 1, [
                    (response.status_code, response.text[:200]) for response in responses
                ]
                _assert_limit_response(
                    refused[0],
                    limit="live_sessions",
                    limit_value=2,
                    current=2,
                    action=ACTION_LIVE,
                )

                winner_id = accepted[0].json()["id"]
                assert winner_id in (start_candidate, resume_candidate)
                assert accepted[0].json()["runner_state"] == "RUNNING"
                loser_id = resume_candidate if winner_id == start_candidate else start_candidate
                loser_state = "OPERATOR_PAUSED" if loser_id == resume_candidate else "CREATED"
                assert await _live_count(pool) == 2
                state_counts = await _runner_state_counts(pool)
                assert state_counts == {"RUNNING": 2, loser_state: 1}, state_counts

                for session_id in (start_candidate, resume_candidate):
                    after = await _read_session(pool, UUID(session_id))
                    if session_id == winner_id:
                        assert after["runner"]["runner_state"] == "RUNNING"
                        assert after["checkpoint"] is not None
                        events = _event_types(after["events"])
                        if winner_id == start_candidate:
                            assert events.count("SESSION_STARTED") == 1
                            assert "SESSION_RESUMED" not in events
                        else:
                            assert events.count("SESSION_STARTED") == 1
                            assert events.count("SESSION_RESUMED") == 1
                    else:
                        # The losing command changes nothing: same runner row,
                        # event log, checkpoint, telemetry and session view.
                        assert after == before[session_id]
                        assert after["runner"]["runner_state"] == loser_state
                        assert "SESSION_RESUMED" not in _event_types(after["events"])

                assert len(await _api_list_sessions(client)) == 3
                integrity = await _session_row_counts(pool)
                assert len(integrity) == 3
                for row in integrity:
                    assert (
                        row["states"],
                        row["summaries"],
                        row["configs"],
                        row["truths"],
                    ) == (1, 1, 1, 1)

    _run(scenario())


# --------------------------------------------------------------------------------------
# A stale runtime cannot commit a tick after a speed change
# --------------------------------------------------------------------------------------


def test_a_stale_runtime_cannot_tick_after_a_speed_change(limits_urls: DatabaseUrls) -> None:
    """A runtime loaded before a speed change cannot commit a tick at its old speed.

    ``commit_next_tick`` compares the stored runner row's speed with the runtime's
    speed before planning writes, and the conditional reservation in ``_reserve``
    repeats the speed predicate in its UPDATE. Together they reject a runtime that
    became stale when ``set_speed_transaction`` committed a new speed: with either
    check alone the other still refuses the tick, and without both the old runtime's
    tick would commit at the speed the row no longer has. A runtime loaded after the
    change carries the stored speed and ticks normally.
    """

    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            session_id, epoch, stale_runtime = await _started_session(pool, speed=60)
            assert stale_runtime.speed == 60
            stale_sim_ms = stale_runtime.runner.sim_ms

            changed = await set_speed_transaction(
                pool, session_id=session_id, owner_epoch=epoch, speed=30
            )
            assert changed.changed is True
            assert changed.state.speed == 30
            before = await _read_session(pool, session_id)
            assert before["runner"]["speed"] == "30"
            assert before["runner"]["sim_ms"] == stale_sim_ms
            assert [
                event["payload"]
                for event in before["events"]
                if event["event_type"] == "SPEED_CHANGED"
            ] == [{"old_speed": 60, "new_speed": 30}]

            # The stale runtime still has speed 60. Its tick must be refused before any
            # write: no sim_ms move, event, checkpoint, telemetry, truth or vehicle change.
            with pytest.raises(TickRejected):
                await commit_next_tick(pool, stale_runtime)
            after = await _read_session(pool, session_id)
            assert after == before
            assert after["runner"]["sim_ms"] == before["runner"]["sim_ms"] == stale_sim_ms
            assert after["runner"]["last_event_id"] == before["runner"]["last_event_id"]
            assert after["events"] == before["events"]
            assert after["checkpoint"] == before["checkpoint"]
            assert after["telemetry"] == before["telemetry"]
            assert after["truth"] == before["truth"]
            assert after["vehicle"] == before["vehicle"]
            assert stale_runtime.runner.sim_ms == stale_sim_ms

            # A runtime loaded from the stored row has the new speed and ticks normally.
            loaded = await load_runtime(pool, session_id, expected_epoch=epoch)
            fresh = loaded.runtime
            assert fresh is not None
            assert fresh.speed == 30
            written = await commit_next_tick(pool, fresh)
            assert written.finished is False
            final = await _read_session(pool, session_id)
            assert final["runner"]["speed"] == "30"
            assert final["runner"]["sim_ms"] == before["runner"]["sim_ms"] + 1_000
            assert final["runner"]["last_event_id"] == written.last_event_id
            assert final["runner"]["last_event_id"] > before["runner"]["last_event_id"]
            assert _event_types(final["events"])[: len(before["events"])] == _event_types(
                before["events"]
            )
            _assert_contiguous_event_ids(final["events"])
            assert len(final["telemetry"]) == len(before["telemetry"]) + 1
            assert final["checkpoint"] is not None
            assert final["checkpoint"]["sim_ms"] == final["runner"]["sim_ms"]

    _run(scenario())


# --------------------------------------------------------------------------------------
# DAT-02: the complete event log, its typed payloads and the technician projection
# --------------------------------------------------------------------------------------


def _visible_to_technician(event: Mapping[str, Any]) -> bool:
    return event["visibility"] == "OBSERVED" or (
        event["visibility"] == "ADMIN" and event["event_type"] in ALLOWED_ADMIN_KINDS
    )


def _events_of_type(
    events: Sequence[Mapping[str, Any]], event_type: str
) -> list[Mapping[str, Any]]:
    return [event for event in events if event["event_type"] == event_type]


def test_the_complete_session_event_log_is_contiguous_typed_ordered_and_visible_to_technicians(
    limits_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _app_pool(limits_urls) as pool:
            sessions: dict[str, UUID] = {}

            # 1. Healthy: created, started, paused, two hidden OWNER_CHANGED probes, resumed,
            #    speed changed, telemetry, real stage transitions and natural completion.
            healthy_epoch = await _ownership_epoch(pool)
            healthy = await _create_session(pool, case="healthy", speed=1)
            sessions["healthy"] = healthy
            runtime = (
                await start_session_transaction(pool, session_id=healthy, owner_epoch=healthy_epoch)
            ).runtime
            assert runtime is not None
            tick = await commit_next_tick(pool, runtime)
            assert not tick.finished
            assert runtime.runner.sim_ms == 1_000
            paused = await pause_session_transaction(
                pool, session_id=healthy, owner_epoch=healthy_epoch
            )
            assert paused.state.state is RunnerStatus.OPERATOR_PAUSED
            async with pool.begin() as conn:
                # A PRIVATE probe and an unlisted-ADMIN probe: both are typed
                # OWNER_CHANGED rows, and the technician projection must hide them.
                await append_event(
                    conn,
                    healthy,
                    OwnerChangedPayload(
                        owner_epoch=HIDDEN_ADMIN_EPOCH,
                        previous_epoch=HIDDEN_PREVIOUS_EPOCH,
                    ),
                    visibility="ADMIN",
                    sim_ms=1_000,
                )
                await append_event(
                    conn,
                    healthy,
                    OwnerChangedPayload(
                        owner_epoch=HIDDEN_PRIVATE_EPOCH,
                        previous_epoch=HIDDEN_PREVIOUS_EPOCH,
                    ),
                    visibility="PRIVATE",
                    sim_ms=1_000,
                )
            resumed = await resume_session_transaction(
                pool, session_id=healthy, owner_epoch=healthy_epoch
            )
            assert resumed.state is RunnerStatus.RUNNING
            speed_changed = await set_speed_transaction(
                pool, session_id=healthy, owner_epoch=healthy_epoch, speed=5
            )
            assert speed_changed.state.speed == 5
            loaded = await load_runtime(pool, healthy, expected_epoch=healthy_epoch)
            runtime = loaded.runtime
            assert runtime is not None
            while True:
                written = await commit_next_tick(pool, runtime)
                if written.finished:
                    break

            # 2. Stale display: a diagnosis opens and recovers before natural completion.
            stale_epoch = await _ownership_epoch(pool)
            stale = await _create_session(pool, case="stale_display")
            sessions["stale_display"] = stale
            runtime = (
                await start_session_transaction(pool, session_id=stale, owner_epoch=stale_epoch)
            ).runtime
            assert runtime is not None
            while True:
                if (await commit_next_tick(pool, runtime)).finished:
                    break

            # 3. Actual stall: a diagnosis opens and ends unresolved at natural failure.
            stall_epoch = await _ownership_epoch(pool)
            stall = await _create_session(pool, case="actual_stall")
            sessions["actual_stall"] = stall
            runtime = (
                await start_session_transaction(pool, session_id=stall, owner_epoch=stall_epoch)
            ).runtime
            assert runtime is not None
            while True:
                if (await commit_next_tick(pool, runtime)).finished:
                    break

            # 4. Restart: takeover writes RESTART_PAUSED, resume writes SESSION_RESUMED and
            #    cancel writes SESSION_CANCELLED; the log has no natural finish.
            restart_epoch = await _ownership_epoch(pool)
            restarted = await _create_session(pool, case="healthy")
            sessions["restart"] = restarted
            runtime = (
                await start_session_transaction(
                    pool, session_id=restarted, owner_epoch=restart_epoch
                )
            ).runtime
            assert runtime is not None
            for _ in range(5):
                assert not (await commit_next_tick(pool, runtime)).finished
            new_epoch = await take_over(pool, RestartReason.BACKEND_RESTART)
            assert new_epoch == restart_epoch + 1
            loaded = await load_runtime(pool, restarted, expected_epoch=new_epoch)
            assert loaded.runtime is None
            assert loaded.runner.state is RunnerStatus.RESTART_PAUSED
            resumed = await resume_session_transaction(
                pool, session_id=restarted, owner_epoch=new_epoch
            )
            assert resumed.state is RunnerStatus.RUNNING
            runtime = (await load_runtime(pool, restarted, expected_epoch=new_epoch)).runtime
            assert runtime is not None
            for _ in range(3):
                assert not (await commit_next_tick(pool, runtime)).finished
            cancelled = await cancel_session_transaction(
                pool, session_id=restarted, owner_epoch=new_epoch
            )
            assert cancelled.state.state is RunnerStatus.CANCELLED

            # 5. Limit: a telemetry budget ends the run with RESOURCE_LIMIT and no finish.
            limit_epoch = await _ownership_epoch(pool)
            telemetry_limit = Limits(max_telemetry_samples=4)
            limited = await _create_session(pool, case="healthy", limits=telemetry_limit)
            sessions["limit"] = limited
            runtime = (
                await start_session_transaction(
                    pool,
                    session_id=limited,
                    owner_epoch=limit_epoch,
                    limits=telemetry_limit,
                )
            ).runtime
            assert runtime is not None
            while True:
                if (await commit_next_tick(pool, runtime, limits=telemetry_limit)).finished:
                    break

            raw = {
                name: await _read_session(pool, session_id) for name, session_id in sessions.items()
            }

        # ---- every log: contiguous ids, order, time, visibility, version and typed payload
        for name, data in raw.items():
            events = data["events"]
            _assert_contiguous_event_ids(events)
            assert events[0]["event_type"] == "SESSION_CREATED", name
            assert events[0]["event_id"] == 1, name
            sims = [int(event["sim_ms"]) for event in events]
            assert sims == sorted(sims), f"{name}: sim_ms is not nondecreasing: {sims}"
            # Event order is event_id (the log is read ORDER BY event_id, and the ids are
            # contiguous) with nondecreasing sim_ms. recorded_at is only the UTC time at
            # which the writing transaction started: it is not an ordering key, so two
            # rows may tie or a later row may carry an earlier recorded_at after the
            # wall clock steps back. Only its UTC datetime type is asserted.
            for event in events:
                _assert_recorded_at_is_utc(event)
                expected_version = (
                    2 if event["event_type"] in {"SESSION_STARTED", "SESSION_RESUMED"} else 1
                )
                assert event["schema_version"] == expected_version, (name, event)
                _assert_typed_payload(event)
                event_type = event["event_type"]
                if event_type in ALLOWED_ADMIN_KINDS:
                    assert event["visibility"] == "ADMIN", (name, event)
                elif event_type in OBSERVED_KINDS:
                    assert event["visibility"] == "OBSERVED", (name, event)
                elif event_type == "STAGE_CHANGED":
                    assert event["visibility"] == "PRIVATE", (name, event)
                elif event_type == "OWNER_CHANGED":
                    assert event["visibility"] in {"ADMIN", "PRIVATE"}, (name, event)
                else:
                    raise AssertionError(f"unexpected event type in the complete log: {event_type}")
            assert data["runner"]["last_event_id"] == len(events), name
            assert data["session"]["id"] == sessions[name]

        # ---- session 1: healthy, one of every lifecycle/speed kind plus hidden probes
        healthy_data = raw["healthy"]
        healthy_events = healthy_data["events"]
        assert _event_types(healthy_events)[:16] == [
            "SESSION_CREATED",
            "SESSION_STARTED",
            "TELEMETRY_RECEIVED",
            "ASSESSMENT_CHANGED",
            "STAGE_CHANGED",
            "TELEMETRY_RECEIVED",
            "ASSESSMENT_CHANGED",
            "SESSION_PAUSED",
            "OWNER_CHANGED",
            "OWNER_CHANGED",
            "SESSION_RESUMED",
            "SPEED_CHANGED",
            "STAGE_CHANGED",
            "TELEMETRY_RECEIVED",
            "ASSESSMENT_CHANGED",
            "TELEMETRY_RECEIVED",
        ]
        assert _event_types(healthy_events)[-1] == "SESSION_FINISHED"
        assert _event_types(healthy_events)[-4:] == [
            "STAGE_CHANGED",
            "TELEMETRY_RECEIVED",
            "ASSESSMENT_CHANGED",
            "SESSION_FINISHED",
        ]
        assert Counter(_event_types(healthy_events)) == {
            "SESSION_CREATED": 1,
            "SESSION_STARTED": 1,
            "SESSION_PAUSED": 1,
            "SESSION_RESUMED": 1,
            "SPEED_CHANGED": 1,
            "TELEMETRY_RECEIVED": 221,
            "ASSESSMENT_CHANGED": 12,
            "STAGE_CHANGED": 9,
            "OWNER_CHANGED": 2,
            "SESSION_FINISHED": 1,
        }
        assert healthy_data["runner"]["runner_state"] == "FINISHED"
        assert healthy_data["runner"]["stop_reason"] == "COMPLETED"
        assert healthy_data["runner"]["sim_ms"] == 1_095_000
        assert healthy_data["summary"]["observed_outcome"] == "COMPLETED"
        assert healthy_data["truth"]["internal_outcome"] == "COMPLETED"
        assert healthy_data["truth"]["installed_version"] == TARGET_VERSION
        assert healthy_data["vehicle"]["last_confirmed_version"] == TARGET_VERSION
        assert (
            len(healthy_data["telemetry"])
            == 221
            == len(_events_of_type(healthy_events, "TELEMETRY_RECEIVED"))
        )
        assert len(healthy_data["findings"]) == 0

        vehicle_id = str(healthy_data["session"]["vehicle_id"])
        _assert_event(
            healthy_events[0],
            event_type="SESSION_CREATED",
            event_id=1,
            sim_ms=0,
            payload={
                "vehicle_id": vehicle_id,
                "starting_version": STARTING_VERSION,
                "target_version": TARGET_VERSION,
            },
        )
        _assert_event(
            healthy_events[1],
            event_type="SESSION_STARTED",
            event_id=2,
            sim_ms=0,
            payload={"speed": 1, "engine_version": ENGINE_VERSION},
            schema_version=2,
        )
        _assert_event(
            healthy_events[2],
            event_type="TELEMETRY_RECEIVED",
            event_id=3,
            sim_ms=0,
            visibility="OBSERVED",
            payload={
                "source_sequence": 1,
                "source_sim_ms": 0,
                "delivered_sim_ms": 0,
                "reported_stage": "IDLE",
                "heartbeat": True,
                "terminal_report": False,
            },
        )
        _assert_event(
            healthy_events[4],
            event_type="STAGE_CHANGED",
            event_id=5,
            sim_ms=1_000,
            visibility="PRIVATE",
            payload={"from_stage": "IDLE", "to_stage": "UPDATE_AVAILABLE"},
        )
        _assert_event(
            healthy_events[5],
            event_type="TELEMETRY_RECEIVED",
            event_id=6,
            sim_ms=1_000,
            visibility="OBSERVED",
            payload={
                "source_sequence": 2,
                "source_sim_ms": 1_000,
                "delivered_sim_ms": 1_000,
                "reported_stage": "UPDATE_AVAILABLE",
                "heartbeat": False,
                "terminal_report": False,
            },
        )
        _assert_event(
            healthy_events[7],
            event_type="SESSION_PAUSED",
            event_id=8,
            sim_ms=1_000,
            payload={"reason": "OPERATOR"},
        )
        _assert_event(
            healthy_events[8],
            event_type="OWNER_CHANGED",
            event_id=9,
            sim_ms=1_000,
            visibility="ADMIN",
            payload={
                "owner_epoch": HIDDEN_ADMIN_EPOCH,
                "previous_epoch": HIDDEN_PREVIOUS_EPOCH,
            },
        )
        _assert_event(
            healthy_events[9],
            event_type="OWNER_CHANGED",
            event_id=10,
            sim_ms=1_000,
            visibility="PRIVATE",
            payload={
                "owner_epoch": HIDDEN_PRIVATE_EPOCH,
                "previous_epoch": HIDDEN_PREVIOUS_EPOCH,
            },
        )
        _assert_event(
            healthy_events[10],
            event_type="SESSION_RESUMED",
            event_id=11,
            sim_ms=1_000,
            payload={"speed": 1, "engine_version": ENGINE_VERSION},
            schema_version=2,
        )
        _assert_event(
            healthy_events[11],
            event_type="SPEED_CHANGED",
            event_id=12,
            sim_ms=1_000,
            payload={"old_speed": 1, "new_speed": 5},
        )
        _assert_event(
            healthy_events[12],
            event_type="STAGE_CHANGED",
            event_id=13,
            sim_ms=5_000,
            visibility="PRIVATE",
            payload={"from_stage": "UPDATE_AVAILABLE", "to_stage": "PRECHECK"},
        )
        _assert_event(
            healthy_events[-1],
            event_type="SESSION_FINISHED",
            event_id=len(healthy_events),
            sim_ms=1_095_000,
            payload={"observed_outcome": "COMPLETED"},
        )
        # A transition row and its private STAGE_CHANGED event describe the same change.
        stage_events = _events_of_type(healthy_events, "STAGE_CHANGED")
        assert len(stage_events) == len(healthy_data["transitions"]) == 9
        for stage_event, transition in zip(stage_events, healthy_data["transitions"], strict=True):
            assert stage_event["event_id"] == transition["event_id"]
            assert stage_event["sim_ms"] == transition["sim_ms"]
            assert stage_event["payload"] == {
                "from_stage": transition["from_stage"],
                "to_stage": transition["to_stage"],
            }
        assert healthy_data["transitions"][-1]["to_stage"] == "COMPLETED"
        last_telemetry = healthy_data["telemetry"][-1]
        assert last_telemetry["source_sim_ms"] == 1_095_000
        assert last_telemetry["delivered_sim_ms"] == 1_095_000
        assert last_telemetry["terminal_report"] is True
        assert last_telemetry["reported_stage"] == "COMPLETED"
        assert last_telemetry["reported_version"] == TARGET_VERSION

        # ---- session 2: a diagnosis opens and recovers (resolution), then natural finish
        stale_data = raw["stale_display"]
        stale_events = stale_data["events"]
        stale_counts = Counter(_event_types(stale_events))
        assert stale_counts == {
            "SESSION_CREATED": 1,
            "SESSION_STARTED": 1,
            "TELEMETRY_RECEIVED": 221,
            "ASSESSMENT_CHANGED": 15,
            "STAGE_CHANGED": 9,
            "FINDING_OPENED": 1,
            "FINDING_RECOVERED": 1,
            "SESSION_FINISHED": 1,
        }
        opened = _events_of_type(stale_events, "FINDING_OPENED")[0]
        recovered = _events_of_type(stale_events, "FINDING_RECOVERED")[0]
        assert opened["sim_ms"] == 555_000
        assert recovered["sim_ms"] == 735_000
        assert opened["event_id"] < recovered["event_id"] < len(stale_events)
        assert opened["visibility"] == recovered["visibility"] == "OBSERVED"
        assert (
            opened["payload"]["code"]
            == recovered["payload"]["code"]
            == ("PROGRESS_REPORTING_MISMATCH")
        )
        assert opened["payload"]["status_after"] == "OPEN"
        assert recovered["payload"]["status_after"] == "RESOLVED"
        assert opened["payload"]["evidence"]["phase"] == "FINDING_OPENED"
        assert recovered["payload"]["evidence"]["phase"] == "FINDING_RECOVERED"
        assert opened["payload"]["occurrence_id"] == recovered["payload"]["occurrence_id"]
        assert len(stale_data["findings"]) == 1
        assert stale_data["findings"][0]["status"] == "RESOLVED"
        assert stale_data["findings"][0]["occurrence_id"] == opened["payload"]["occurrence_id"]
        assert _event_types(stale_events)[-1] == "SESSION_FINISHED"
        assert stale_events[-1]["payload"] == {"observed_outcome": "COMPLETED"}
        assert stale_events[-1]["sim_ms"] == 1_095_000
        assert len(stale_data["telemetry"]) == 221

        # ---- session 3: a diagnosis ends unresolved at natural failure
        stall_data = raw["actual_stall"]
        stall_events = stall_data["events"]
        stall_counts = Counter(_event_types(stall_events))
        assert stall_counts == {
            "SESSION_CREATED": 1,
            "SESSION_STARTED": 1,
            "TELEMETRY_RECEIVED": 150,
            "ASSESSMENT_CHANGED": 12,
            "STAGE_CHANGED": 5,
            "FINDING_OPENED": 1,
            "FINDING_ENDED_UNRESOLVED": 1,
            "SESSION_FINISHED": 1,
        }
        stall_opened = _events_of_type(stall_events, "FINDING_OPENED")[0]
        stall_ended = _events_of_type(stall_events, "FINDING_ENDED_UNRESOLVED")[0]
        assert stall_opened["sim_ms"] == 560_000
        assert stall_ended["sim_ms"] == 740_000
        assert stall_opened["event_id"] < stall_ended["event_id"] < len(stall_events)
        assert (
            stall_opened["payload"]["code"]
            == stall_ended["payload"]["code"]
            == ("DOWNLOAD_STALLED")
        )
        assert stall_opened["payload"]["status_after"] == "OPEN"
        assert stall_ended["payload"]["status_after"] == "ENDED_UNRESOLVED"
        assert stall_opened["payload"]["occurrence_id"] == stall_ended["payload"]["occurrence_id"]
        assert _event_types(stall_events)[-1] == "SESSION_FINISHED"
        assert stall_events[-1]["payload"] == {"observed_outcome": "FAILED"}
        assert stall_events[-1]["sim_ms"] == 740_000
        assert stall_data["runner"]["stop_reason"] == "TRANSFER_TIMEOUT"
        assert stall_data["truth"]["internal_outcome"] == "FAILED"
        assert stall_data["truth"]["failure_reason"] == "TRANSFER_TIMEOUT"
        assert stall_data["truth"]["installed_version"] == STARTING_VERSION
        assert stall_data["vehicle"]["last_confirmed_version"] == STARTING_VERSION
        assert stall_data["summary"]["observed_outcome"] == "FAILED"

        # ---- session 4: takeover restart pause, resume and a real cancel
        restart_data = raw["restart"]
        restart_events = restart_data["events"]
        assert _event_types(restart_events) == [
            "SESSION_CREATED",
            "SESSION_STARTED",
            "TELEMETRY_RECEIVED",
            "ASSESSMENT_CHANGED",
            "STAGE_CHANGED",
            "TELEMETRY_RECEIVED",
            "ASSESSMENT_CHANGED",
            "STAGE_CHANGED",
            "TELEMETRY_RECEIVED",
            "ASSESSMENT_CHANGED",
            "RESTART_PAUSED",
            "SESSION_RESUMED",
            "SESSION_CANCELLED",
        ]
        assert [event["sim_ms"] for event in restart_events] == [
            0,
            0,
            0,
            0,
            1_000,
            1_000,
            1_000,
            5_000,
            5_000,
            5_000,
            5_000,
            5_000,
            8_000,
        ]
        _assert_event(
            restart_events[10],
            event_type="RESTART_PAUSED",
            event_id=11,
            sim_ms=5_000,
            payload={"reason": "BACKEND_RESTART", "previous_state": "RUNNING"},
        )
        _assert_event(
            restart_events[11],
            event_type="SESSION_RESUMED",
            event_id=12,
            sim_ms=5_000,
            payload={"speed": "instant", "engine_version": ENGINE_VERSION},
            schema_version=2,
        )
        _assert_event(
            restart_events[12],
            event_type="SESSION_CANCELLED",
            event_id=13,
            sim_ms=8_000,
            payload={},
        )
        assert _event_types(restart_events).count("SESSION_FINISHED") == 0
        assert "RESOURCE_LIMIT" not in _event_types(restart_events)
        assert restart_data["runner"]["runner_state"] == "CANCELLED"
        assert restart_data["runner"]["stop_reason"] == "CANCELLED"
        assert restart_data["runner"]["sim_ms"] == 8_000
        assert restart_data["runner"]["last_event_id"] == 13
        assert restart_data["runner"]["owner_epoch"] == new_epoch
        assert restart_data["summary"]["observed_outcome"] == "PENDING"
        assert restart_data["vehicle"]["last_confirmed_version"] == STARTING_VERSION

        # ---- session 5: telemetry limit ends in RESOURCE_LIMIT, with no SESSION_FINISHED
        limit_data = raw["limit"]
        limit_events = limit_data["events"]
        limit_counts = Counter(_event_types(limit_events))
        assert limit_counts == {
            "SESSION_CREATED": 1,
            "SESSION_STARTED": 1,
            "TELEMETRY_RECEIVED": 4,
            "ASSESSMENT_CHANGED": 3,
            "STAGE_CHANGED": 2,
            "RESOURCE_LIMIT": 1,
        }
        assert _event_types(limit_events)[-1] == "RESOURCE_LIMIT"
        assert [event["sim_ms"] for event in limit_events[-1:]] == [14_000]
        _assert_resource_limit_event(
            limit_events[-1],
            event_id=12,
            sim_ms=14_000,
            resource="telemetry_samples",
            limit=4,
            observed_outcome="UNCONFIRMED",
        )
        assert "SESSION_FINISHED" not in _event_types(limit_events)
        assert limit_data["runner"]["runner_state"] == "FINISHED"
        assert limit_data["runner"]["stop_reason"] == "RESOURCE_LIMIT"
        assert limit_data["runner"]["last_event_id"] == 12
        assert limit_data["summary"]["observed_outcome"] == "UNCONFIRMED"
        assert limit_data["truth"]["internal_outcome"] == "PENDING"
        assert limit_data["vehicle"]["last_confirmed_version"] == STARTING_VERSION
        assert len(limit_data["telemetry"]) == 4

        # ---- the product-written kinds plus the OWNER_CHANGED visibility probe
        product_kinds = ALLOWED_ADMIN_KINDS | {
            "TELEMETRY_RECEIVED",
            "ASSESSMENT_CHANGED",
            "STAGE_CHANGED",
            "FINDING_OPENED",
            "FINDING_RECOVERED",
            "FINDING_ENDED_UNRESOLVED",
        }
        all_raw_kinds = {event["event_type"] for data in raw.values() for event in data["events"]}
        assert all_raw_kinds == product_kinds | {"OWNER_CHANGED"}
        assert all_raw_kinds >= ALLOWED_ADMIN_KINDS
        assert "OWNER_CHANGED" not in product_kinds

        # ---- the technician view shows only OBSERVED rows and the nine allowed ADMIN kinds
        async with connected(limits_urls.technician_dsn) as conn:
            event_view_columns = [
                row["column_name"]
                for row in await conn.fetch(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'technician' AND table_name = 'session_events' "
                    "ORDER BY ordinal_position"
                )
            ]
            technician_rows = [
                dict(row)
                for row in await conn.fetch(
                    "SELECT session_id, event_id, sim_ms, recorded_at, event_type, "
                    "schema_version, payload FROM technician.session_events "
                    "ORDER BY session_id, event_id"
                )
            ]
            technician_sessions = [
                dict(row) for row in await conn.fetch("SELECT * FROM technician.sessions")
            ]
            technician_text = "\n".join(
                row["row_text"]
                for row in await conn.fetch(
                    "SELECT row_to_json(v)::text AS row_text FROM technician.session_events AS v"
                )
            )
        for row in technician_rows:
            raw_payload = row["payload"]
            row["payload"] = (
                json.loads(raw_payload) if isinstance(raw_payload, str) else raw_payload
            )
        assert event_view_columns == [
            "session_id",
            "event_id",
            "sim_ms",
            "recorded_at",
            "event_type",
            "schema_version",
            "payload",
        ]
        assert "visibility" not in event_view_columns
        assert len(technician_rows) > 0
        for name, data in raw.items():
            session_id = sessions[name]
            raw_events = data["events"]
            expected = [event for event in raw_events if _visible_to_technician(event)]
            visible_rows = [row for row in technician_rows if row["session_id"] == session_id]
            visible_rows.sort(key=lambda row: row["event_id"])
            # 0004: the view's event_id is the public number: 1..n in internal order.
            assert [row["event_id"] for row in visible_rows] == list(range(1, len(expected) + 1)), (
                name
            )
            for row, event in zip(visible_rows, expected, strict=True):
                assert row["event_type"] == event["event_type"], name
                assert row["sim_ms"] == event["sim_ms"], name
                assert row["recorded_at"] == event["recorded_at"], name
                assert row["schema_version"] == event["schema_version"], name
                assert row["payload"] == event["payload"], name
                # The view's payload also validates against the typed model.
                model = payload_model_for(EventType(row["event_type"]), row["schema_version"])
                assert (
                    model.model_validate(row["payload"]).model_dump(mode="json") == (row["payload"])
                )
            hidden = [event for event in raw_events if not _visible_to_technician(event)]
            assert hidden, f"{name}: the raw log has no hidden row to prove the filter"

        tech_types = {row["event_type"] for row in technician_rows}
        assert tech_types >= ALLOWED_ADMIN_KINDS
        assert tech_types - ALLOWED_ADMIN_KINDS == {
            "TELEMETRY_RECEIVED",
            "ASSESSMENT_CHANGED",
            "FINDING_OPENED",
            "FINDING_RECOVERED",
            "FINDING_ENDED_UNRESOLVED",
        }
        assert "STAGE_CHANGED" not in tech_types
        assert "OWNER_CHANGED" not in tech_types
        assert tech_types <= (ALLOWED_ADMIN_KINDS | OBSERVED_KINDS)

        # The PRIVATE stage transitions and the two hidden OWNER_CHANGED probes exist in
        # the raw log and never reach the technician projection or its payload text.
        healthy_hidden = [
            (event["event_id"], event["event_type"], event["visibility"])
            for event in healthy_events
            if not _visible_to_technician(event)
        ]
        assert ("OWNER_CHANGED", "ADMIN") in [
            (event_type, visibility) for _, event_type, visibility in healthy_hidden
        ]
        assert ("OWNER_CHANGED", "PRIVATE") in [
            (event_type, visibility) for _, event_type, visibility in healthy_hidden
        ]
        assert sum(1 for _, event_type, _ in healthy_hidden if event_type == "STAGE_CHANGED") == 9
        healthy_visible_ids = {
            row["event_id"] for row in technician_rows if row["session_id"] == healthy
        }
        healthy_visible_total = sum(1 for event in healthy_events if _visible_to_technician(event))
        assert healthy_visible_ids == set(range(1, healthy_visible_total + 1))
        for marker in (HIDDEN_ADMIN_EPOCH, HIDDEN_PRIVATE_EPOCH, HIDDEN_PREVIOUS_EPOCH):
            assert str(marker) not in technician_text
        healthy_json = json.dumps([event["payload"] for event in healthy_events])
        for marker in (HIDDEN_ADMIN_EPOCH, HIDDEN_PRIVATE_EPOCH):
            assert str(marker) in healthy_json

        # The session rows technicians read are the unchanged view: no stop_reason or
        # owner_epoch, no requested/achieved overlay, and the public columns agree.
        assert len(technician_sessions) == 5
        by_id = {str(row["id"]): row for row in technician_sessions}
        for name, data in raw.items():
            row = by_id[str(sessions[name])]
            assert set(row) == set(support.SESSION_VIEW_FIELDS), name
            assert "stop_reason" not in row and "owner_epoch" not in row, name
            assert row["runner_state"] == data["runner"]["runner_state"], name
            # last_event_id is the public count, not the internal event cursor.
            assert row["last_event_id"] == data["runner"]["last_public_id"], name
            assert row["last_event_id"] == sum(
                1 for event in data["events"] if _visible_to_technician(event)
            ), name
            assert row["sim_ms"] == data["runner"]["sim_ms"], name
            assert row["observed_outcome"] == data["summary"]["observed_outcome"], name
            assert row["pause_reason"] == data["runner"]["pause_reason"], name

    _run(scenario())


# --------------------------------------------------------------------------------------
# The per-session budgets come from the server settings, not only from a passed Limits
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    (
        "override",
        "value",
        "resource",
        "limit",
        "expected_sim",
        "expected_last",
        "expected_telemetry",
        "expected_public",
    ),
    [
        (
            "OTA_MAX_TELEMETRY_SAMPLES",
            "4",
            "telemetry_samples",
            4,
            14_000,
            12,
            4,
            10,
        ),
        (
            "OTA_MAX_EVENT_ROWS",
            "10",
            "event_rows",
            10,
            4_000,
            8,
            2,
            7,
        ),
    ],
    ids=["telemetry_samples_override", "event_rows_override"],
)
def test_a_server_limit_override_ends_a_running_session_with_resource_limit(
    limits_urls: DatabaseUrls,
    tmp_path: Any,
    override: str,
    value: str,
    resource: str,
    limit: int,
    expected_sim: int,
    expected_last: int,
    expected_telemetry: int,
    expected_public: int,
) -> None:
    async def scenario() -> None:
        with _running_api(
            limits_urls, tmp_path, name=f"server-{resource}", **{override: value}
        ) as server:
            async with (
                httpx.AsyncClient(base_url=server.api_url, timeout=30.0) as client,
                _app_pool(limits_urls) as pool,
            ):
                vehicle = await _api_create_vehicle(client)
                scenario_id = await _api_scenario_id(client, "healthy")
                created = await client.post(
                    "/sessions", json=_session_body(vehicle["id"], scenario_id, speed="instant")
                )
                assert created.status_code == 201, created.text
                session_id = created.json()["id"]
                started = await client.post(f"/sessions/{session_id}/start")
                assert started.status_code == 200, started.text
                assert started.json()["runner_state"] in {"RUNNING", "FINISHED"}

                # Wait for the state, never a fixed short sleep.
                deadline = time.monotonic() + 30.0
                body: dict[str, Any] = {}
                while time.monotonic() < deadline:
                    response = await client.get(f"/sessions/{session_id}")
                    assert response.status_code == 200, response.text
                    body = response.json()
                    if body["runner_state"] == "FINISHED":
                        break
                    await asyncio.sleep(0.05)
                assert body["runner_state"] == "FINISHED", body

                after = await _read_session(pool, UUID(session_id))
                assert after["runner"]["runner_state"] == "FINISHED"
                assert after["runner"]["stop_reason"] == "RESOURCE_LIMIT"
                assert after["runner"]["sim_ms"] == expected_sim
                assert after["runner"]["last_event_id"] == expected_last
                assert after["runner"]["last_event_id"] == len(after["events"])
                assert body["sim_ms"] == expected_sim
                assert body["last_event_id"] == expected_public
                assert body["observed_outcome"] == "UNCONFIRMED"
                assert after["runner"]["last_public_id"] == expected_public
                assert _event_types(after["events"])[-1] == "RESOURCE_LIMIT"
                assert "SESSION_FINISHED" not in _event_types(after["events"])
                _assert_resource_limit_event(
                    after["events"][-1],
                    event_id=expected_last,
                    sim_ms=expected_sim,
                    resource=resource,
                    limit=limit,
                    observed_outcome="UNCONFIRMED",
                )
                assert after["summary"]["observed_outcome"] == "UNCONFIRMED"
                assert after["truth"]["internal_outcome"] == "PENDING"
                assert after["truth"]["failure_reason"] is None
                assert after["vehicle"]["last_confirmed_version"] == STARTING_VERSION
                _assert_contiguous_event_ids(after["events"])
                assert len(after["telemetry"]) == expected_telemetry
                assert (
                    len(_events_of_type(after["events"], "TELEMETRY_RECEIVED"))
                    == expected_telemetry
                )
                assert len(after["transitions"]) == len(
                    _events_of_type(after["events"], "STAGE_CHANGED")
                )

    _run(scenario())
