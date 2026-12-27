"""Database-level runner behaviour: one atomic tick, ownership fencing and storage.

These tests talk to PostgreSQL directly through the application pool, without an HTTP
server, so they can inject database faults at an exact point of a tick and observe
exactly what survived. Every test runs against its own disposable database derived from
the configured test database. A tick is driven with the real store code and the real
engines; the reference session runs the same configuration without any fault.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import asyncpg
import pytest
from sqlalchemy import text

from ota_sim.api import writes
from ota_sim.diagnostics.contracts import FindingStatus
from ota_sim.persistence.events import (
    OwnerChangedPayload,
    RestartReason,
    SessionPausedPayload,
    append_event,
)
from ota_sim.persistence.pools import ApplicationPool
from ota_sim.runner.ownership import take_over
from ota_sim.runner.state import RunnerStatus
from ota_sim.runner.store import (
    StaleOwner,
    TickRejected,
    commit_next_tick,
    load_runtime,
    mark_restart_paused,
    resume_session_transaction,
    start_session_transaction,
    store_delivery,
)

from . import support
from .support import DatabaseUrls, connected

pytestmark = pytest.mark.integration

CASES = ("healthy", "actual_stall", "stale_display", "missing_telemetry")
STARTING_VERSION = "SYN-1.4.0"
TARGET_VERSION = "SYN-1.5.0"
OWNERSHIP_LOCK_KEY = 0x4F54415F524E4E52


# --------------------------------------------------------------------------------------
# Disposable database and connection helpers
# --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def runner_urls(db_urls: DatabaseUrls, database_ready: DatabaseUrls) -> Iterator[DatabaseUrls]:
    """A database of its own so no other module's API server can own these sessions."""

    database = support.derived_database_name(db_urls, "runner_db")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        support.bootstrap_session_database(urls)
        yield urls
    finally:
        support.drop_database(db_urls, database)


@pytest.fixture(autouse=True)
def runner_database(runner_urls: DatabaseUrls) -> Iterator[DatabaseUrls]:
    support.reset_database(runner_urls)
    yield runner_urls


def _run(value: Any) -> Any:
    return asyncio.run(value)


@asynccontextmanager
async def _application_pool(urls: DatabaseUrls) -> AsyncIterator[ApplicationPool]:
    """The application role's pool against this module's derived database."""

    pool = ApplicationPool(urls.app.render_as_string(hide_password=False))
    try:
        yield pool
    finally:
        await pool.dispose()


async def _ownership_epoch(conn: asyncpg.Connection) -> int:
    return int(await conn.fetchval("SELECT epoch FROM runner.runner_ownership"))


async def _create_case_session(
    pool: ApplicationPool,
    *,
    case: str,
    speed: int | str = "instant",
    seed: int = 42,
    vehicle_code: str = "SYN-VEH-001",
) -> UUID:
    async with pool.connect() as conn:
        vehicle_id = (
            await conn.execute(
                text("SELECT id FROM observed.vehicles WHERE synthetic_code = :code"),
                {"code": vehicle_code},
            )
        ).scalar_one()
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
        seed=seed,
        speed=speed,
    )


async def _event_ids(conn: asyncpg.Connection, session_id: UUID) -> list[int]:
    rows = await conn.fetch(
        "SELECT event_id FROM runner.session_events WHERE session_id = $1 ORDER BY event_id",
        session_id,
    )
    return [int(row["event_id"]) for row in rows]


async def _events(
    conn: asyncpg.Connection, session_id: UUID, *, event_type: str | None = None
) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        "SELECT event_id, sim_ms, event_type, visibility, schema_version, payload "
        "FROM runner.session_events WHERE session_id = $1 ORDER BY event_id",
        session_id,
    )
    events = [dict(row) for row in rows]
    for event in events:
        event["payload"] = json.loads(event["payload"])
    if event_type is not None:
        events = [event for event in events if event["event_type"] == event_type]
    return events


def _assert_contiguous_ids(ids: Sequence[int], *, context: str) -> None:
    assert list(ids) == list(range(1, len(ids) + 1)), f"{context}: event ids are not 1..n: {ids}"


# --------------------------------------------------------------------------------------
# Per-session state: one compact read for the tick loop, full rows for the comparison
# --------------------------------------------------------------------------------------

_ORDERED_SESSION_TABLES: tuple[tuple[str, str, str, str], ...] = (
    ("runner", "runner.runner_states", "session_id", "session_id"),
    ("checkpoint", "private.session_checkpoints", "session_id", "session_id"),
    ("events", "runner.session_events", "session_id", "event_id"),
    ("telemetry", "observed.telemetry_samples", "session_id", "source_sequence"),
    ("findings", "observed.findings", "session_id", "occurrence_id"),
    ("transitions", "private.state_transitions", "session_id", "event_id"),
    ("summary", "observed.session_summaries", "session_id", "session_id"),
    ("truth", "private.session_truth", "session_id", "session_id"),
    ("session", "runner.update_sessions", "id", "id"),
    ("config", "private.simulation_configs", "session_id", "session_id"),
)

_VOLATILE_COLUMNS: dict[str, tuple[str, ...]] = {
    "runner": ("session_id", "started_at", "finished_at"),
    "checkpoint": ("session_id",),
    "events": ("session_id", "recorded_at"),
    "telemetry": ("session_id",),
    "findings": ("id", "session_id"),
    "transitions": ("session_id",),
    "summary": ("session_id",),
    "truth": ("session_id",),
    "session": ("id", "vehicle_id", "created_at"),
    "config": ("session_id",),
}


async def all_session_rows(
    conn: asyncpg.Connection, session_id: UUID
) -> dict[str, list[dict[str, Any]]]:
    """Every row that belongs to one session, exactly as PostgreSQL serializes it."""

    tables: dict[str, list[dict[str, Any]]] = {}
    for name, table, key, order in _ORDERED_SESSION_TABLES:
        rows = await conn.fetch(
            f"SELECT to_jsonb(t) AS row FROM {table} AS t WHERE t.{key} = $1 ORDER BY t.{order}",
            session_id,
        )
        tables[name] = [json.loads(row["row"]) for row in rows]
    return tables


async def semantic_state(conn: asyncpg.Connection, session_id: UUID) -> dict[str, Any]:
    """All rows of a session without identifiers or wall-clock times, ready to compare."""

    rows = await all_session_rows(conn, session_id)
    state: dict[str, Any] = {
        name: [
            {key: value for key, value in row.items() if key not in _VOLATILE_COLUMNS[name]}
            for row in table
        ]
        for name, table in rows.items()
    }
    vehicle = await conn.fetchrow(
        "SELECT v.synthetic_code, v.last_confirmed_version FROM observed.vehicles AS v "
        "JOIN runner.update_sessions AS u ON u.vehicle_id = v.id WHERE u.id = $1",
        session_id,
    )
    assert vehicle is not None
    state["vehicle"] = dict(vehicle)
    return state


