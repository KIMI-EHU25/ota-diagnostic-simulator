"""Runner speed: injectable clock, waiting intervals, pause, slow ticks and instant.

Every controlled-clock test runs the real ``RunnerSupervisor`` in-process against a
disposable database with a :class:`ManualClock`, so the runner cannot tick between two
inspections.  The clock is advanced deterministically:

* the cadence tests advance to the next due time exactly (one tick per advance);
* the seven-speed sweep and the pause scenario advance in coarse steps.  That is the
  documented behaviour of an overdue tick - the overdue tick and the next one run at
  once, then the schedule restarts from now - so no speed catches up, and all 28 full
  core runs finish in about as long as the database needs to commit them;
* the real-time test and the achieved-speed measurements use :class:`SystemClock` and
  the real HTTP API.

Every session in a comparison has the same deterministic seed; after the run the
normalised rows (no identifiers, no wall-clock times, no requested-speed setting) must
be equal.
"""

from __future__ import annotations

import asyncio
import itertools
import json
import random
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import asyncpg
import httpx
import pytest

from ota_sim.api import writes
from ota_sim.persistence.pools import ApplicationPool, TechnicianPool
from ota_sim.runner import service as runner_service
from ota_sim.runner.clock import ManualClock, SystemClock
from ota_sim.runner.limits import Limits
from ota_sim.runner.service import RunnerSupervisor
from ota_sim.runner.state import RunnerStatus
from ota_sim.runner.store import commit_next_tick, start_session_transaction

from . import support
from .support import DatabaseUrls, connected
from .test_runner_db import (
    _assert_contiguous_ids,
    all_session_rows,
    assert_checkpoint_tuple,
    semantic_state,
    session_state,
)

pytestmark = pytest.mark.integration

CASES = ("healthy", "actual_stall", "stale_display", "missing_telemetry")
SPEEDS: tuple[int | str, ...] = (1, 5, 10, 30, 60, 120, "instant")
TICK_MS = 1000
TARGET_VERSION = "SYN-1.5.0"

# Final simulated time, observed outcome and finding count of each complete core case.
CASE_FINALS: dict[str, tuple[int, str]] = {
    "healthy": (1_095_000, "COMPLETED"),
    "actual_stall": (740_000, "FAILED"),
    "stale_display": (1_095_000, "COMPLETED"),
    "missing_telemetry": (1_095_000, "UNCONFIRMED"),
}
CASE_FINDINGS: dict[str, int] = {
    "healthy": 0,
    "actual_stall": 1,
    "stale_display": 1,
    "missing_telemetry": 1,
}

# A complete healthy scenario of 16 ticks with the same stages and outcome, used by the
# timing tests that do not need the full 1095-tick healthy download.  It is merged into
# private.simulation_configs before the start.
SHORT_HEALTHY_CONFIG: dict[str, Any] = {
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
}
SHORT_TICKS = 16

# The product live-session limit is 10.  Multi-session sweeps raise it so that all runs
# share one supervisor and one clock; the instant-controls test keeps the real value 10.
SWEEP_LIMITS = Limits(max_live_sessions=200)
INSTANT_LIMITS = Limits(max_live_sessions=10)

# Deterministic seeds for the twenty pause seconds: five per core case.
PAUSE_SEEDS: dict[str, int] = {
    "healthy": 1201,
    "actual_stall": 1202,
    "stale_display": 1203,
    "missing_telemetry": 1204,
}
PAUSE_BOUNDS: dict[str, int] = {
    "healthy": 1000,
    "actual_stall": 700,
    "stale_display": 1000,
    "missing_telemetry": 1000,
}
PAUSES_PER_CASE = 5
ONE_DAY_SECONDS = 86_400.0


# --------------------------------------------------------------------------------------
# Disposable databases and API server
# --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def speed_urls(db_urls: DatabaseUrls, database_ready: DatabaseUrls) -> Iterator[DatabaseUrls]:
    """A database of its own, so no other module's API server can own these sessions."""

    database = support.derived_database_name(db_urls, "runner_speed")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        support.bootstrap_session_database(urls)
        yield urls
    finally:
        support.drop_database(db_urls, database)


@pytest.fixture(autouse=True)
def speed_database(speed_urls: DatabaseUrls) -> Iterator[DatabaseUrls]:
    support.reset_database(speed_urls)
    yield speed_urls


@pytest.fixture(scope="module")
def measure_urls(db_urls: DatabaseUrls, database_ready: DatabaseUrls) -> Iterator[DatabaseUrls]:
    """The database of the one real-time achieved-speed measurement test."""

    database = support.derived_database_name(db_urls, "runner_speed_measure")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        support.bootstrap_session_database(urls)
        yield urls
    finally:
        support.drop_database(db_urls, database)


@pytest.fixture(scope="module")
def measure_server(
    measure_urls: DatabaseUrls, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[support.ApiServer]:
    log_path = tmp_path_factory.mktemp("runner-speed-measure") / "api.log"
    server = support.start_api_server(
        measure_urls, log_path, extra_env={"OTA_MAX_LIVE_SESSIONS": "50"}
    )
    try:
        yield server
    finally:
        server.stop()


@pytest.fixture
def measure_database(
    measure_urls: DatabaseUrls, measure_server: support.ApiServer
) -> Iterator[DatabaseUrls]:
    support.reset_database(measure_urls)
    yield measure_urls


# --------------------------------------------------------------------------------------
# Controlled-clock helpers
# --------------------------------------------------------------------------------------


async def _wait_until(predicate: Callable[[], Any], *, timeout: float, what: str) -> Any:
    """Poll a state predicate (sync or coroutine) until it is true or the timeout passes."""

    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return value
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout:.0f}s waiting for {what}")
        await asyncio.sleep(0.002)


def _pools(urls: DatabaseUrls) -> tuple[ApplicationPool, TechnicianPool]:
    return (
        ApplicationPool(urls.app.render_as_string(hide_password=False)),
        TechnicianPool(urls.technician.render_as_string(hide_password=False)),
    )


async def _ready(supervisor: RunnerSupervisor) -> None:
    await _wait_until(lambda: supervisor.ready, timeout=30.0, what="supervisor ownership")


async def _create_session(
    pool: ApplicationPool,
    owner: asyncpg.Connection,
    case: str,
    *,
    speed: int | str,
    seed: int = 42,
) -> UUID:
    """A fresh case session on the seeded vehicle, created but not started."""

    vehicle_id = await owner.fetchval(
        "SELECT id FROM observed.vehicles WHERE synthetic_code = 'SYN-VEH-001'"
    )
    scenario_id = await owner.fetchval(
        "SELECT id FROM private.scenario_presets WHERE slug = $1", case
    )
    return await writes.create_session(
        pool,
        vehicle_id=UUID(str(vehicle_id)),
        scenario_id=UUID(str(scenario_id)),
        target_version=TARGET_VERSION,
        seed=seed,
        speed=speed,
    )


async def _shorten_healthy(owner: asyncpg.Connection, session_id: UUID) -> None:
    """Replace the healthy download with the same stages in 16 seconds instead of 1095."""

    await owner.execute(
        "UPDATE private.simulation_configs SET config = config || $2::jsonb WHERE session_id = $1",
        session_id,
        json.dumps(SHORT_HEALTHY_CONFIG),
    )


async def _runner_rows(
    owner: asyncpg.Connection, session_ids: Sequence[UUID]
) -> dict[UUID, dict[str, Any]]:
    rows = await owner.fetch(
        "SELECT session_id, runner_state, sim_ms, speed, last_event_id, pause_reason, "
        "stop_reason, owner_epoch, started_at, finished_at FROM runner.runner_states "
        "WHERE session_id = ANY($1::uuid[])",
        list(session_ids),
    )
    return {row["session_id"]: dict(row) for row in rows}


async def _all_in_state(
    owner: asyncpg.Connection, session_ids: Sequence[UUID], state: str = "FINISHED"
) -> bool:
    rows = await _runner_rows(owner, session_ids)
    return len(rows) == len(session_ids) and all(
        row["runner_state"] == state for row in rows.values()
    )


async def _sim_at_least(owner: asyncpg.Connection, session_id: UUID, minimum_ms: int) -> bool:
    rows = await _runner_rows(owner, [session_id])
    return rows[session_id]["sim_ms"] >= minimum_ms


async def _all_at_least(
    owner: asyncpg.Connection, session_ids: Sequence[UUID], minimum_ms: int
) -> bool:
    rows = await _runner_rows(owner, session_ids)
    return all(row["sim_ms"] >= minimum_ms for row in rows.values())


async def _all_advanced(
    owner: asyncpg.Connection,
    session_ids: Sequence[UUID],
    before: dict[UUID, dict[str, Any]],
    by_ms: int = 5 * TICK_MS,
) -> bool:
    rows = await _runner_rows(owner, session_ids)
    return all(rows[sid]["sim_ms"] >= before[sid]["sim_ms"] + by_ms for sid in session_ids)


def _task_alive(supervisor: RunnerSupervisor, session_id: UUID) -> bool:
    task = supervisor._tasks.get(session_id)
    return task is not None and not task.done()


def _next_deadline(clock: ManualClock) -> float:
    """The earliest due time the runner has registered on the manual clock."""

    deadlines = [deadline for deadline, _ in clock._waiters]
    assert deadlines, "no runner task is waiting on the manual clock"
    return min(deadlines)