_STATE_SQL = """
SELECT
    (SELECT to_jsonb(r) - 'session_id' - 'started_at' - 'finished_at'
       FROM runner.runner_states AS r WHERE r.session_id = $1) AS runner,
    (SELECT to_jsonb(c) - 'session_id'
       FROM private.session_checkpoints AS c WHERE c.session_id = $1) AS checkpoint,
    (SELECT count(*) FROM runner.session_events AS e WHERE e.session_id = $1) AS event_count,
    (SELECT coalesce(max(event_id), 0) FROM runner.session_events AS e
       WHERE e.session_id = $1) AS event_max,
    (SELECT count(*) FROM observed.telemetry_samples AS t WHERE t.session_id = $1)
        AS telemetry_count,
    (SELECT count(*) FROM observed.findings AS f WHERE f.session_id = $1) AS finding_count,
    (SELECT count(*) FROM private.state_transitions AS tr WHERE tr.session_id = $1)
        AS transition_count,
    (SELECT to_jsonb(s) - 'session_id' FROM observed.session_summaries AS s
       WHERE s.session_id = $1) AS summary,
    (SELECT to_jsonb(t) - 'session_id' FROM private.session_truth AS t
       WHERE t.session_id = $1) AS truth
"""


async def session_state(conn: asyncpg.Connection, session_id: UUID) -> dict[str, Any]:
    """The compact state of one session, read in a single round trip."""

    row = await conn.fetchrow(_STATE_SQL, session_id)
    state = dict(row)
    for key in ("runner", "checkpoint", "summary", "truth"):
        raw = state[key]
        state[key] = None if raw is None else json.loads(raw)
    return state


def assert_checkpoint_tuple(state: Mapping[str, Any], *, exact_event_cursor: bool = True) -> None:
    """The read-back invariants: clock, event cursor and source cursor agree."""

    runner = state["runner"]
    checkpoint = state["checkpoint"]
    assert runner is not None and checkpoint is not None
    assert checkpoint["sim_ms"] == runner["sim_ms"], (checkpoint["sim_ms"], runner["sim_ms"])
    assert checkpoint["sim_state"]["sim_ms"] == runner["sim_ms"]
    assert checkpoint["rule_memory"]["last_evaluated_sim_ms"] == runner["sim_ms"]
    assert checkpoint["delivery_state"]["last_sequence"] == checkpoint["last_source_sequence"]
    assert state["event_count"] == state["event_max"], (state["event_count"], state["event_max"])
    assert checkpoint["last_source_sequence"] >= 0
    if exact_event_cursor:
        assert checkpoint["last_event_id"] == runner["last_event_id"] == state["event_max"], (
            checkpoint["last_event_id"],
            runner["last_event_id"],
            state["event_max"],
        )
    else:
        assert checkpoint["last_event_id"] <= runner["last_event_id"] == state["event_max"]


def _without_restart_pair(state: Mapping[str, Any]) -> dict[str, Any]:
    """Drop the takeover pause and its matching resume, renumbering the rest.

    The uninterrupted reference has no RESTART_PAUSED / SESSION_RESUMED pair. Removing
    the pair from a restarted run must leave the same events (with event ids 1..n and
    the same transitions) as the reference wrote.
    """

    copied = json.loads(json.dumps(state, default=str))
    kept: list[dict[str, Any]] = []
    mapping: dict[int, int] = {}
    public_next = 0
    for event in copied["events"]:
        if event["event_type"] in {"RESTART_PAUSED", "SESSION_RESUMED"}:
            continue
        new_id = len(kept) + 1
        mapping[int(event["event_id"])] = new_id
        event["event_id"] = new_id
        # Both removed events are public (ADMIN), so the public numbers are
        # renumbered in the same internal order as the reference run.
        if event.get("public_id") is not None:
            public_next += 1
            event["public_id"] = public_next
        kept.append(event)
    copied["events"] = kept
    for transition in copied["transitions"]:
        transition["event_id"] = mapping[int(transition["event_id"])]
    for table in ("runner", "checkpoint"):
        rows = copied[table]
        rows[0]["last_event_id"] = len(kept)
    copied["runner"][0]["last_public_id"] = public_next
    return copied


# --------------------------------------------------------------------------------------
# Fault injection: a checkpoint trigger that fails an armed session's tick
# --------------------------------------------------------------------------------------

FAIL_CHECKPOINT_DDL = """
CREATE TABLE private.ota_test_failures (
    session_id uuid PRIMARY KEY
);
GRANT SELECT ON private.ota_test_failures TO ota_app;
CREATE OR REPLACE FUNCTION private.ota_test_fail_checkpoint() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF EXISTS (SELECT 1 FROM private.ota_test_failures WHERE session_id = NEW.session_id) THEN
        RAISE EXCEPTION 'ota_test injected checkpoint failure' USING ERRCODE = 'P0001';
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS ota_test_fail_checkpoint ON private.session_checkpoints;
CREATE TRIGGER ota_test_fail_checkpoint
BEFORE UPDATE ON private.session_checkpoints
FOR EACH ROW EXECUTE FUNCTION private.ota_test_fail_checkpoint();
"""

DROP_FAIL_CHECKPOINT_DDL = """
DROP TRIGGER IF EXISTS ota_test_fail_checkpoint ON private.session_checkpoints;
DROP FUNCTION IF EXISTS private.ota_test_fail_checkpoint();
DROP TABLE IF EXISTS private.ota_test_failures;
"""


# --------------------------------------------------------------------------------------
# 1. A rolled-back attempt at every tick of the four core cases
# --------------------------------------------------------------------------------------


async def _rolled_back_tick_case(
    pool: ApplicationPool, urls: DatabaseUrls, case: str
) -> tuple[str, int]:
    async with connected(urls.owner_dsn) as owner:
        epoch = await _ownership_epoch(owner)
        reference_id = await _create_case_session(pool, case=case)
        target_id = await _create_case_session(pool, case=case)
        reference = (
            await start_session_transaction(pool, session_id=reference_id, owner_epoch=epoch)
        ).runtime
        target = (
            await start_session_transaction(pool, session_id=target_id, owner_epoch=epoch)
        ).runtime
        assert reference is not None and target is not None
        previous = await session_state(owner, target_id)
        assert previous == await session_state(owner, reference_id)
        assert_checkpoint_tuple(previous)
        _assert_contiguous_ids(await _event_ids(owner, target_id), context=f"{case} start")
        ticks = 0
        while True:
            ticks += 1
            reference_written = await commit_next_tick(pool, reference)
            await owner.execute(
                "INSERT INTO private.ota_test_failures (session_id) VALUES ($1) "
                "ON CONFLICT DO NOTHING",
                target_id,
            )
            try:
                await commit_next_tick(pool, target)
            except Exception as error:
                assert "ota_test injected checkpoint failure" in str(error), (
                    f"{case} tick {ticks}: unexpected error {error!r}"
                )
            else:
                raise AssertionError(
                    f"{case} tick {ticks}: the armed checkpoint trigger did not fail the tick"
                )
            rolled_back = await session_state(owner, target_id)
            assert rolled_back == previous, (
                f"{case} tick {ticks}: the rolled-back attempt changed state at "
                f"sim_ms={reference.runner.sim_ms}"
            )
            assert_checkpoint_tuple(rolled_back)
            await owner.execute(
                "DELETE FROM private.ota_test_failures WHERE session_id = $1", target_id
            )
            # Commit and forget: the mutated in-memory runtime is thrown away and the
            # session is read back before the next successful tick.
            loaded = await load_runtime(pool, target_id, expected_epoch=epoch)
            assert loaded.runtime is not None
            target = loaded.runtime
            target_written = await commit_next_tick(pool, target)
            assert target_written.finished == reference_written.finished
            current = await session_state(owner, target_id)
            assert current == await session_state(owner, reference_id), (
                f"{case} tick {ticks}: after one retry the state differs at "
                f"sim_ms={reference.runner.sim_ms}"
            )
            assert_checkpoint_tuple(current)
            previous = current
            if target_written.finished:
                break
        assert await semantic_state(owner, target_id) == await semantic_state(
            owner, reference_id
        ), f"{case}: the complete final state differs from the uninterrupted run"
        _assert_contiguous_ids(await _event_ids(owner, target_id), context=f"{case} final")
        return case, ticks


def test_every_tick_of_four_cases_survives_a_rolled_back_attempt(
    runner_urls: DatabaseUrls,
) -> None:
    async def scenario() -> list[tuple[str, int]]:
        async with _application_pool(runner_urls) as pool:
            async with connected(runner_urls.owner_dsn) as owner:
                await owner.execute(FAIL_CHECKPOINT_DDL)
            try:
                return await asyncio.gather(
                    *(_rolled_back_tick_case(pool, runner_urls, case) for case in CASES)
                )
            finally:
                async with connected(runner_urls.owner_dsn) as owner:
                    await owner.execute(DROP_FAIL_CHECKPOINT_DDL)

    results = _run(scenario())
    assert [case for case, _ in results] == list(CASES)
    assert all(ticks > 700 for _, ticks in results), results


# --------------------------------------------------------------------------------------
# 2. A cut connection while COMMIT is in flight
# --------------------------------------------------------------------------------------

SLEEP_AT_COMMIT_DDL = """
CREATE OR REPLACE FUNCTION private.ota_test_sleep_at_commit() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_sleep(10);
    RETURN NULL;
END $$;
DROP TRIGGER IF EXISTS ota_test_sleep_at_commit ON private.session_checkpoints;
CREATE CONSTRAINT TRIGGER ota_test_sleep_at_commit
AFTER UPDATE ON private.session_checkpoints
DEFERRABLE INITIALLY DEFERRED
FOR EACH ROW
WHEN (NEW.sim_ms = 560000)
EXECUTE FUNCTION private.ota_test_sleep_at_commit();
"""

DROP_SLEEP_AT_COMMIT_DDL = """
DROP TRIGGER IF EXISTS ota_test_sleep_at_commit ON private.session_checkpoints;
DROP FUNCTION IF EXISTS private.ota_test_sleep_at_commit();
"""


async def _wait_for_application_backend(
    admin: asyncpg.Connection,
    *,
    wait_event: str,
    query_prefix: str | None = None,
    timeout: float = 20.0,
) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = await admin.fetchrow(
            "SELECT pid, query FROM pg_stat_activity WHERE datname = current_database() "
            "AND usename = 'ota_app' AND state = 'active' AND wait_event = $1",
            wait_event,
        )
        if row is not None and (
            query_prefix is None or str(row["query"]).strip().startswith(query_prefix)
        ):
            return int(row["pid"])
        await asyncio.sleep(0.02)
    raise AssertionError(f"no ota_app backend waited on {wait_event} within {timeout}s")


async def _wait_for_lock_waiters(
    admin: asyncpg.Connection, *, at_least: int, timeout: float = 20.0
) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        waiting = int(
            await admin.fetchval(
                "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() "
                "AND usename = 'ota_app' AND state = 'active' AND wait_event_type = 'Lock'"
            )
        )
        if waiting >= at_least:
            return
        await asyncio.sleep(0.02)
    raise AssertionError(f"expected {at_least} ota_app backends waiting on a lock")


async def _cut_connection_during_commit(pool: ApplicationPool, urls: DatabaseUrls) -> None:
    async with connected(urls.owner_dsn) as owner, connected(urls.admin_dsn) as admin:
        epoch = await _ownership_epoch(owner)
        reference_id = await _create_case_session(pool, case="actual_stall")
        target_id = await _create_case_session(pool, case="actual_stall")
        reference = (
            await start_session_transaction(pool, session_id=reference_id, owner_epoch=epoch)
        ).runtime
        target = (
            await start_session_transaction(pool, session_id=target_id, owner_epoch=epoch)
        ).runtime
        assert reference is not None and target is not None
        for _ in range(559):
            await commit_next_tick(pool, reference)
            await commit_next_tick(pool, target)
        before = await session_state(owner, target_id)
        assert before == await session_state(owner, reference_id)
        assert before["finding_count"] == 0
        # The reference commits the tick that opens the first finding at sim_ms 560000.
        assert (await commit_next_tick(pool, reference)).finished is False
        await owner.execute(SLEEP_AT_COMMIT_DDL)
        try:
            task = asyncio.create_task(commit_next_tick(pool, target))
            pid = await _wait_for_application_backend(
                admin, wait_event="PgSleep", query_prefix="COMMIT"
            )
            assert await admin.fetchval("SELECT pg_terminate_backend($1)", pid) is True
            with pytest.raises(Exception) as caught:
                await asyncio.wait_for(task, timeout=20)
            assert getattr(caught.value, "connection_invalidated", False) is True, (
                f"expected an invalidated connection, got {caught.value!r}"
            )
            assert "terminating connection due to administrator command" in str(caught.value)
        finally:
            await owner.execute(DROP_SLEEP_AT_COMMIT_DDL)
        # The tick that was cut during COMMIT must have disappeared without a trace: no
        # new finding, no event, no telemetry row and the old checkpoint clock.
        after = await session_state(owner, target_id)
        assert after == before
        assert after["finding_count"] == 0
        assert after["runner"]["sim_ms"] == 559000
        assert_checkpoint_tuple(after)
        _assert_contiguous_ids(await _event_ids(owner, target_id), context="after the cut")
        # Reading the session back resumes from 559000 and produces the same tick 560
        # once; from there the run matches the uninterrupted reference tick by tick.
        loaded = await load_runtime(pool, target_id, expected_epoch=epoch)
        assert loaded.runtime is not None
        target = loaded.runtime
        written = await commit_next_tick(pool, target)
        assert written.finished is False
        replayed = await session_state(owner, target_id)
        assert replayed == await session_state(owner, reference_id), (
            "the retried tick differs from the uninterrupted tick"
        )
        assert replayed["finding_count"] == 1
        assert_checkpoint_tuple(replayed)
        while True:
            reference_written = await commit_next_tick(pool, reference)
            target_written = await commit_next_tick(pool, target)
            assert target_written.finished == reference_written.finished
            assert await session_state(owner, target_id) == await session_state(
                owner, reference_id
            ), f"state differs at sim_ms={reference.runner.sim_ms}"
            if target_written.finished:
                break
        assert await semantic_state(owner, target_id) == await semantic_state(owner, reference_id)
        _assert_contiguous_ids(await _event_ids(owner, target_id), context="after the retry")