async def _wait_for_parked(
    clock: ManualClock,
    supervisor: RunnerSupervisor,
    session_ids: Sequence[UUID],
    *,
    timeout: float = 60.0,
    what: str = "runner tasks to park on the manual clock",
    all_running: bool = False,
) -> None:
    """Wait until every live task in ``session_ids`` sleeps on the clock again.

    A session without a task (finished, paused or cancelled) is not counted.  Until a
    woken task has either slept again or ended, the number of sleepers stays below the
    number of live tasks, so the predicate cannot pass during a tick.

    With ``all_running`` every session is known to be RUNNING, so one without a task is
    waiting for its new one.  After a speed change that takes a moment when the old task
    needs longer to end than the command waits for it.
    """

    def parked() -> bool:
        alive = [sid for sid in session_ids if _task_alive(supervisor, sid)]
        if all_running and len(alive) < len(session_ids):
            return False
        return clock.pending_sleeps >= len(alive)

    await _wait_until(parked, timeout=timeout, what=what)


# --------------------------------------------------------------------------------------
# Normalisation for the comparisons
# --------------------------------------------------------------------------------------


def _normalise_state(
    state: dict[str, Any],
    *,
    drop_events: Sequence[str] = (),
    drop_speed_setting: bool = False,
    drop_owner_epoch: bool = False,
) -> dict[str, Any]:
    """Drop administrative differences and renumber events so two runs compare.

    ``drop_events`` removes control events (SESSION_PAUSED / SESSION_RESUMED /
    SPEED_CHANGED) and renumbers the remaining event ids 1..n, following the event_id
    references of state transitions.  The last_event_id cursors are set to the
    renumbered last event.  ``drop_speed_setting`` removes the requested speed from the
    runner row and from SESSION_STARTED / SESSION_RESUMED payloads; it changes no
    observed or simulated data.  ``drop_owner_epoch`` removes only the runner-owner
    bookkeeping of a reference run made by the previous owner.
    """

    copied: dict[str, Any] = json.loads(json.dumps(state, default=str))
    dropped = set(drop_events)
    if dropped:
        kept: list[dict[str, Any]] = []
        mapping: dict[int, int] = {}
        public_next = 0
        for event in copied["events"]:
            if event["event_type"] in dropped:
                continue
            new_id = len(kept) + 1
            mapping[int(event["event_id"])] = new_id
            event["event_id"] = new_id
            # The dropped control events are public (ADMIN), so renumber public ids too.
            if event.get("public_id") is not None:
                public_next += 1
                event["public_id"] = public_next
            kept.append(event)
        copied["events"] = kept
        for transition in copied["transitions"]:
            transition["event_id"] = mapping[int(transition["event_id"])]
        for table in ("runner", "checkpoint"):
            copied[table][0]["last_event_id"] = len(kept)
        copied["runner"][0]["last_public_id"] = public_next
    if drop_speed_setting:
        copied["runner"][0].pop("speed", None)
        for event in copied["events"]:
            if event["event_type"] in {"SESSION_STARTED", "SESSION_RESUMED"}:
                event["payload"].pop("speed", None)
    if drop_owner_epoch:
        copied["runner"][0].pop("owner_epoch", None)
    return copied


def _assert_same_case_projection(
    state: dict[str, Any], reference: dict[str, Any], *, context: str
) -> None:
    """Reports, transitions, findings and outcome of a run equal the reference."""

    assert state["telemetry"] == reference["telemetry"], (
        f"{context}: delivered reports differ from the reference"
    )
    assert state["transitions"] == reference["transitions"], (
        f"{context}: state transitions differ from the reference"
    )
    assert state["findings"] == reference["findings"], (
        f"{context}: findings differ from the reference"
    )
    assert state["summary"] == reference["summary"], (
        f"{context}: observed outcome/summary differs from the reference"
    )
    assert state["truth"] == reference["truth"], f"{context}: truth row differs from the reference"


def _pause_targets(case: str) -> list[int]:
    rng = random.Random(PAUSE_SEEDS[case])
    return sorted(rng.sample(range(20, PAUSE_BOUNDS[case]), PAUSES_PER_CASE))


# --------------------------------------------------------------------------------------
# 1. Four core cases at all seven speeds with a controlled clock
# --------------------------------------------------------------------------------------


def test_all_seven_speeds_on_a_controlled_clock_match_the_1x_reference(
    speed_urls: DatabaseUrls,
) -> None:
    """Four core cases at 1, 5, 10, 30, 60, 120 and instant equal the 1x reference.

    All 28 sessions share one in-process supervisor and one :class:`ManualClock`.  The
    clock advances ten seconds at a time: every tick that is then overdue runs once and
    the schedule restarts from now, which is the documented no-catch-up rule.  Each
    session still executes exactly its 740 or 1095 simulated seconds, and its reports,
    transitions, findings, outcome and complete normalised rows must equal speed 1.
    """

    async def scenario() -> None:
        app_pool, tech_pool = _pools(speed_urls)
        clock = ManualClock()
        supervisor = RunnerSupervisor(app_pool, tech_pool, limits=SWEEP_LIMITS, clock=clock)
        try:
            await supervisor.start()
            await _ready(supervisor)
            async with connected(speed_urls.owner_dsn) as owner:
                ids = {
                    (case, speed): await _create_session(app_pool, owner, case, speed=speed)
                    for speed in SPEEDS
                    for case in CASES
                }
                for session_id in ids.values():
                    await supervisor.start_session(session_id)

                timed = [sid for (_, speed), sid in ids.items() if speed != "instant"]
                deadline = time.monotonic() + 600.0
                while any(_task_alive(supervisor, sid) for sid in timed):
                    await _wait_for_parked(clock, supervisor, timed, timeout=60.0)
                    assert time.monotonic() < deadline, "the seven-speed sweep did not finish"
                    clock.advance(10.0)
                await _wait_until(
                    lambda: _all_in_state(owner, list(ids.values())),
                    timeout=120.0,
                    what="the instant sessions of the seven-speed sweep to finish",
                )

                states = {key: await semantic_state(owner, sid) for key, sid in ids.items()}
                for case in CASES:
                    expected_sim, expected_outcome = CASE_FINALS[case]
                    reference = states[(case, 1)]
                    assert reference["runner"][0]["runner_state"] == "FINISHED", case
                    assert reference["runner"][0]["sim_ms"] == expected_sim, case
                    assert reference["summary"][0]["observed_outcome"] == expected_outcome, case
                    assert len(reference["findings"]) == CASE_FINDINGS[case], case
                    assert reference["transitions"], f"{case}: no state transition in the reference"
                    _assert_contiguous_ids(
                        [event["event_id"] for event in reference["events"]],
                        context=f"{case} 1x reference",
                    )
                    assert_checkpoint_tuple(await session_state(owner, ids[(case, 1)]))
                    for speed in SPEEDS:
                        state = states[(case, speed)]
                        context = f"{case}@{speed}x"
                        assert state["runner"][0]["runner_state"] == "FINISHED", context
                        assert state["runner"][0]["sim_ms"] == expected_sim, context
                        expected_speed = "instant" if speed == "instant" else str(speed)
                        assert state["runner"][0]["speed"] == expected_speed, context
                        _assert_same_case_projection(state, reference, context=context)
                        assert _normalise_state(state, drop_speed_setting=True) == _normalise_state(
                            reference, drop_speed_setting=True
                        ), f"{context}: the complete normalised rows differ from the 1x reference"
        finally:
            await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())


# --------------------------------------------------------------------------------------
# 2. The requested speed sets the waiting interval between ticks
# --------------------------------------------------------------------------------------


@pytest.mark.parametrize("speed", SPEEDS)
def test_requested_speed_sets_the_wait_between_ticks(
    speed: int | str, speed_urls: DatabaseUrls
) -> None:
    """Each requested speed sleeps exactly its interval; instant never waits on the clock.

    The 16-tick healthy scenario is driven for three exact ticks with a manual clock.
    After every tick the runner asks the clock for one more interval, and the simulated
    clock moves only when the test advances it.  Instant executes ticks back to back
    without a single positive sleep and without moving the injected clock.
    """

    async def scenario() -> None:
        app_pool, tech_pool = _pools(speed_urls)
        clock = ManualClock()
        supervisor = RunnerSupervisor(app_pool, tech_pool, clock=clock)
        try:
            await supervisor.start()
            await _ready(supervisor)
            async with connected(speed_urls.owner_dsn) as owner:
                session_id = await _create_session(app_pool, owner, "healthy", speed=speed)
                await _shorten_healthy(owner, session_id)
                await supervisor.start_session(session_id)
                if speed == "instant":
                    await _wait_until(
                        lambda: _sim_at_least(owner, session_id, 5 * TICK_MS),
                        timeout=20.0,
                        what="instant ticks to advance without the clock",
                    )
                    assert clock.monotonic() == 0.0
                    assert clock.sleeps == []
                    assert clock.pending_sleeps == 0
                    await _wait_until(
                        lambda: _all_in_state(owner, [session_id]),
                        timeout=20.0,
                        what="the instant run to finish",
                    )
                    state = await session_state(owner, session_id)
                    assert state["runner"]["sim_ms"] == SHORT_TICKS * TICK_MS
                    assert state["runner"]["speed"] == "instant"
                    assert state["summary"]["observed_outcome"] == "COMPLETED"
                    return

                interval = 1.0 / int(speed)
                await _wait_for_parked(clock, supervisor, [session_id], timeout=20.0)
                assert clock.monotonic() == 0.0
                assert clock.sleeps == [pytest.approx(interval, abs=1e-9)]
                for expected_sim in (TICK_MS, 2 * TICK_MS, 3 * TICK_MS):
                    clock.advance(_next_deadline(clock) - clock.monotonic())
                    await _wait_for_parked(clock, supervisor, [session_id], timeout=20.0)
                    row = (await _runner_rows(owner, [session_id]))[session_id]
                    assert row["sim_ms"] == expected_sim, (speed, row)
                    assert row["runner_state"] == "RUNNING", (speed, row)
                assert clock.monotonic() == pytest.approx(3 * interval)
                assert clock.sleeps == pytest.approx([interval] * 4)
                assert _next_deadline(clock) == pytest.approx(4 * interval)
                assert _task_alive(supervisor, session_id)
                cancelled = await supervisor.cancel_session(session_id)
                assert cancelled.state is RunnerStatus.CANCELLED
        finally:
            await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())


# --------------------------------------------------------------------------------------
# 3. Four core cases in real time at 30x, 120x and instant
# --------------------------------------------------------------------------------------


def test_four_core_cases_in_real_time_at_30x_120x_and_instant_match_the_reference(
    speed_urls: DatabaseUrls,
) -> None:
    """Real SystemClock and real DB: 30x, 120x and instant produce the same four cases.

    The instant run is the uninterrupted reference.  The test measures each session
    with ``time.monotonic()`` from its start command until it is first seen as FINISHED;
    that monotonic duration must cover at least its scheduled real time (1095 or 740
    intervals), so a speed cannot silently run faster than requested and a calendar
    clock correction cannot change the result; the 30x run of the longest cases
    therefore takes about 36.5 s.
    """

    async def scenario() -> None:
        app_pool, tech_pool = _pools(speed_urls)
        supervisor = RunnerSupervisor(app_pool, tech_pool, limits=SWEEP_LIMITS, clock=SystemClock())
        try:
            await supervisor.start()
            await _ready(supervisor)
            async with connected(speed_urls.owner_dsn) as owner:
                ids: dict[tuple[str, int | str], UUID] = {}
                for case in CASES:
                    for speed in (30, 120, "instant"):
                        ids[(case, speed)] = await _create_session(
                            app_pool, owner, case, speed=speed
                        )
                started_monotonic: dict[UUID, float] = {}
                finished_monotonic: dict[UUID, float] = {}
                for session_id in ids.values():
                    started_monotonic[session_id] = time.monotonic()
                    await supervisor.start_session(session_id)
                deadline = time.monotonic() + 600.0
                while len(finished_monotonic) < len(ids):
                    rows = await _runner_rows(owner, list(ids.values()))
                    for session_id, row in rows.items():
                        if (
                            session_id not in finished_monotonic
                            and row["runner_state"] == "FINISHED"
                        ):
                            finished_monotonic[session_id] = time.monotonic()
                    if len(finished_monotonic) == len(ids):
                        break
                    if time.monotonic() >= deadline:
                        raise AssertionError(
                            "timed out after 600s waiting for the real-time 30x, 120x "
                            "and instant runs to finish"
                        )
                    await asyncio.sleep(0.002)
                states = {key: await semantic_state(owner, sid) for key, sid in ids.items()}

            for case in CASES:
                tick_count = CASE_FINALS[case][0] // TICK_MS
                reference = states[(case, "instant")]
                assert reference["summary"][0]["observed_outcome"] == CASE_FINALS[case][1], case
                for speed in (120, 30):
                    state = states[(case, speed)]
                    context = f"{case}@{speed}x real time"
                    assert state["runner"][0]["runner_state"] == "FINISHED", context
                    assert state["runner"][0]["speed"] == str(speed), context
                    _assert_same_case_projection(state, reference, context=context)
                    assert _normalise_state(state, drop_speed_setting=True) == _normalise_state(
                        reference, drop_speed_setting=True
                    ), f"{context}: normalised rows differ from the instant reference"
                    session_id = ids[(case, speed)]
                    duration = finished_monotonic[session_id] - started_monotonic[session_id]
                    scheduled = tick_count / speed
                    assert duration >= scheduled - 0.5, (
                        f"{context}: {duration:.2f}s for {tick_count} ticks is faster than "
                        f"the requested cadence ({scheduled:.2f}s)"
                    )
                    assert duration < 300.0, f"{context}: took {duration:.2f}s"
                instant_id = ids[(case, "instant")]
                instant_duration = finished_monotonic[instant_id] - started_monotonic[instant_id]
                assert instant_duration > 0.0, case
        finally:
            await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())


# --------------------------------------------------------------------------------------
# 4. Pause at twenty random simulated seconds, one day each
# --------------------------------------------------------------------------------------


def test_pausing_twenty_random_simulated_seconds_and_jumping_a_day_changes_no_result(
    speed_urls: DatabaseUrls,
) -> None:
    """Four core cases, five seeded random seconds each: twenty pauses, a day each.

    Each pause is taken at the first tick boundary at or after the chosen simulated
    second (the one-day jump lets the other sessions run two overdue ticks before the
    pause ends).  While a session is paused, all of its rows are equal before and after
    the clock moves a full day, and its simulated clock, reports and events do not
    change.  After resume the final rows, with the twenty pause/resume pairs removed,
    equal an uninterrupted 30x reference of the same case: reports, transitions,
    findings, outcome and checkpoint.
    """

    speed = 30
    targets = {case: _pause_targets(case) for case in CASES}

    async def scenario() -> None:
        app_pool, tech_pool = _pools(speed_urls)
        clock = ManualClock()
        supervisor = RunnerSupervisor(app_pool, tech_pool, limits=SWEEP_LIMITS, clock=clock)
        try:
            await supervisor.start()
            await _ready(supervisor)
            async with connected(speed_urls.owner_dsn) as owner:
                references: dict[str, UUID] = {}
                paused: dict[str, UUID] = {}
                for case in CASES:
                    references[case] = await _create_session(app_pool, owner, case, speed=speed)
                    paused[case] = await _create_session(app_pool, owner, case, speed=speed)
                all_ids = [*references.values(), *paused.values()]
                for session_id in all_ids:
                    await supervisor.start_session(session_id)

                pending = {case: list(targets[case]) for case in CASES}
                paused_sims: dict[str, list[int]] = {case: [] for case in CASES}
                one_day_pauses = 0
                deadline = time.monotonic() + 240.0
                while any(_task_alive(supervisor, sid) for sid in all_ids):
                    await _wait_for_parked(clock, supervisor, all_ids, timeout=60.0)
                    if not any(_task_alive(supervisor, sid) for sid in all_ids):
                        break
                    rows = await _runner_rows(owner, [paused[case] for case in CASES])
                    acted = False
                    for case in CASES:
                        session_id = paused[case]
                        if not pending[case] or not _task_alive(supervisor, session_id):
                            continue
                        target_ms = pending[case][0] * TICK_MS
                        if rows[session_id]["sim_ms"] < target_ms:
                            continue
                        paused_state = await supervisor.pause_session(session_id)
                        assert paused_state.state is RunnerStatus.OPERATOR_PAUSED, case
                        assert target_ms <= paused_state.sim_ms < target_ms + 3 * TICK_MS, (
                            case,
                            paused_state.sim_ms,
                            target_ms,
                        )
                        pending[case].pop(0)
                        paused_sims[case].append(paused_state.sim_ms)

                        before = await all_session_rows(owner, session_id)
                        assert before["runner"][0]["runner_state"] == "OPERATOR_PAUSED", case
                        assert before["runner"][0]["sim_ms"] == paused_state.sim_ms, case
                        pause_event = before["events"][-1]
                        assert pause_event["event_type"] == "SESSION_PAUSED", case
                        assert pause_event["sim_ms"] == paused_state.sim_ms, case
                        event_count = len(before["events"])
                        telemetry_count = len(before["telemetry"])

                        # A full day passes while this session is paused.
                        clock.advance(ONE_DAY_SECONDS)
                        await _wait_for_parked(clock, supervisor, all_ids, timeout=60.0)
                        after = await all_session_rows(owner, session_id)
                        assert after == before, (
                            f"{case}: rows, events or telemetry changed while paused for a day"
                        )
                        assert len(after["events"]) == event_count, case
                        assert len(after["telemetry"]) == telemetry_count, case
                        one_day_pauses += 1

                        resumed = await supervisor.resume_session(session_id)
                        assert resumed.state is RunnerStatus.RUNNING, case
                        assert resumed.sim_ms == paused_state.sim_ms, case
                        acted = True

                    assert time.monotonic() < deadline, "the pause scenario did not finish"
                    if acted:
                        continue
                    clock.advance(_next_deadline(clock) - clock.monotonic())

                assert one_day_pauses == 20, one_day_pauses
                assert all(len(values) == PAUSES_PER_CASE for values in paused_sims.values())
                assert sum(len(values) for values in paused_sims.values()) == 20

                reference_states = {
                    case: await semantic_state(owner, references[case]) for case in CASES
                }
                paused_states = {case: await semantic_state(owner, paused[case]) for case in CASES}
                for case in CASES:
                    reference = reference_states[case]
                    state = paused_states[case]
                    normalised = _normalise_state(
                        state, drop_events=("SESSION_PAUSED", "SESSION_RESUMED")
                    )
                    assert normalised == reference, (
                        f"{case}: pause/resume changed the final state or checkpoint"
                    )
                    _assert_same_case_projection(normalised, reference, context=f"{case} paused")
                    assert normalised["checkpoint"] == reference["checkpoint"], case
                    assert state["summary"] == reference["summary"], case
                    assert state["runner"][0]["sim_ms"] == CASE_FINALS[case][0], case
                    _assert_contiguous_ids(
                        [event["event_id"] for event in state["events"]],
                        context=f"{case} paused final",
                    )
                    assert_checkpoint_tuple(await session_state(owner, paused[case]))
                    kinds = [event["event_type"] for event in state["events"]]
                    assert kinds.count("SESSION_PAUSED") == PAUSES_PER_CASE, case
                    assert kinds.count("SESSION_RESUMED") == PAUSES_PER_CASE, case
        finally:
            await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())