def test_a_cut_connection_during_a_slow_commit_leaves_no_partial_tick(
    runner_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _application_pool(runner_urls) as pool:
            await _cut_connection_during_commit(pool, runner_urls)

    _run(scenario())


# --------------------------------------------------------------------------------------
# 3. Takeover during a slow resume, and takeover that commits before a resume
# --------------------------------------------------------------------------------------

SLEEP_ON_RESUME_DDL = """
CREATE OR REPLACE FUNCTION private.ota_test_sleep_on_resume() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.runner_state IN ('OPERATOR_PAUSED', 'RESTART_PAUSED')
       AND NEW.runner_state = 'RUNNING' THEN
        PERFORM pg_sleep(4);
    END IF;
    RETURN NEW;
END $$;
DROP TRIGGER IF EXISTS ota_test_sleep_on_resume ON runner.runner_states;
CREATE TRIGGER ota_test_sleep_on_resume
BEFORE UPDATE ON runner.runner_states
FOR EACH ROW EXECUTE FUNCTION private.ota_test_sleep_on_resume();
"""

DROP_SLEEP_ON_RESUME_DDL = """
DROP TRIGGER IF EXISTS ota_test_sleep_on_resume ON runner.runner_states;
DROP FUNCTION IF EXISTS private.ota_test_sleep_on_resume();
"""


async def _pause_via_sql(owner: asyncpg.Connection, session_id: UUID, state: str) -> None:
    await owner.execute(
        "UPDATE runner.runner_states SET runner_state = $2, pause_reason = 'BACKEND_RESTART' "
        "WHERE session_id = $1",
        session_id,
        state,
    )


async def _slow_resume_then_takeover(pool: ApplicationPool, urls: DatabaseUrls) -> None:
    async with connected(urls.owner_dsn) as owner, connected(urls.admin_dsn) as admin:
        epoch = await _ownership_epoch(owner)
        session_id = await _create_case_session(pool, case="actual_stall")
        runtime = (
            await start_session_transaction(pool, session_id=session_id, owner_epoch=epoch)
        ).runtime
        assert runtime is not None
        for _ in range(5):
            await commit_next_tick(pool, runtime)
        paused_sim = runtime.runner.sim_ms
        await _pause_via_sql(owner, session_id, "RESTART_PAUSED")
        before = await session_state(owner, session_id)
        await owner.execute(SLEEP_ON_RESUME_DDL)
        try:
            resume_task = asyncio.create_task(
                resume_session_transaction(pool, session_id=session_id, owner_epoch=epoch)
            )
            await _wait_for_application_backend(admin, wait_event="PgSleep")
            assert not resume_task.done()
            takeover_task = asyncio.create_task(take_over(pool, RestartReason.BACKEND_RESTART))
            # The resume holds the ownership row FOR SHARE; the takeover must wait for
            # it rather than reading an epoch the resume is in the middle of using.
            await _wait_for_lock_waiters(admin, at_least=1)
            assert not takeover_task.done()
            await asyncio.wait_for(resume_task, timeout=20)
            new_epoch = await asyncio.wait_for(takeover_task, timeout=20)
        finally:
            await owner.execute(DROP_SLEEP_ON_RESUME_DDL)
        assert new_epoch == epoch + 1
        assert await _ownership_epoch(owner) == new_epoch
        after = await session_state(owner, session_id)
        assert after["runner"]["runner_state"] == "RESTART_PAUSED"
        assert after["runner"]["pause_reason"] == RestartReason.BACKEND_RESTART.value
        assert after["runner"]["owner_epoch"] == new_epoch
        assert after["runner"]["sim_ms"] == paused_sim
        assert after["event_max"] == before["event_max"] + 2
        assert after == {
            **before,
            "runner": {**before["runner"], **after["runner"]},
            "checkpoint": before["checkpoint"],
            "event_count": before["event_count"] + 2,
            "event_max": before["event_max"] + 2,
        }
        assert_checkpoint_tuple(after, exact_event_cursor=False)
        events = await _events(owner, session_id)
        _assert_contiguous_ids([event["event_id"] for event in events], context="slow resume")
        assert [event["event_type"] for event in events[-2:]] == [
            "SESSION_RESUMED",
            "RESTART_PAUSED",
        ]
        assert events[-2]["sim_ms"] == events[-1]["sim_ms"] == paused_sim
        assert events[-1]["payload"]["reason"] == RestartReason.BACKEND_RESTART.value
        # The old owner is fenced out of the paused session and of a fresh start.
        fresh_id = await _create_case_session(pool, case="healthy")
        guard_rows = await all_session_rows(owner, session_id)
        with pytest.raises(StaleOwner):
            await resume_session_transaction(pool, session_id=session_id, owner_epoch=epoch)
        assert await all_session_rows(owner, session_id) == guard_rows
        with pytest.raises(StaleOwner):
            await start_session_transaction(pool, session_id=fresh_id, owner_epoch=epoch)
        assert (await session_state(owner, fresh_id))["runner"]["runner_state"] == "CREATED"
        with pytest.raises(TickRejected):
            await commit_next_tick(pool, runtime)
        assert await all_session_rows(owner, session_id) == guard_rows
        assert (
            await mark_restart_paused(
                pool,
                session_id=session_id,
                owner_epoch=epoch,
                reason=RestartReason.BACKEND_RESTART,
            )
            is False
        )
        assert await all_session_rows(owner, session_id) == guard_rows
        # The new epoch resumes at the same second and continues the run.
        resumed = await resume_session_transaction(
            pool, session_id=session_id, owner_epoch=new_epoch
        )
        assert resumed.state is RunnerStatus.RUNNING
        events = await _events(owner, session_id)
        assert events[-1]["event_type"] == "SESSION_RESUMED"
        assert events[-1]["sim_ms"] == paused_sim
        loaded = await load_runtime(pool, session_id, expected_epoch=new_epoch)
        assert loaded.runtime is not None
        written = await commit_next_tick(pool, loaded.runtime)
        assert written.finished is False
        assert loaded.runtime.runner.sim_ms == paused_sim + 1000
        assert_checkpoint_tuple(await session_state(owner, session_id))
        fresh = await start_session_transaction(pool, session_id=fresh_id, owner_epoch=new_epoch)
        assert fresh.runtime is not None


def test_takeover_waits_for_a_slow_resume_then_pauses_the_resumed_session(
    runner_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _application_pool(runner_urls) as pool:
            await _slow_resume_then_takeover(pool, runner_urls)

    _run(scenario())


async def _takeover_before_resume(pool: ApplicationPool, urls: DatabaseUrls) -> None:
    async with (
        connected(urls.owner_dsn) as owner,
        connected(urls.admin_dsn) as admin,
        connected(urls.owner_dsn) as gate,
    ):
        epoch = await _ownership_epoch(owner)
        session_id = await _create_case_session(pool, case="healthy")
        runtime = (
            await start_session_transaction(pool, session_id=session_id, owner_epoch=epoch)
        ).runtime
        assert runtime is not None
        for _ in range(3):
            await commit_next_tick(pool, runtime)
        await _pause_via_sql(owner, session_id, "RESTART_PAUSED")
        before = await session_state(owner, session_id)
        before_rows = await all_session_rows(owner, session_id)
        await gate.execute("BEGIN")
        assert await gate.fetchval("SELECT epoch FROM runner.runner_ownership FOR UPDATE") == epoch
        try:
            takeover_task = asyncio.create_task(take_over(pool, RestartReason.BACKEND_RESTART))
            await _wait_for_lock_waiters(admin, at_least=1)
            resume_task = asyncio.create_task(
                resume_session_transaction(pool, session_id=session_id, owner_epoch=epoch)
            )
            await _wait_for_lock_waiters(admin, at_least=2)
            assert not takeover_task.done() and not resume_task.done()
        finally:
            await gate.execute("ROLLBACK")
        new_epoch = await asyncio.wait_for(takeover_task, timeout=20)
        with pytest.raises(StaleOwner):
            await asyncio.wait_for(resume_task, timeout=20)
        assert new_epoch == epoch + 1
        assert await _ownership_epoch(owner) == new_epoch
        # The takeover committed first: it raised the epoch and left the already
        # paused session exactly as it was, and the old resume wrote nothing.
        assert await all_session_rows(owner, session_id) == before_rows
        assert await session_state(owner, session_id) == before
        with pytest.raises(StaleOwner):
            await resume_session_transaction(pool, session_id=session_id, owner_epoch=epoch)
        assert await all_session_rows(owner, session_id) == before_rows
        resumed = await resume_session_transaction(
            pool, session_id=session_id, owner_epoch=new_epoch
        )
        assert resumed.state is RunnerStatus.RUNNING
        after = await session_state(owner, session_id)
        assert after["runner"]["owner_epoch"] == new_epoch
        assert after["runner"]["runner_state"] == "RUNNING"
        assert after["event_max"] == before["event_max"] + 1
        assert (await _events(owner, session_id))[-1]["event_type"] == "SESSION_RESUMED"
        assert_checkpoint_tuple(after, exact_event_cursor=False)
        loaded = await load_runtime(pool, session_id, expected_epoch=new_epoch)
        assert loaded.runtime is not None
        assert (await commit_next_tick(pool, loaded.runtime)).finished is False


def test_a_takeover_that_commits_before_a_resume_refuses_the_old_resume(
    runner_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _application_pool(runner_urls) as pool:
            await _takeover_before_resume(pool, runner_urls)

    _run(scenario())


# --------------------------------------------------------------------------------------
# 4. The old epoch against tick, start and resume; a session paused at the takeover
# --------------------------------------------------------------------------------------


async def _old_epoch_refusals(pool: ApplicationPool, urls: DatabaseUrls) -> None:
    async with connected(urls.owner_dsn) as owner:
        epoch = await _ownership_epoch(owner)
        running_a = await _create_case_session(pool, case="actual_stall")
        running_b = await _create_case_session(pool, case="healthy")
        created = await _create_case_session(pool, case="stale_display")
        paused = await _create_case_session(pool, case="missing_telemetry")
        runtime_a = (
            await start_session_transaction(pool, session_id=running_a, owner_epoch=epoch)
        ).runtime
        runtime_b = (
            await start_session_transaction(pool, session_id=running_b, owner_epoch=epoch)
        ).runtime
        assert runtime_a is not None and runtime_b is not None
        for _ in range(5):
            await commit_next_tick(pool, runtime_a)
            await commit_next_tick(pool, runtime_b)
        await owner.execute(
            "UPDATE runner.runner_states SET runner_state = 'OPERATOR_PAUSED', "
            "pause_reason = 'OPERATOR' WHERE session_id = $1",
            paused,
        )
        before = {
            session_id: await session_state(owner, session_id)
            for session_id in (running_a, running_b, created, paused)
        }
        bystanders = {
            session_id: await all_session_rows(owner, session_id)
            for session_id in (created, paused)
        }
        new_epoch = await take_over(pool, RestartReason.BACKEND_RESTART)
        assert new_epoch == epoch + 1
        # Every RUNNING session got exactly one RESTART_PAUSED event, at its own clock.
        for session_id in (running_a, running_b):
            old = before[session_id]
            after = await session_state(owner, session_id)
            paused_sim = old["runner"]["sim_ms"]
            assert after["runner"]["runner_state"] == "RESTART_PAUSED"
            assert after["runner"]["pause_reason"] == RestartReason.BACKEND_RESTART.value
            assert after["runner"]["owner_epoch"] == new_epoch
            assert after["runner"]["sim_ms"] == paused_sim
            assert after["event_max"] == old["event_max"] + 1
            assert after["event_count"] == old["event_count"] + 1
            assert after["finding_count"] == old["finding_count"]
            assert after["telemetry_count"] == old["telemetry_count"]
            assert after["checkpoint"] == old["checkpoint"]
            assert after["checkpoint"]["last_event_id"] < after["runner"]["last_event_id"]
            assert_checkpoint_tuple(after, exact_event_cursor=False)
            last_event = (await _events(owner, session_id))[-1]
            assert last_event["event_type"] == "RESTART_PAUSED"
            assert last_event["visibility"] == "ADMIN"
            assert last_event["sim_ms"] == paused_sim
            assert last_event["payload"] == {
                "reason": RestartReason.BACKEND_RESTART.value,
                "previous_state": "RUNNING",
            }
            _assert_contiguous_ids(await _event_ids(owner, session_id), context="takeover")
        # A CREATED and an already paused session stayed byte for byte unchanged.
        for session_id in (created, paused):
            assert await all_session_rows(owner, session_id) == bystanders[session_id]
            assert await session_state(owner, session_id) == before[session_id]

        rows_a = await all_session_rows(owner, running_a)
        rows_b = await all_session_rows(owner, running_b)
        with pytest.raises(TickRejected):
            await commit_next_tick(pool, runtime_a)
        assert await all_session_rows(owner, running_a) == rows_a
        with pytest.raises(StaleOwner):
            await start_session_transaction(pool, session_id=created, owner_epoch=epoch)
        assert await all_session_rows(owner, created) == bystanders[created]
        with pytest.raises(StaleOwner):
            await resume_session_transaction(pool, session_id=running_b, owner_epoch=epoch)
        assert await all_session_rows(owner, running_b) == rows_b
        with pytest.raises(StaleOwner):
            await resume_session_transaction(pool, session_id=paused, owner_epoch=epoch)
        assert await all_session_rows(owner, paused) == bystanders[paused]
        assert (
            await mark_restart_paused(
                pool,
                session_id=running_b,
                owner_epoch=epoch,
                reason=RestartReason.BACKEND_RESTART,
            )
            is False
        )
        assert await all_session_rows(owner, running_b) == rows_b

        # The new epoch can start the CREATED session and resume the one it paused.
        started = await start_session_transaction(pool, session_id=created, owner_epoch=new_epoch)
        assert started.runtime is not None
        started_events = await _events(owner, created)
        assert [event["event_type"] for event in started_events[:2]] == [
            "SESSION_CREATED",
            "SESSION_STARTED",
        ]
        assert_checkpoint_tuple(await session_state(owner, created))
        resumed = await resume_session_transaction(
            pool, session_id=running_b, owner_epoch=new_epoch
        )
        assert resumed.state is RunnerStatus.RUNNING
        resumed_events = await _events(owner, running_b)
        assert resumed_events[-1]["event_type"] == "SESSION_RESUMED"
        assert resumed_events[-1]["sim_ms"] == before[running_b]["runner"]["sim_ms"]
        loaded = await load_runtime(pool, running_b, expected_epoch=new_epoch)
        assert loaded.runtime is not None
        assert (await commit_next_tick(pool, loaded.runtime)).finished is False
        assert_checkpoint_tuple(await session_state(owner, running_b))


def test_old_epoch_tick_start_and_resume_change_nothing_after_a_takeover(
    runner_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _application_pool(runner_urls) as pool:
            await _old_epoch_refusals(pool, runner_urls)

    _run(scenario())


# --------------------------------------------------------------------------------------
# 5. Events appended by another writer between two ticks
# --------------------------------------------------------------------------------------


async def _external_events_between_ticks(pool: ApplicationPool, urls: DatabaseUrls) -> None:
    async with connected(urls.owner_dsn) as owner:
        epoch = await _ownership_epoch(owner)
        session_id = await _create_case_session(pool, case="healthy")
        runtime = (
            await start_session_transaction(pool, session_id=session_id, owner_epoch=epoch)
        ).runtime
        assert runtime is not None
        for _ in range(5):
            await commit_next_tick(pool, runtime)
        before = await session_state(owner, session_id)
        last = before["runner"]["last_event_id"]
        sim_ms = before["runner"]["sim_ms"]
        async with pool.begin() as conn:
            record = await append_event(
                conn,
                session_id,
                OwnerChangedPayload(owner_epoch=epoch),
                visibility="ADMIN",
                sim_ms=sim_ms,
            )
        assert record.event_id == last + 1
        after_append = await session_state(owner, session_id)
        expected = json.loads(json.dumps(before))
        expected["runner"]["last_event_id"] = last + 1
        expected["event_count"] = last + 1
        expected["event_max"] = last + 1
        assert after_append == expected
        assert_checkpoint_tuple(after_append, exact_event_cursor=False)
        external = (await _events(owner, session_id, event_type="OWNER_CHANGED"))[0]
        assert external["event_id"] == last + 1
        assert external["sim_ms"] == sim_ms
        assert external["visibility"] == "ADMIN"
        assert external["payload"] == {"owner_epoch": epoch, "previous_epoch": None}

        # The runtime still carries the cursor from before the external event. The tick
        # must take its numbers from the runner row, after the external event.
        written = await commit_next_tick(pool, runtime)
        assert written.finished is False
        after_tick = await session_state(owner, session_id)
        # A tick can emit no event at all (an ordinary heartbeat-free second). Whether
        # it does or not, the cursor it writes starts after the foreign event.
        assert after_tick["runner"]["last_event_id"] == after_tick["event_max"] >= last + 1
        assert after_tick["event_count"] == after_tick["event_max"]
        assert after_tick["checkpoint"]["last_event_id"] == after_tick["event_max"]
        assert_checkpoint_tuple(after_tick)
        events = await _events(owner, session_id)
        _assert_contiguous_ids([event["event_id"] for event in events], context="external event")
        assert events[last]["event_id"] == last + 1
        assert events[last]["event_type"] == "OWNER_CHANGED"
        assert events[last]["payload"] == {"owner_epoch": epoch, "previous_epoch": None}
        # Advance to the next tick that actually emits events; those numbers begin at
        # last + 2 and the foreign event at last + 1 is never overwritten.
        while after_tick["event_max"] == last + 1:
            await commit_next_tick(pool, runtime)
            after_tick = await session_state(owner, session_id)
        assert after_tick["event_count"] > last + 1
        events = await _events(owner, session_id)
        tick_events = events[last + 1 :]
        assert [event["event_id"] for event in tick_events] == list(
            range(last + 2, after_tick["event_max"] + 1)
        )
        assert tick_events and all(event["event_type"] != "OWNER_CHANGED" for event in tick_events)
        assert after_tick["runner"]["sim_ms"] > sim_ms

        # Reading back after the foreign event restores cleanly; more events from a
        # second writer (an admin pause notification and another owner note) are kept.
        loaded = await load_runtime(pool, session_id, expected_epoch=epoch)
        assert loaded.runtime is not None
        runtime = loaded.runtime
        await commit_next_tick(pool, runtime)
        state_before_second = await session_state(owner, session_id)
        second_sim = state_before_second["runner"]["sim_ms"]
        second_last = state_before_second["runner"]["last_event_id"]
        async with pool.begin() as conn:
            pause_record = await append_event(
                conn,
                session_id,
                SessionPausedPayload(reason="OPERATOR"),
                sim_ms=second_sim,
            )
            owner_record = await append_event(
                conn,
                session_id,
                OwnerChangedPayload(owner_epoch=epoch),
                visibility="PRIVATE",
                sim_ms=second_sim,
            )
        assert [pause_record.event_id, owner_record.event_id] == [
            second_last + 1,
            second_last + 2,
        ]
        state_after_second = await session_state(owner, session_id)
        assert state_after_second["checkpoint"] == state_before_second["checkpoint"]
        assert state_after_second["event_max"] == second_last + 2
        loaded = await load_runtime(pool, session_id, expected_epoch=epoch)
        assert loaded.runtime is not None
        runtime = loaded.runtime
        await commit_next_tick(pool, runtime)
        final = await session_state(owner, session_id)
        assert final["runner"]["last_event_id"] == final["event_max"] == final["event_count"]
        assert final["checkpoint"]["last_event_id"] == final["event_max"]
        assert_checkpoint_tuple(final)
        final_events = await _events(owner, session_id)
        _assert_contiguous_ids(
            [event["event_id"] for event in final_events], context="two foreign events"
        )
        kinds = [event["event_type"] for event in final_events]
        assert second_last + 1 in [event["event_id"] for event in final_events]
        assert final_events[second_last]["event_type"] == "SESSION_PAUSED"
        assert final_events[second_last + 1]["event_type"] == "OWNER_CHANGED"
        assert final_events[second_last + 1]["visibility"] == "PRIVATE"
        assert kinds.count("SESSION_PAUSED") == 1
        assert kinds.count("OWNER_CHANGED") == 2


def test_events_appended_by_another_writer_between_ticks_are_kept_and_counted(
    runner_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _application_pool(runner_urls) as pool:
            await _external_events_between_ticks(pool, runner_urls)

    _run(scenario())


# --------------------------------------------------------------------------------------
# 6. Duplicate and late reports at the storage function
# --------------------------------------------------------------------------------------


async def _duplicate_and_late_storage(pool: ApplicationPool, urls: DatabaseUrls) -> None:
    async with connected(urls.owner_dsn) as owner:
        epoch = await _ownership_epoch(owner)
        session_id = await _create_case_session(pool, case="healthy")
        runtime = (
            await start_session_transaction(pool, session_id=session_id, owner_epoch=epoch)
        ).runtime
        assert runtime is not None
        for _ in range(50):
            await commit_next_tick(pool, runtime)
        before = await session_state(owner, session_id)
        assert before["summary"]["duplicate_count"] == 0
        assert before["summary"]["late_count"] == 0
        snapshot = runtime.observations[-1]
        accepted_sequence = runtime.last_accepted_sequence
        accepted_source_sim_ms = runtime.last_accepted_source_sim_ms

        for duplicate_number in (1, 2):
            async with pool.begin() as conn:
                outcome = await store_delivery(
                    conn,
                    session_id,
                    snapshot,
                    last_accepted_sequence=accepted_sequence,
                    last_accepted_source_sim_ms=accepted_source_sim_ms,
                )
            assert outcome == "duplicate"
            state = await session_state(owner, session_id)
            expected = json.loads(json.dumps(before))
            expected["summary"]["duplicate_count"] = duplicate_number
            assert state == expected
            assert state["telemetry_count"] == before["telemetry_count"]
            assert state["event_max"] == before["event_max"]
            assert state["checkpoint"] == before["checkpoint"]

        late_snapshot = snapshot.model_copy(
            update={
                "source_sequence": 999_999,
                "source_sim_ms": 1_000,
                "delivered_sim_ms": before["runner"]["sim_ms"],
            }
        )
        async with pool.begin() as conn:
            outcome = await store_delivery(
                conn,
                session_id,
                late_snapshot,
                last_accepted_sequence=accepted_sequence,
                last_accepted_source_sim_ms=accepted_source_sim_ms,
            )
        assert outcome == "late"
        after_late = await session_state(owner, session_id)
        expected = json.loads(json.dumps(before))
        expected["summary"]["duplicate_count"] = 2
        expected["summary"]["late_count"] = 1
        expected["telemetry_count"] = before["telemetry_count"] + 1
        assert after_late == expected
        assert after_late["event_max"] == before["event_max"]
        assert after_late["finding_count"] == before["finding_count"]
        assert after_late["transition_count"] == before["transition_count"]
        assert after_late["checkpoint"] == before["checkpoint"]
        assert after_late["truth"] == before["truth"]
        assert after_late["runner"] == before["runner"]
        late_rows = await owner.fetch(
            "SELECT source_sequence, source_sim_ms, delivered_sim_ms "
            "FROM observed.telemetry_samples WHERE session_id = $1 AND source_sequence = 999999",
            session_id,
        )
        assert [dict(row) for row in late_rows] == [
            {"source_sequence": 999999, "source_sim_ms": 1000, "delivered_sim_ms": 50000}
        ]
        assert (
            await owner.fetchval(
                "SELECT count(*) FROM observed.telemetry_samples "
                "WHERE session_id = $1 AND source_sequence = $2",
                session_id,
                snapshot.source_sequence,
            )
            == 1
        )

        # The late row did not refresh the diagnosis: the restored runtime starts at
        # the old checkpoint and its next tick is the same tick as a reference run's.
        reference_id = await _create_case_session(pool, case="healthy")
        reference = (
            await start_session_transaction(pool, session_id=reference_id, owner_epoch=epoch)
        ).runtime
        assert reference is not None
        for _ in range(50):
            await commit_next_tick(pool, reference)
        assert await session_state(owner, reference_id) == before
        loaded = await load_runtime(pool, session_id, expected_epoch=epoch)
        assert loaded.runtime is not None
        restored = loaded.runtime
        assert (
            restored.diagnostics.export_memory().model_dump(mode="json")
            == before["checkpoint"]["rule_memory"]
        )
        assert (
            restored.sequencer.export_memory().model_dump(mode="json")
            == before["checkpoint"]["delivery_state"]
        )
        await commit_next_tick(pool, restored)
        await commit_next_tick(pool, reference)
        state_next = await session_state(owner, session_id)
        reference_next = await session_state(owner, reference_id)
        for key in ("runner", "checkpoint", "event_count", "event_max", "finding_count"):
            assert state_next[key] == reference_next[key], key
        assert state_next["summary"] == {
            **reference_next["summary"],
            "duplicate_count": 2,
            "late_count": 1,
        }
        assert state_next["telemetry_count"] == reference_next["telemetry_count"] + 1
        restored_events = (await _events(owner, session_id))[before["event_max"] :]
        reference_events = (await _events(owner, reference_id))[before["event_max"] :]
        assert [
            {key: value for key, value in event.items() if key != "event_id"}
            for event in restored_events
        ] == [
            {key: value for key, value in event.items() if key != "event_id"}
            for event in reference_events
        ]


def test_duplicate_and_late_reports_are_counted_without_refreshing_the_state(
    runner_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _application_pool(runner_urls) as pool:
            await _duplicate_and_late_storage(pool, runner_urls)

    _run(scenario())


# --------------------------------------------------------------------------------------
# 7. The installed version changes only in the tick that commits it
# --------------------------------------------------------------------------------------


async def _installed_version_case(
    pool: ApplicationPool, urls: DatabaseUrls, *, case: str, vehicle_code: str
) -> tuple[str, list[tuple[int, tuple[str, ...]]], int]:
    await writes.create_vehicle(
        pool,
        synthetic_code=vehicle_code,
        profile="synthetic-sedan-lr-v1",
        last_confirmed_version=STARTING_VERSION,
    )
    async with connected(urls.owner_dsn) as owner:
        epoch = await _ownership_epoch(owner)
        session_id = await _create_case_session(pool, case=case, vehicle_code=vehicle_code)
        runtime = (
            await start_session_transaction(pool, session_id=session_id, owner_epoch=epoch)
        ).runtime
        assert runtime is not None
        query = (
            "SELECT t.installed_version, t.internal_outcome, t.failure_reason, "
            "v.last_confirmed_version, s.observed_outcome "
            "FROM private.session_truth AS t "
            "JOIN runner.update_sessions AS u ON u.id = t.session_id "
            "JOIN observed.vehicles AS v ON v.id = u.vehicle_id "
            "JOIN observed.session_summaries AS s ON s.session_id = t.session_id "
            "WHERE t.session_id = $1"
        )
        baseline = tuple(await owner.fetchrow(query, session_id))
        assert baseline == (STARTING_VERSION, "PENDING", None, STARTING_VERSION, "PENDING")
        previous = baseline
        changes: list[tuple[int, tuple[str, ...]]] = []
        while True:
            written = await commit_next_tick(pool, runtime)
            values = tuple(await owner.fetchrow(query, session_id))
            if values != previous:
                changes.append((runtime.runner.sim_ms, values))
                previous = values
            if written.finished:
                break
        terminal_sim = runtime.runner.sim_ms
        state = await session_state(owner, session_id)
        assert_checkpoint_tuple(state)
        assert state["runner"]["runner_state"] == "FINISHED"
        return case, changes, terminal_sim


def test_installed_version_changes_only_in_the_completion_tick(runner_urls: DatabaseUrls) -> None:
    vehicles = {
        "healthy": "SYN-VER-H",
        "missing_telemetry": "SYN-VER-M",
        "actual_stall": "SYN-VER-S",
    }

    async def scenario() -> dict[str, tuple[list[tuple[int, tuple[str, ...]]], int]]:
        async with _application_pool(runner_urls) as pool:
            results = await asyncio.gather(
                *(
                    _installed_version_case(
                        pool, runner_urls, case=case, vehicle_code=vehicles[case]
                    )
                    for case in vehicles
                )
            )
        return {case: (changes, terminal_sim) for case, changes, terminal_sim in results}

    results = _run(scenario())
    healthy_changes, healthy_sim = results["healthy"]
    assert healthy_sim == 1095000
    assert healthy_changes == [
        (1095000, (TARGET_VERSION, "COMPLETED", None, TARGET_VERSION, "COMPLETED"))
    ]
    missing_changes, missing_sim = results["missing_telemetry"]
    assert missing_sim == 1095000
    # The completion is private: the truth moves, the delivered report never arrives,
    # so the vehicle's last confirmed version stays where it was.
    assert missing_changes == [
        (1095000, (TARGET_VERSION, "COMPLETED", None, STARTING_VERSION, "UNCONFIRMED"))
    ]
    stall_changes, stall_sim = results["actual_stall"]
    assert stall_sim == 740000
    assert stall_changes == [
        (740000, (STARTING_VERSION, "FAILED", "TRANSFER_TIMEOUT", STARTING_VERSION, "FAILED"))
    ]
    # No case recorded more than the one change at its terminal tick.
    assert all(len(changes) == 1 for changes, _ in results.values())


# --------------------------------------------------------------------------------------
# 8. A finding that is OPEN across a real takeover keeps the same occurrence
# --------------------------------------------------------------------------------------

# The first finding opens at 555000 ms for stale_display (PROGRESS_REPORTING_MISMATCH,
# recovered at 735000) and at 560000 ms for actual_stall (DOWNLOAD_STALLED, ended
# unresolved at 740000).
OPEN_FINDING_CASES = ("stale_display", "actual_stall")


async def _finding_rows(owner: asyncpg.Connection, session_id: UUID) -> list[dict[str, Any]]:
    rows = await owner.fetch(
        "SELECT id, occurrence_id, code, scope, status, first_seen_sim_ms, detected_sim_ms, "
        "last_seen_sim_ms, resolved_sim_ms, resolution FROM observed.findings "
        "WHERE session_id = $1 ORDER BY occurrence_id",
        session_id,
    )
    return [dict(row) for row in rows]


async def _active_occurrences(
    owner: asyncpg.Connection, session_id: UUID
) -> list[tuple[str, str, int, str]]:
    rows = await owner.fetch(
        "SELECT code, scope, count(*) AS active, min(occurrence_id) AS occurrence_id "
        "FROM observed.findings WHERE session_id = $1 AND status IN ('OPEN', 'SUSPENDED') "
        "GROUP BY code, scope ORDER BY code, scope",
        session_id,
    )
    return [(row["code"], row["scope"], int(row["active"]), row["occurrence_id"]) for row in rows]


async def _occurrence_continuity_case(
    pool: ApplicationPool, urls: DatabaseUrls, case: str, *, vehicle_code: str
) -> tuple[str, str]:
    async with connected(urls.owner_dsn) as owner:
        epoch = await _ownership_epoch(owner)
        target_id = await _create_case_session(pool, case=case, vehicle_code=vehicle_code)
        target = (
            await start_session_transaction(pool, session_id=target_id, owner_epoch=epoch)
        ).runtime
        assert target is not None
        rows: list[dict[str, Any]] = []
        while not rows:
            await commit_next_tick(pool, target)
            rows = await _finding_rows(owner, target_id)
        assert len(rows) == 1
        opening = rows[0]
        assert opening["status"] == "OPEN"
        occurrence_id = str(opening["occurrence_id"])
        finding_row_id = opening["id"]
        code = str(opening["code"])
        scope = str(opening["scope"])
        for _ in range(5):
            await commit_next_tick(pool, target)
        open_sim = target.runner.sim_ms
        rows = await _finding_rows(owner, target_id)
        assert len(rows) == 1 and rows[0]["id"] == finding_row_id
        assert await _active_occurrences(owner, target_id) == [(code, scope, 1, occurrence_id)]

        # A real takeover: the RUNNING session is paused, the finding stays OPEN and
        # is the very same row with the very same occurrence id.
        new_epoch = await take_over(pool, RestartReason.BACKEND_RESTART)
        assert new_epoch == epoch + 1
        paused = await session_state(owner, target_id)
        assert paused["runner"]["runner_state"] == "RESTART_PAUSED"
        assert paused["runner"]["sim_ms"] == open_sim
        assert await _finding_rows(owner, target_id) == rows
        assert await _active_occurrences(owner, target_id) == [(code, scope, 1, occurrence_id)]

        # An uninterrupted reference starts at the new epoch and runs the same seconds.
        reference_id = await _create_case_session(pool, case=case, vehicle_code=vehicle_code)
        reference = (
            await start_session_transaction(pool, session_id=reference_id, owner_epoch=new_epoch)
        ).runtime
        assert reference is not None
        while reference.runner.sim_ms < open_sim:
            await commit_next_tick(pool, reference)
        assert reference.runner.sim_ms == open_sim
        reference_state = await session_state(owner, reference_id)
        assert reference_state["checkpoint"] == paused["checkpoint"]

        # Resume the paused session under the new epoch and read it back.
        resumed = await resume_session_transaction(
            pool, session_id=target_id, owner_epoch=new_epoch
        )
        assert resumed.state is RunnerStatus.RUNNING
        loaded = await load_runtime(pool, target_id, expected_epoch=new_epoch)
        assert loaded.runtime is not None
        target = loaded.runtime
        restored = target.finding_map[occurrence_id]
        assert restored.status is FindingStatus.OPEN
        assert target.diagnostic_events, "restore lost the diagnostic event history"
        assert {
            event.occurrence_id for event in target.diagnostic_events if event.code == code
        } == {occurrence_id}
        assert await _finding_rows(owner, target_id) == rows

        ended_sim: int | None = None
        while True:
            target_written = await commit_next_tick(pool, target)
            reference_written = await commit_next_tick(pool, reference)
            assert target_written.finished == reference_written.finished
            current = await _finding_rows(owner, target_id)
            assert len(current) == 1, "a second finding row appeared after the restore"
            assert current[0]["id"] == finding_row_id
            assert current[0]["occurrence_id"] == occurrence_id
            assert current[0]["code"] == code and current[0]["scope"] == scope
            active = await _active_occurrences(owner, target_id)
            if current[0]["status"] in {"OPEN", "SUSPENDED"}:
                assert active == [(code, scope, 1, occurrence_id)]
            else:
                assert active == []
                if ended_sim is None:
                    ended_sim = target.runner.sim_ms
            if target_written.finished:
                break

        final_rows = await _finding_rows(owner, target_id)
        assert len(final_rows) == 1
        final = final_rows[0]
        assert final["id"] == finding_row_id
        assert final["occurrence_id"] == occurrence_id
        assert await _active_occurrences(owner, target_id) == []
        finding_events = [
            (event["event_type"], event["sim_ms"], event["payload"]["occurrence_id"])
            for event in await _events(owner, target_id)
            if event["event_type"].startswith("FINDING_")
        ]
        if case == "stale_display":
            assert final["status"] == "RESOLVED"
            assert final["resolved_sim_ms"] == 735000
            assert final["resolution"] == "RECOVERED"
            assert ended_sim == 735000
            assert finding_events == [
                ("FINDING_OPENED", 555000, occurrence_id),
                ("FINDING_RECOVERED", 735000, occurrence_id),
            ]
        else:
            assert case == "actual_stall"
            assert final["status"] == "ENDED_UNRESOLVED"
            assert final["resolved_sim_ms"] == 740000
            assert final["resolution"] == "ENDED_UNRESOLVED"
            assert ended_sim == 740000
            assert finding_events == [
                ("FINDING_OPENED", 560000, occurrence_id),
                ("FINDING_ENDED_UNRESOLVED", 740000, occurrence_id),
            ]
        assert (await session_state(owner, target_id))["finding_count"] == 1
        _assert_contiguous_ids(await _event_ids(owner, target_id), context=f"occurrence {case}")
        # The complete final state, with the pause/resume admin pair removed, equals
        # the uninterrupted reference: the restored run continued the same episode.
        assert _without_restart_pair(await semantic_state(owner, target_id)) == (
            await semantic_state(owner, reference_id)
        )
        return case, occurrence_id


def test_a_takeover_while_a_finding_is_open_keeps_the_same_occurrence(
    runner_urls: DatabaseUrls,
) -> None:
    vehicles = {"stale_display": "SYN-OCC-S", "actual_stall": "SYN-OCC-A"}

    async def scenario() -> list[tuple[str, str]]:
        async with _application_pool(runner_urls) as pool:
            for vehicle_code in vehicles.values():
                await writes.create_vehicle(
                    pool,
                    synthetic_code=vehicle_code,
                    profile="synthetic-sedan-lr-v1",
                    last_confirmed_version=STARTING_VERSION,
                )
            # A takeover raises the one ownership epoch, so the two cases run one after
            # the other instead of invalidating each other's owner.
            return [
                await _occurrence_continuity_case(
                    pool, runner_urls, case, vehicle_code=vehicles[case]
                )
                for case in OPEN_FINDING_CASES
            ]

    results = _run(scenario())
    assert [case for case, _ in results] == list(OPEN_FINDING_CASES)
    assert all(occurrence.startswith("occ_") for _, occurrence in results)
    assert len({occurrence for _, occurrence in results}) == 2