# --------------------------------------------------------------------------------------
# 5. Slow ticks: achieved speed falls, the result does not
# --------------------------------------------------------------------------------------


def test_slow_ticks_lower_achieved_speed_without_changing_the_result(
    speed_urls: DatabaseUrls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Work of one simulated second per tick makes a 60x session achieve about 1x.

    The 16-tick healthy scenario keeps this fast: a slow tick advances the injected
    clock by 1.0 s inside the tick (more than the 1/60 s interval), so the 10 s window
    fills and achieved speed must fall below the requested 60.  Every tick still commits
    exactly once: the commit times are one second apart (no catch-up), the tick count is
    the reference's, and all normalised rows equal an uninterrupted instant reference.
    """

    speed = 60
    work_seconds = 1.0

    async def scenario() -> None:
        app_pool, tech_pool = _pools(speed_urls)
        clock = ManualClock()
        supervisor = RunnerSupervisor(app_pool, tech_pool, limits=SWEEP_LIMITS, clock=clock)
        real_commit = runner_service.commit_next_tick
        slow_ids: list[UUID] = []
        achieved_mid_run: list[float | None] = []
        commit_clock_times: list[float] = []

        async def slow_commit(
            pool: ApplicationPool, runtime: Any, *, limits: Limits | None = None
        ) -> Any:
            slow = bool(slow_ids) and runtime.session_id == slow_ids[0]
            if slow:
                # The machine is busy: this much clock time passes inside the tick.
                clock.advance(work_seconds)
            written = await real_commit(pool, runtime, limits=limits)
            if slow:
                commit_clock_times.append(clock.monotonic())
                if runtime.runner.sim_ms >= 10 * TICK_MS and not achieved_mid_run:
                    achieved_mid_run.append(supervisor.achieved_speed(runtime.session_id))
            return written

        try:
            await supervisor.start()
            await _ready(supervisor)
            async with connected(speed_urls.owner_dsn) as owner:
                reference_id = await _create_session(app_pool, owner, "healthy", speed="instant")
                slow_id = await _create_session(app_pool, owner, "healthy", speed=speed)
                slow_ids.append(slow_id)
                await _shorten_healthy(owner, reference_id)
                await _shorten_healthy(owner, slow_id)
                monkeypatch.setattr(runner_service, "commit_next_tick", slow_commit)

                await supervisor.start_session(reference_id)
                await supervisor.start_session(slow_id)
                await _wait_for_parked(clock, supervisor, [slow_id], timeout=20.0)
                assert clock.sleeps == [pytest.approx(1.0 / speed)]
                clock.advance(_next_deadline(clock) - clock.monotonic())
                # The commit that makes the row FINISHED is visible before the wrapper
                # around commit_next_tick has resumed to append its clock time, so the
                # wait requires both the FINISHED rows and the last recorded callback.
                await _wait_until(
                    lambda: (
                        len(commit_clock_times) >= SHORT_TICKS
                        and _all_in_state(owner, [reference_id, slow_id])
                    ),
                    timeout=60.0,
                    what="the slow and the reference run to finish",
                )
                assert len(commit_clock_times) == SHORT_TICKS, commit_clock_times
                gaps = [
                    later - earlier for earlier, later in itertools.pairwise(commit_clock_times)
                ]
                assert gaps == pytest.approx([work_seconds] * (SHORT_TICKS - 1), abs=1e-9), gaps
                assert commit_clock_times[0] == pytest.approx(1.0 / speed + work_seconds)

                assert achieved_mid_run, "no achieved speed was sampled after the window filled"
                achieved = achieved_mid_run[0]
                assert achieved is not None
                assert 0.0 < achieved < speed, (achieved, speed)
                assert achieved == pytest.approx(1.0, abs=0.2), achieved
                assert supervisor.achieved_speed(slow_id) is None, "finished achieved is None"

                slow_state = await semantic_state(owner, slow_id)
                reference_state = await semantic_state(owner, reference_id)
                assert slow_state["runner"][0]["speed"] == str(speed)
                assert slow_state["runner"][0]["sim_ms"] == SHORT_TICKS * TICK_MS
                assert slow_state["runner"][0]["sim_ms"] == reference_state["runner"][0]["sim_ms"]
                _assert_same_case_projection(slow_state, reference_state, context="slow 60x")
                assert _normalise_state(slow_state, drop_speed_setting=True) == _normalise_state(
                    reference_state, drop_speed_setting=True
                ), "the slow run's normalised rows differ from the uninterrupted reference"
        finally:
            await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())


# --------------------------------------------------------------------------------------
# 5b. A stalled tick: achieved speed falls while the runner row is locked
# --------------------------------------------------------------------------------------


async def _wait_for_a_blocked_tick(urls: DatabaseUrls, *, timeout: float = 30.0) -> None:
    """Wait until an application tick waits for the runner row another session holds."""

    deadline = time.monotonic() + timeout
    async with connected(urls.maintenance_dsn) as observer:
        while True:
            waiting = await observer.fetchval(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = $1 "
                "AND usename = 'ota_app' AND state = 'active' "
                "AND wait_event_type = 'Lock' AND query LIKE '%runner_states%'",
                urls.database,
            )
            if waiting:
                return
            assert time.monotonic() < deadline, "no tick waited on the locked runner row"
            await asyncio.sleep(0.01)


def test_a_stalled_tick_lowers_achieved_speed_while_the_runner_row_is_locked(
    speed_urls: DatabaseUrls,
) -> None:
    """Five seconds without a committed tick at 60x show about half the rate.

    The full healthy scenario runs on the manual clock until the window has ten
    seconds of data, so the 600 committed ticks report 60.  An owner transaction then
    holds the runner row FOR UPDATE and the clock moves 5 s: the next tick wakes and
    waits for that row, commits nothing, and the achieved speed falls to about 30
    instead of staying at its last value.  By 10 s without a tick the answer is 0.0
    (not null); after the lock is released the blocked tick commits and the session
    is cancelled cleanly, where the answer is null again.
    """

    speed = 60
    warm_seconds = 10.0
    stall_seconds = 5.0

    async def scenario() -> None:
        app_pool, tech_pool = _pools(speed_urls)
        clock = ManualClock()
        supervisor = RunnerSupervisor(app_pool, tech_pool, clock=clock)
        try:
            await supervisor.start()
            await _ready(supervisor)
            async with connected(speed_urls.owner_dsn) as owner:
                session_id = await _create_session(app_pool, owner, "healthy", speed=speed)
                await supervisor.start_session(session_id)

                # Ten controlled real seconds at 60x: one tick per 1/60 s.
                while clock.monotonic() < warm_seconds:
                    await _wait_for_parked(clock, supervisor, [session_id], timeout=30.0)
                    clock.advance(_next_deadline(clock) - clock.monotonic())
                await _wait_for_parked(clock, supervisor, [session_id], timeout=30.0)

                row = (await _runner_rows(owner, [session_id]))[session_id]
                assert row["runner_state"] == "RUNNING", row
                assert row["sim_ms"] == 600 * TICK_MS, row
                at_ten = supervisor.achieved_speed(session_id)
                assert at_ten is not None
                assert at_ten == pytest.approx(float(speed), abs=0.2), at_ten

                # Another transaction holds the runner row: the next tick cannot commit.
                transaction = owner.transaction()
                await transaction.start()
                try:
                    await owner.fetchval(
                        "SELECT 1 FROM runner.runner_states WHERE session_id = $1 FOR UPDATE",
                        session_id,
                    )
                    clock.advance(stall_seconds)
                    await _wait_for_a_blocked_tick(speed_urls)

                    stalled = supervisor.achieved_speed(session_id)
                    assert stalled is not None
                    assert 25.0 < stalled < 35.0, stalled
                    assert stalled == pytest.approx(30.0, abs=0.5), stalled
                    assert stalled < at_ten
                    still = (await _runner_rows(owner, [session_id]))[session_id]
                    assert still["sim_ms"] == 600 * TICK_MS, (
                        "a tick committed while the runner row was locked"
                    )

                    # Another 4.9 s: still running and still no tick, the rate has
                    # fallen below one.
                    clock.advance(4.9)
                    nearly_a_window = supervisor.achieved_speed(session_id)
                    assert nearly_a_window is not None
                    assert nearly_a_window == pytest.approx(0.7, abs=0.15), nearly_a_window
                    assert 0.0 < nearly_a_window < stalled

                    # A full 10 s since the last committed tick: we looked and
                    # nothing moved, so the answer is 0.0, not null.
                    clock.advance(0.1)
                    no_ticks_for_a_window = supervisor.achieved_speed(session_id)
                    assert no_ticks_for_a_window == 0.0, no_ticks_for_a_window
                    still = (await _runner_rows(owner, [session_id]))[session_id]
                    assert still["runner_state"] == "RUNNING", still
                    assert still["sim_ms"] == 600 * TICK_MS, still
                finally:
                    await transaction.rollback()

                # Release: the overdue tick runs at once and the schedule restarts
                # from now, so the stored simulated time is 602 s again; then the
                # session stops cleanly.
                await _wait_until(
                    lambda: _sim_at_least(owner, session_id, 602 * TICK_MS),
                    timeout=30.0,
                    what="the blocked tick to commit after the row lock was released",
                )
                cancelled = await supervisor.cancel_session(session_id)
                assert cancelled.state is RunnerStatus.CANCELLED
                assert supervisor.achieved_speed(session_id) is None
        finally:
            await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())


def test_a_one_x_tick_wait_keeps_one_x_and_an_over_interval_stall_lowers_it(
    speed_urls: DatabaseUrls,
) -> None:
    """At 1x, waiting for the next tick keeps the reported rate at 1.0; a longer stall falls.

    The healthy 16-tick scenario runs on the manual clock for ten ticks at 1x.  Half,
    0.9 and 0.999 s after the last tick the reported rate is still 1.0: the next tick
    is expected and one tick of progress is credited.  The runner row is then held,
    so the tick due at 11 s wakes at 11.5 s and cannot commit; the credit is used up
    and the achieved speed has fallen below 1.0 while the row stands still.
    """

    async def scenario() -> None:
        app_pool, tech_pool = _pools(speed_urls)
        clock = ManualClock()
        supervisor = RunnerSupervisor(app_pool, tech_pool, clock=clock)
        try:
            await supervisor.start()
            await _ready(supervisor)
            async with connected(speed_urls.owner_dsn) as owner:
                session_id = await _create_session(app_pool, owner, "healthy", speed=1)
                await _shorten_healthy(owner, session_id)
                await supervisor.start_session(session_id)

                while clock.monotonic() < 10.0:
                    await _wait_for_parked(clock, supervisor, [session_id], timeout=30.0)
                    clock.advance(_next_deadline(clock) - clock.monotonic())
                await _wait_for_parked(clock, supervisor, [session_id], timeout=30.0)
                row = (await _runner_rows(owner, [session_id]))[session_id]
                assert row["sim_ms"] == 10 * TICK_MS, row
                assert supervisor.achieved_speed(session_id) == pytest.approx(1.0, abs=0.01)

                last_tick = clock.monotonic()
                for offset in (0.5, 0.9, 0.999):
                    clock.advance(last_tick + offset - clock.monotonic())
                    waiting = supervisor.achieved_speed(session_id)
                    assert waiting is not None
                    assert waiting == pytest.approx(1.0, abs=0.01), (offset, waiting)
                    assert clock.pending_sleeps == 1, "the next tick must still be waiting"

                transaction = owner.transaction()
                await transaction.start()
                try:
                    await owner.fetchval(
                        "SELECT 1 FROM runner.runner_states WHERE session_id = $1 FOR UPDATE",
                        session_id,
                    )
                    clock.advance(last_tick + 1.5 - clock.monotonic())
                    await _wait_for_a_blocked_tick(speed_urls)

                    stalled = supervisor.achieved_speed(session_id)
                    assert stalled is not None
                    assert stalled < 1.0, stalled
                    assert stalled == pytest.approx(10.0 / 10.5, abs=0.001), stalled
                    still = (await _runner_rows(owner, [session_id]))[session_id]
                    assert still["sim_ms"] == 10 * TICK_MS, (
                        "a tick committed while the runner row was locked"
                    )
                finally:
                    await transaction.rollback()

                await _wait_until(
                    lambda: _sim_at_least(owner, session_id, 11 * TICK_MS),
                    timeout=30.0,
                    what="the blocked tick to commit after the row lock was released",
                )
                cancelled = await supervisor.cancel_session(session_id)
                assert cancelled.state is RunnerStatus.CANCELLED
        finally:
            await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())


# --------------------------------------------------------------------------------------
# 6. Due times: work time is absorbed, a past-due tick runs once from now
# --------------------------------------------------------------------------------------


def test_due_time_absorbs_work_and_a_past_due_tick_restarts_the_schedule_from_now(
    speed_urls: DatabaseUrls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exact commit times for a 10x session whose ticks take 0, .04, 0 and .25 s of work.

    With interval 0.1 s, the 0.04 s tick is absorbed: the next tick is still due at 0.3
    (the runner sleeps 0.06, not 0.1).  The 0.25 s tick passes the next due time: the
    following tick runs at once at 0.65, and the one after that is due one interval
    after 0.65 - at 0.75, not at 0.7 or 0.6.  Nothing is caught up.
    """

    async def scenario() -> None:
        app_pool, tech_pool = _pools(speed_urls)
        clock = ManualClock(start=1000.0)
        supervisor = RunnerSupervisor(app_pool, tech_pool, clock=clock)
        real_commit = runner_service.commit_next_tick
        work = {1: 0.04, 3: 0.25}
        calls = 0
        commits: list[tuple[int, float]] = []

        async def measured_commit(
            pool: ApplicationPool, runtime: Any, *, limits: Limits | None = None
        ) -> Any:
            nonlocal calls
            index = calls
            calls += 1
            clock.advance(work.get(index, 0.0))
            written = await real_commit(pool, runtime, limits=limits)
            commits.append((runtime.runner.sim_ms, clock.monotonic()))
            return written

        try:
            await supervisor.start()
            await _ready(supervisor)
            async with connected(speed_urls.owner_dsn) as owner:
                session_id = await _create_session(app_pool, owner, "healthy", speed=10)
                await _shorten_healthy(owner, session_id)
                monkeypatch.setattr(runner_service, "commit_next_tick", measured_commit)
                await supervisor.start_session(session_id)
                while len(commits) < 12:
                    await _wait_for_parked(clock, supervisor, [session_id], timeout=20.0)
                    if len(commits) >= 12:
                        break
                    clock.advance(_next_deadline(clock) - clock.monotonic())

                expected_times = [
                    1000.1,
                    1000.24,
                    1000.3,
                    1000.65,
                    1000.65,
                    1000.75,
                    1000.85,
                    1000.95,
                    1001.05,
                    1001.15,
                    1001.25,
                    1001.35,
                ]
                assert [sim for sim, _ in commits] == [TICK_MS * k for k in range(1, 13)]
                assert [at for _, at in commits] == pytest.approx(expected_times, abs=1e-9)
                # The 0.04 s work at tick 2 is absorbed: the runner sleeps 0.06 s.
                # The 0.25 s tick 4 has no following sleep: tick 5 runs at once.
                assert clock.sleeps[:6] == pytest.approx([0.1, 0.1, 0.06, 0.1, 0.1, 0.1], abs=1e-9)
                assert clock.monotonic() == pytest.approx(1001.35)
                row = (await _runner_rows(owner, [session_id]))[session_id]
                assert row["runner_state"] == "RUNNING", row
                assert row["sim_ms"] == 12 * TICK_MS, row
                cancelled = await supervisor.cancel_session(session_id)
                assert cancelled.state is RunnerStatus.CANCELLED
        finally:
            await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())


# --------------------------------------------------------------------------------------
# 7. Instant controls with ten running sessions
# --------------------------------------------------------------------------------------


def test_instant_controls_work_between_ticks_with_ten_running_sessions(
    speed_urls: DatabaseUrls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ten instant sessions: pause, cancel and speed change land between two ticks.

    Five healthy and five actual_stall sessions run at instant with a frozen manual
    clock.  Every other session advances while one session is paused, cancelled or
    slowed to 120x; the paused and cancelled rows are frozen, the changed session waits
    exactly 1/120 s for its next tick, and after resume or a change back to instant the
    normalised final rows equal an untouched instant reference of the same case.
    """

    speed = "instant"

    async def scenario() -> None:
        app_pool, tech_pool = _pools(speed_urls)
        clock = ManualClock()
        supervisor = RunnerSupervisor(app_pool, tech_pool, limits=INSTANT_LIMITS, clock=clock)
        try:
            await supervisor.start()
            await _ready(supervisor)
            async with connected(speed_urls.owner_dsn) as owner:
                healthy = {
                    name: await _create_session(app_pool, owner, "healthy", speed=speed)
                    for name in ("reference", "paused", "changed", "spare_1", "spare_2")
                }
                stall = {
                    name: await _create_session(app_pool, owner, "actual_stall", speed=speed)
                    for name in ("reference", "cancelled", "spare_1", "spare_2", "spare_3")
                }
                all_ids = [*healthy.values(), *stall.values()]
                assert len(all_ids) == 10
                for session_id in all_ids:
                    await supervisor.start_session(session_id)
                reference_h = healthy["reference"]
                reference_s = stall["reference"]
                paused_id = healthy["paused"]
                changed_id = healthy["changed"]
                cancelled_id = stall["cancelled"]

                await _wait_until(
                    lambda: _all_at_least(owner, all_ids, 20 * TICK_MS),
                    timeout=30.0,
                    what="all ten instant sessions to advance",
                )
                initial = await _runner_rows(owner, all_ids)
                assert all(row["runner_state"] == "RUNNING" for row in initial.values())
                assert clock.monotonic() == 0.0
                assert clock.sleeps == []
                assert clock.pending_sleeps == 0

                # ---- pause one healthy session --------------------------------
                assert initial[paused_id]["sim_ms"] < CASE_FINALS["healthy"][0] - 100 * TICK_MS
                paused_state = await supervisor.pause_session(paused_id)
                assert paused_state.state is RunnerStatus.OPERATOR_PAUSED
                paused_at = paused_state.sim_ms
                assert paused_at >= 20 * TICK_MS
                assert paused_at < CASE_FINALS["healthy"][0] - 100 * TICK_MS
                frozen = await all_session_rows(owner, paused_id)
                assert frozen["runner"][0]["runner_state"] == "OPERATOR_PAUSED"
                assert frozen["events"][-1]["event_type"] == "SESSION_PAUSED"
                assert frozen["events"][-1]["sim_ms"] == paused_at

                others = [sid for sid in all_ids if sid != paused_id]
                before = await _runner_rows(owner, others)
                await _wait_until(
                    lambda: _all_advanced(owner, others, before),
                    timeout=30.0,
                    what="the other nine sessions to advance while one is paused",
                )
                assert (await _runner_rows(owner, [paused_id]))[paused_id]["sim_ms"] == paused_at
                assert await all_session_rows(owner, paused_id) == frozen

                # ---- cancel one actual_stall session --------------------------
                before_cancel = (await _runner_rows(owner, [cancelled_id]))[cancelled_id]
                assert before_cancel["runner_state"] == "RUNNING"
                assert before_cancel["sim_ms"] < CASE_FINALS["actual_stall"][0] - 100 * TICK_MS
                cancelled_state = await supervisor.cancel_session(cancelled_id)
                assert cancelled_state.state is RunnerStatus.CANCELLED
                assert cancelled_state.stop_reason == "CANCELLED"
                cancelled_at = cancelled_state.sim_ms
                cancelled_rows = await all_session_rows(owner, cancelled_id)
                assert cancelled_rows["runner"][0]["runner_state"] == "CANCELLED"
                assert cancelled_rows["runner"][0]["stop_reason"] == "CANCELLED"
                assert cancelled_rows["events"][-1]["event_type"] == "SESSION_CANCELLED"
                assert cancelled_rows["events"][-1]["sim_ms"] == cancelled_at

                still_running = [sid for sid in all_ids if sid not in {paused_id, cancelled_id}]
                before_cancel_others = await _runner_rows(owner, still_running)
                await _wait_until(
                    lambda: _all_advanced(owner, still_running, before_cancel_others),
                    timeout=30.0,
                    what="the other eight sessions to advance after a cancel",
                )
                assert (await _runner_rows(owner, [cancelled_id]))[cancelled_id][
                    "sim_ms"
                ] == cancelled_at
                assert await all_session_rows(owner, cancelled_id) == cancelled_rows

                # ---- speed change at instant: instant -> 120 -----------------
                before_change = (await _runner_rows(owner, [changed_id]))[changed_id]
                assert before_change["runner_state"] == "RUNNING"
                # The sweep gives every running session without a task a new one each second.
                # It has to wait here, or it would hide a speed change that starts none.
                monkeypatch.setattr(runner_service, "TASK_SWEEP_INTERVAL_SECONDS", float("inf"))
                changed_state = await supervisor.set_speed(changed_id, 120)
                assert changed_state.state is RunnerStatus.RUNNING
                assert changed_state.speed == 120
                changed_at = changed_state.sim_ms
                assert changed_at == before_change["sim_ms"] or changed_at > before_change["sim_ms"]
                changed_rows = await all_session_rows(owner, changed_id)
                speed_event = changed_rows["events"][-1]
                assert speed_event["event_type"] == "SPEED_CHANGED"
                assert speed_event["payload"] == {"old_speed": "instant", "new_speed": 120}
                assert speed_event["sim_ms"] == changed_at
                assert speed_event["recorded_at"]

                await _wait_for_parked(
                    clock, supervisor, [changed_id], timeout=20.0, all_running=True
                )
                monkeypatch.undo()
                assert clock.pending_sleeps == 1
                assert clock.sleeps == [pytest.approx(1.0 / 120)]
                waiting_for = [
                    sid for sid in all_ids if sid not in {paused_id, cancelled_id, changed_id}
                ]
                before_wait = await _runner_rows(owner, waiting_for)
                await _wait_until(
                    lambda: _all_advanced(owner, waiting_for, before_wait),
                    timeout=30.0,
                    what="instant sessions to advance while the changed session waits",
                )
                assert (await _runner_rows(owner, [changed_id]))[changed_id]["sim_ms"] == changed_at
                assert clock.pending_sleeps == 1

                clock.advance(_next_deadline(clock) - clock.monotonic())
                await _wait_for_parked(clock, supervisor, [changed_id], timeout=20.0)
                row = (await _runner_rows(owner, [changed_id]))[changed_id]
                assert row["sim_ms"] == changed_at + TICK_MS
                assert row["runner_state"] == "RUNNING"
                changed_events = (await all_session_rows(owner, changed_id))["events"]
                assert all(event["sim_ms"] <= changed_at + TICK_MS for event in changed_events), (
                    "an event was written past the one interval the next tick was allowed"
                )

                back = await supervisor.set_speed(changed_id, "instant")
                assert back.state is RunnerStatus.RUNNING
                assert back.speed == "instant"
                assert back.sim_ms == changed_at + TICK_MS

                # ---- resume the paused session --------------------------------
                resumed = await supervisor.resume_session(paused_id)
                assert resumed.state is RunnerStatus.RUNNING
                assert resumed.sim_ms == paused_at

                # ---- every non-cancelled session finishes ---------------------
                not_cancelled = [sid for sid in all_ids if sid != cancelled_id]
                await _wait_until(
                    lambda: _all_in_state(owner, not_cancelled),
                    timeout=90.0,
                    what="the nine non-cancelled instant sessions to finish",
                )
                assert (await _runner_rows(owner, [cancelled_id]))[cancelled_id][
                    "runner_state"
                ] == "CANCELLED"
                assert await all_session_rows(owner, cancelled_id) == cancelled_rows

                states = {sid: await semantic_state(owner, sid) for sid in all_ids}
                reference_h_state = states[reference_h]
                reference_s_state = states[reference_s]
                assert reference_h_state["summary"][0]["observed_outcome"] == "COMPLETED"
                assert reference_s_state["summary"][0]["observed_outcome"] == "FAILED"

                paused_normalised = _normalise_state(
                    states[paused_id], drop_events=("SESSION_PAUSED", "SESSION_RESUMED")
                )
                assert paused_normalised == reference_h_state, (
                    "the pause/resume at instant changed the final healthy state"
                )
                _assert_same_case_projection(
                    paused_normalised, reference_h_state, context="instant paused healthy"
                )

                changed_normalised = _normalise_state(
                    states[changed_id], drop_events=("SPEED_CHANGED",)
                )
                assert changed_normalised == reference_h_state, (
                    "the instant -> 120 -> instant change altered the final healthy state"
                )
                _assert_same_case_projection(
                    changed_normalised, reference_h_state, context="instant changed healthy"
                )

                # The cancelled run is the uninterrupted actual_stall prefix up to the
                # cancellation tick; the only extra event is SESSION_CANCELLED itself.
                cancelled_events = states[cancelled_id]["events"]
                assert cancelled_events[-1]["event_type"] == "SESSION_CANCELLED"
                assert cancelled_events[-1]["sim_ms"] == cancelled_at
                reference_prefix = [
                    event
                    for event in reference_s_state["events"]
                    if event["sim_ms"] <= cancelled_at
                ]
                assert cancelled_events[:-1] == reference_prefix, (
                    "a cancelled instant run does not equal the reference prefix"
                )
                assert len(cancelled_events) < len(reference_s_state["events"])
                cancelled_telemetry = states[cancelled_id]["telemetry"]
                reference_telemetry = [
                    row
                    for row in reference_s_state["telemetry"]
                    if row["delivered_sim_ms"] <= cancelled_at
                ]
                assert cancelled_telemetry == reference_telemetry, (
                    "the cancelled run's delivered reports are not the reference prefix"
                )
                assert states[cancelled_id]["runner"][0]["sim_ms"] == cancelled_at
                assert states[cancelled_id]["summary"][0]["observed_outcome"] != "FAILED", (
                    "a cancelled long-enough run must not report the reference failure"
                )
        finally:
            await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())


# --------------------------------------------------------------------------------------
# 8. Speed change: new interval, reset achieved, no catch-up
# --------------------------------------------------------------------------------------


def test_speed_change_resets_achieved_and_the_next_tick_uses_the_new_interval(
    speed_urls: DatabaseUrls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """60x -> 1x -> 60x on a 16-tick healthy session; achieved reflects the new speed.

    A same-value call writes nothing and keeps the task and its deadline.  A real change
    resets achieved to unknown, the next tick is due exactly one new interval later, and
    after 10 s the achieved speed is the new requested rate (about 1x).  The change back
    to 60x resets achieved to unknown again and makes the next tick wait 1/60 s.
    The final rows, with the two SPEED_CHANGED events removed, equal an uninterrupted
    60x reference: no tick was skipped, repeated or caught up.
    """

    async def scenario() -> None:
        app_pool, tech_pool = _pools(speed_urls)
        clock = ManualClock()
        supervisor = RunnerSupervisor(app_pool, tech_pool, limits=SWEEP_LIMITS, clock=clock)
        try:
            async with connected(speed_urls.owner_dsn) as owner:
                epoch = int(await owner.fetchval("SELECT epoch FROM runner.runner_ownership"))
                reference_id = await _create_session(app_pool, owner, "healthy", speed=60)
                changed_id = await _create_session(app_pool, owner, "healthy", speed=60)
                await _shorten_healthy(owner, reference_id)
                await _shorten_healthy(owner, changed_id)

                # Uninterrupted reference under the current owner, before the takeover.
                loaded = await start_session_transaction(
                    app_pool, session_id=reference_id, owner_epoch=epoch
                )
                reference_runtime = loaded.runtime
                assert reference_runtime is not None
                while True:
                    written = await commit_next_tick(app_pool, reference_runtime)
                    if written.finished:
                        break

                await supervisor.start()
                await _ready(supervisor)
                await supervisor.start_session(changed_id)
                await _wait_for_parked(clock, supervisor, [changed_id], timeout=20.0)
                assert clock.sleeps == [pytest.approx(1.0 / 60)]

                for _ in range(3):
                    clock.advance(_next_deadline(clock) - clock.monotonic())
                    await _wait_for_parked(clock, supervisor, [changed_id], timeout=20.0)
                row = (await _runner_rows(owner, [changed_id]))[changed_id]
                assert row["sim_ms"] == 3 * TICK_MS, row
                assert row["speed"] == "60", row

                # Same value: no row, no event, no new task, no moved deadline.
                task_before = supervisor._tasks[changed_id]
                deadline_before = _next_deadline(clock)
                sleeps_before = list(clock.sleeps)
                unchanged = await supervisor.set_speed(changed_id, 60)
                assert unchanged.speed == 60
                assert unchanged.sim_ms == 3 * TICK_MS
                assert supervisor._tasks[changed_id] is task_before
                assert _next_deadline(clock) == pytest.approx(deadline_before)
                assert clock.sleeps == sleeps_before
                assert (await _runner_rows(owner, [changed_id]))[changed_id] == row

                # 60x -> 1x: reset achieved, next tick one NEW interval later.  The sweep
                # waits meanwhile, or it would hide a speed change that starts no task.
                monkeypatch.setattr(runner_service, "TASK_SWEEP_INTERVAL_SECONDS", float("inf"))
                changed_at_clock = clock.monotonic()
                to_slow = await supervisor.set_speed(changed_id, 1)
                assert to_slow.state is RunnerStatus.RUNNING
                assert to_slow.speed == 1
                assert to_slow.sim_ms == 3 * TICK_MS
                assert supervisor.achieved_speed(changed_id) is None
                # The command waits 0.25 s for the old task; it may take longer to end.
                await _wait_until(task_before.done, timeout=20.0, what="the old task to end")
                await _wait_for_parked(
                    clock, supervisor, [changed_id], timeout=20.0, all_running=True
                )
                assert supervisor._tasks[changed_id] is not task_before
                assert _next_deadline(clock) == pytest.approx(changed_at_clock + 1.0, abs=1e-9)
                assert clock.sleeps[-1] == pytest.approx(1.0, abs=1e-9)
                events = (await all_session_rows(owner, changed_id))["events"]
                assert events[-1]["event_type"] == "SPEED_CHANGED"
                assert events[-1]["payload"] == {"old_speed": 60, "new_speed": 1}
                assert events[-1]["sim_ms"] == 3 * TICK_MS
                assert events[-1]["recorded_at"]

                while clock.monotonic() < changed_at_clock + 10.5:
                    clock.advance(_next_deadline(clock) - clock.monotonic())
                    await _wait_for_parked(clock, supervisor, [changed_id], timeout=20.0)
                # One tick per second: 11 ticks in the 11 s since the change, no burst.
                row = (await _runner_rows(owner, [changed_id]))[changed_id]
                assert row["sim_ms"] == 3 * TICK_MS + 11 * TICK_MS, row
                achieved_slow = supervisor.achieved_speed(changed_id)
                assert achieved_slow is not None
                assert achieved_slow == pytest.approx(1.0, abs=0.05), achieved_slow
                assert 0.0 < achieved_slow < 60

                # 1x -> 60x: reset achieved again; the next tick waits 1/60 s.
                back_at_clock = clock.monotonic()
                back = await supervisor.set_speed(changed_id, 60)
                assert back.state is RunnerStatus.RUNNING
                assert back.speed == 60
                assert back.sim_ms == row["sim_ms"]
                assert supervisor.achieved_speed(changed_id) is None
                await _wait_for_parked(
                    clock, supervisor, [changed_id], timeout=20.0, all_running=True
                )
                monkeypatch.undo()
                assert _next_deadline(clock) == pytest.approx(back_at_clock + 1.0 / 60, abs=1e-9)
                assert clock.sleeps[-1] == pytest.approx(1.0 / 60, abs=1e-9)

                # The 16-tick scenario ends two ticks after the change back, so the 60x
                # window cannot refill: achieved stays unknown through completion.
                for expected_sim in (15 * TICK_MS, 16 * TICK_MS):
                    clock.advance(_next_deadline(clock) - clock.monotonic())
                    await _wait_for_parked(clock, supervisor, [changed_id], timeout=20.0)
                    row = (await _runner_rows(owner, [changed_id]))[changed_id]
                    assert row["sim_ms"] == expected_sim, row
                assert await _all_in_state(owner, [changed_id])
                assert supervisor.achieved_speed(changed_id) is None, "finished achieved is None"
                assert await _all_in_state(owner, [reference_id])

                changed_state = await semantic_state(owner, changed_id)
                reference_state = await semantic_state(owner, reference_id)
                assert changed_state["runner"][0]["speed"] == "60"
                assert changed_state["runner"][0]["sim_ms"] == SHORT_TICKS * TICK_MS
                normalised = _normalise_state(
                    changed_state,
                    drop_events=("SPEED_CHANGED",),
                    drop_speed_setting=True,
                    drop_owner_epoch=True,
                )
                expected = _normalise_state(
                    reference_state, drop_speed_setting=True, drop_owner_epoch=True
                )
                _assert_same_case_projection(normalised, expected, context="speed change")
                assert normalised == expected, (
                    "the 60x -> 1x -> 60x run's normalised rows differ from the 60x reference"
                )
                assert_checkpoint_tuple(await session_state(owner, changed_id))
        finally:
            await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())


def test_speed_change_is_stored_while_paused_and_created(speed_urls: DatabaseUrls) -> None:
    """A speed stored in CREATED or paused state is kept and used by the next tick.

    In CREATED the state, simulated time and event count stay put; after start the first
    wait is the new interval.  While paused the row stays paused at the same sim_ms, a
    day passes with no tick and no row change, and after resume the next tick is due one
    new interval after the resume, not one old interval.
    """

    async def scenario() -> None:
        app_pool, tech_pool = _pools(speed_urls)
        clock = ManualClock()
        supervisor = RunnerSupervisor(app_pool, tech_pool, limits=SWEEP_LIMITS, clock=clock)
        try:
            await supervisor.start()
            await _ready(supervisor)
            async with connected(speed_urls.owner_dsn) as owner:
                created_id = await _create_session(app_pool, owner, "healthy", speed=60)
                paused_id = await _create_session(app_pool, owner, "healthy", speed=60)

                # CREATED: stored, still CREATED at sim 0, one SPEED_CHANGED event.
                stored = await supervisor.set_speed(created_id, 30)
                assert stored.state is RunnerStatus.CREATED
                assert stored.speed == 30
                assert stored.sim_ms == 0
                row = (await _runner_rows(owner, [created_id]))[created_id]
                assert row["runner_state"] == "CREATED"
                assert row["speed"] == "30"
                assert row["sim_ms"] == 0
                events = (await all_session_rows(owner, created_id))["events"]
                assert events[-1]["event_type"] == "SPEED_CHANGED"
                assert events[-1]["payload"] == {"old_speed": 60, "new_speed": 30}
                assert events[-1]["sim_ms"] == 0

                await supervisor.start_session(created_id)
                await _wait_for_parked(clock, supervisor, [created_id], timeout=20.0)
                assert clock.sleeps == [pytest.approx(1.0 / 30)]
                clock.advance(_next_deadline(clock) - clock.monotonic())
                await _wait_for_parked(clock, supervisor, [created_id], timeout=20.0)
                assert (await _runner_rows(owner, [created_id]))[created_id]["sim_ms"] == TICK_MS
                await supervisor.cancel_session(created_id)

                # RUNNING at 60x: one tick, then pause.
                await supervisor.start_session(paused_id)
                await _wait_for_parked(clock, supervisor, [paused_id], timeout=20.0)
                clock.advance(_next_deadline(clock) - clock.monotonic())
                await _wait_for_parked(clock, supervisor, [paused_id], timeout=20.0)
                paused_state = await supervisor.pause_session(paused_id)
                assert paused_state.state is RunnerStatus.OPERATOR_PAUSED
                paused_at = paused_state.sim_ms
                assert paused_at == TICK_MS
                assert supervisor.achieved_speed(paused_id) is None

                stored = await supervisor.set_speed(paused_id, 10)
                assert stored.state is RunnerStatus.OPERATOR_PAUSED
                assert stored.speed == 10
                assert stored.sim_ms == paused_at
                assert supervisor.achieved_speed(paused_id) is None
                frozen = await all_session_rows(owner, paused_id)
                assert frozen["runner"][0]["runner_state"] == "OPERATOR_PAUSED"
                assert frozen["runner"][0]["speed"] == "10"
                assert frozen["runner"][0]["sim_ms"] == paused_at
                assert frozen["events"][-1]["event_type"] == "SPEED_CHANGED"
                assert frozen["events"][-1]["payload"] == {"old_speed": 60, "new_speed": 10}
                assert frozen["events"][-1]["sim_ms"] == paused_at

                # A day passes while paused: no task, no tick, no row change.
                clock.advance(ONE_DAY_SECONDS)
                await asyncio.sleep(0.01)
                assert clock.pending_sleeps == 0
                assert await all_session_rows(owner, paused_id) == frozen
                assert (await _runner_rows(owner, [paused_id]))[paused_id]["sim_ms"] == paused_at

                resume_clock = clock.monotonic()
                resumed = await supervisor.resume_session(paused_id)
                assert resumed.state is RunnerStatus.RUNNING
                assert resumed.sim_ms == paused_at
                assert supervisor.achieved_speed(paused_id) is None
                await _wait_for_parked(clock, supervisor, [paused_id], timeout=20.0)
                assert _next_deadline(clock) == pytest.approx(resume_clock + 1.0 / 10, abs=1e-9)
                assert clock.sleeps[-1] == pytest.approx(1.0 / 10, abs=1e-9)
                clock.advance(_next_deadline(clock) - clock.monotonic())
                await _wait_for_parked(clock, supervisor, [paused_id], timeout=20.0)
                assert (await _runner_rows(owner, [paused_id]))[paused_id]["sim_ms"] == (
                    paused_at + TICK_MS
                )
                assert supervisor.achieved_speed(paused_id) is None
                cancelled = await supervisor.cancel_session(paused_id)
                assert cancelled.state is RunnerStatus.CANCELLED
        finally:
            await supervisor.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())


# --------------------------------------------------------------------------------------
# 9. Achieved-speed measurements through the real HTTP API
# --------------------------------------------------------------------------------------

MEASURE_POLL_SECONDS = 0.2
MEASURE_TIMEOUT_SECONDS = 300.0
MEASURE_MARGIN = 1.05
MEASURE_WARMUP_SECONDS = 9.9


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _get_session(client: httpx.Client, session_id: str) -> dict[str, Any]:
    response = client.get(f"/sessions/{session_id}")
    assert response.status_code == 200, response.text[:400]
    return response.json()


def _list_sessions(client: httpx.Client) -> dict[str, dict[str, Any]]:
    response = client.get("/sessions", params={"limit": 200})
    assert response.status_code == 200, response.text[:400]
    return {item["id"]: item for item in response.json()["items"]}


def _observe_until(
    client: httpx.Client,
    session_ids: list[str],
    *,
    stop: Callable[[dict[str, dict[str, Any]]], bool],
    timeout: float,
    what: str,
) -> tuple[dict[str, list[tuple[float, float | None]]], dict[str, dict[str, Any]], float]:
    """Poll the session answers; return (elapsed, achieved) samples, bodies and poll start.

    ``started`` is a monotonic reading; elapsed duration is never derived by subtracting
    two wall-clock readings, because the host clock may step.
    """

    samples: dict[str, list[tuple[float, float | None]]] = {sid: [] for sid in session_ids}
    started = time.monotonic()
    deadline = started + timeout
    while True:
        bodies = _list_sessions(client)
        elapsed = time.monotonic() - started
        for sid in session_ids:
            samples[sid].append((elapsed, bodies[sid]["achieved_speed"]))
        if stop(bodies):
            return samples, bodies, started
        assert time.monotonic() < deadline, f"timed out after {timeout:.0f}s waiting for {what}"
        time.sleep(MEASURE_POLL_SECONDS)


def _summarise_measurement(
    session_ids: list[str],
    samples: dict[str, list[tuple[float, float | None]]],
    bodies: dict[str, dict[str, Any]],
    *,
    speed: int | str,
    observe_started: float,
    session_started: Mapping[str, float],
) -> dict[str, Any]:
    """Check the reporting rules and return the measured numbers of every session."""

    sessions: list[dict[str, Any]] = []
    for sid in session_ids:
        body = bodies[sid]
        assert body["requested_speed"] == speed, body
        assert body["speed"] == speed, body
        assert body["runner_state"] == "FINISHED", body
        assert body["achieved_speed"] is None, "a finished session must report achieved_speed None"
        started_at = _parse_time(body["started_at"])
        finished_at = _parse_time(body["finished_at"])
        duration = (finished_at - started_at).total_seconds()
        known = [(at, value) for at, value in samples[sid] if value is not None]
        for at, value in known:
            assert value is not None and value > 0.0, (sid, at, value)
            if speed != "instant":
                assert value <= float(speed) * MEASURE_MARGIN + 0.5, (sid, at, value, speed)
        if known:
            # Measured with monotonic readings only: the session was started no earlier
            # than session_started[sid], and the poll began at observe_started. The
            # value itself can only exist once a sample at least 10 s old anchors the
            # window. Subtracting wall-clock timestamps here failed on a clock step.
            first = observe_started + known[0][0] - session_started[sid]
            assert first >= MEASURE_WARMUP_SECONDS, (
                f"{sid}: achieved speed first observed {first:.2f}s after its start"
            )
        # The first value needs a sample at least 10 s old plus a poll; only demand it
        # when the run was clearly longer than the window and those polls (12 s).
        if duration > 12.0:
            assert known, f"{sid}: no achieved speed after the 10 s window filled"
        sessions.append(
            {
                "session": sid,
                "duration": round(duration, 3),
                "ticks": body["sim_ms"] // TICK_MS,
                "effective": round((body["sim_ms"] / 1000.0) / duration, 2),
                "first_known": None if not known else round(known[0][1], 3),
                "last_known": None if not known else round(known[-1][1], 3),
                "min_known": None if not known else round(min(v for _, v in known), 3),
                "max_known": None if not known else round(max(v for _, v in known), 3),
                "known_samples": len(known),
            }
        )
    return {"count": len(session_ids), "speed": speed, "sessions": sessions}


def _measure_phase(client: httpx.Client, *, count: int, speed: int | str) -> dict[str, Any]:
    """Create, start and observe ``count`` healthy sessions at ``speed`` through the API."""

    vehicle = support.seeded_vehicle(client)
    scenario = support.scenario_id_by_slug(client, "healthy")
    created = [
        support.create_session(client, vehicle["id"], scenario, speed=speed) for _ in range(count)
    ]
    session_ids = [item["id"] for item in created]
    session_started: dict[str, float] = {}
    for item in created:
        session_started[item["id"]] = time.monotonic()
        response = client.post(f"/sessions/{item['id']}/start")
        assert response.status_code == 200, response.text[:400]
    samples, bodies, observe_started = _observe_until(
        client,
        session_ids,
        stop=lambda current: all(current[sid]["runner_state"] == "FINISHED" for sid in session_ids),
        timeout=MEASURE_TIMEOUT_SECONDS,
        what=f"{count} session(s) at {speed}x to finish",
    )
    result = _summarise_measurement(
        session_ids,
        samples,
        bodies,
        speed=speed,
        observe_started=observe_started,
        session_started=session_started,
    )
    durations = [item["duration"] for item in result["sessions"]]
    result["wall"] = round(max(durations), 2)
    return result


def _measure_one_at_60_with_pause(client: httpx.Client) -> dict[str, Any]:
    """One 60x session: achieved after the window, then unknown while paused/reset."""

    speed = 60
    vehicle = support.seeded_vehicle(client)
    scenario = support.scenario_id_by_slug(client, "healthy")
    created = support.create_session(client, vehicle["id"], scenario, speed=speed)
    session_id = created["id"]
    started_monotonic = time.monotonic()
    started = client.post(f"/sessions/{session_id}/start")
    assert started.status_code == 200, started.text[:400]
    started_body = started.json()
    assert started_body["requested_speed"] == speed
    assert started_body["achieved_speed"] is None

    wait_deadline = time.monotonic() + 30.0
    body = started_body
    while body["achieved_speed"] is None:
        assert body["runner_state"] == "RUNNING", body
        assert body["requested_speed"] == speed, body
        assert body["speed"] == speed, body
        assert time.monotonic() < wait_deadline, "1@60: achieved speed did not become known"
        time.sleep(MEASURE_POLL_SECONDS)
        body = _get_session(client, session_id)
    first_known = body["achieved_speed"]
    after_start = time.monotonic() - started_monotonic
    assert first_known is not None and 0.0 < first_known <= speed * MEASURE_MARGIN + 0.5
    assert after_start >= MEASURE_WARMUP_SECONDS, after_start
    assert after_start < 20.0, after_start

    # A paused session reports unknown achieved speed, as does a resumed one until a
    # fresh window fills.
    paused = client.post(f"/sessions/{session_id}/pause")
    assert paused.status_code == 200, paused.text[:400]
    paused_body = paused.json()
    assert paused_body["runner_state"] == "OPERATOR_PAUSED", paused_body
    assert paused_body["requested_speed"] == speed
    assert paused_body["achieved_speed"] is None, "a paused session must report unknown"
    time.sleep(0.25)
    still_paused = _get_session(client, session_id)
    assert still_paused["runner_state"] == "OPERATOR_PAUSED"
    assert still_paused["achieved_speed"] is None

    resumed = client.post(f"/sessions/{session_id}/resume")
    assert resumed.status_code == 200, resumed.text[:400]
    resumed_body = resumed.json()
    assert resumed_body["runner_state"] == "RUNNING", resumed_body
    assert resumed_body["achieved_speed"] is None, "resume resets the achieved window"
    assert _get_session(client, session_id)["achieved_speed"] is None

    cancelled = client.post(f"/sessions/{session_id}/cancel")
    assert cancelled.status_code == 200, cancelled.text[:400]
    cancelled_body = cancelled.json()
    assert cancelled_body["runner_state"] == "CANCELLED", cancelled_body
    assert cancelled_body["achieved_speed"] is None

    return {
        "count": 1,
        "speed": speed,
        "sessions": [
            {
                "session": session_id,
                "first_known": round(first_known, 3),
                "first_known_after_start_seconds": round(after_start, 3),
                "state_after_measurement": "CANCELLED after pause/resume check",
            }
        ],
    }


def test_achieved_speed_measurements_for_one_and_ten_session_runs(
    measure_database: DatabaseUrls, measure_server: support.ApiServer
) -> None:
    """Measured achieved speed over the last 10 s, from the real session answer.

    These numbers are observations, not pass conditions.  Only the reporting rules are
    asserted: requested_speed in the answer, unknown before a 10 s window exists and
    whenever the session is not RUNNING, positive values at most the requested rate
    plus a small margin (instant has no numeric bound).  Every ``MEASUREMENT`` line
    prints one scenario's observations for review.

    The one 120x session finishes its 1095 ticks in about 9.2 s, before the 10 s window
    can fill, so its achieved speed is None for the whole run; its effective tick rate
    (1095 ticks / wall time, about 119x) is reported as a supplement.  Ten sessions at
    120x ask for 1,200 ticks/s; when the process cannot do that, the achieved speed
    after the window says so (well below 120).  Ten at instant report the measured
    ticks per second of the process, not a numeric requested rate.
    """

    results: list[dict[str, Any]] = []
    with httpx.Client(base_url=measure_server.api_url, timeout=30.0) as client:
        results.append(_measure_one_at_60_with_pause(client))
        for count, speed in ((1, 120), (10, 60), (10, 120), (10, "instant")):
            support.reset_database(measure_database)
            results.append(_measure_phase(client, count=count, speed=speed))
    for result in results:
        print("MEASUREMENT " + json.dumps(result, sort_keys=True))
