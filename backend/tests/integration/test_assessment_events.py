"""technician reads: ASSESSMENT_CHANGED is written once when the assessment changes.

The event lives in the tick's transaction, after the finding events and before
SESSION_FINISHED; the first one is written by the start transaction. Commands and
restart pauses write none, the event counts in the earlier limit event limit, and the last
stored assessment is remembered across a restart so the next tick does not write a
duplicate.  SESSION_STARTED and SESSION_RESUMED are schema version 2 and name the
running engine; the old version 1 payload stays readable.
"""

from __future__ import annotations

import asyncio
import itertools
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID

import asyncpg
import pytest
from sqlalchemy import text

from ota_sim import ENGINE_VERSION
from ota_sim.api import writes
from ota_sim.persistence.events import AssessmentChangedPayload, RestartReason
from ota_sim.persistence.pools import ApplicationPool
from ota_sim.runner.controls import pause_session_transaction
from ota_sim.runner.limits import Limits
from ota_sim.runner.state import RunnerStatus
from ota_sim.runner.store import (
    StateUnreadable,
    commit_next_tick,
    load_runtime,
    mark_restart_paused,
    resume_session_transaction,
    start_session_transaction,
)

from . import support
from .support import DatabaseUrls, connected

pytestmark = pytest.mark.integration

TARGET_VERSION = "SYN-1.5.0"


@pytest.fixture(scope="module")
def assessment_urls(db_urls: DatabaseUrls, database_ready: DatabaseUrls) -> Any:
    """A database of its own: no API server owns these sessions."""

    database = support.derived_database_name(db_urls, "assessment_events")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        support.bootstrap_session_database(urls)
        yield urls
    finally:
        support.drop_database(db_urls, database)


@pytest.fixture
def assessment_database(assessment_urls: DatabaseUrls) -> DatabaseUrls:
    support.reset_database(assessment_urls)
    return assessment_urls


def _run(value: Any) -> Any:
    return asyncio.run(value)


@asynccontextmanager
async def _application_pool(urls: DatabaseUrls) -> AsyncIterator[ApplicationPool]:
    pool = ApplicationPool(urls.app.render_as_string(hide_password=False))
    try:
        yield pool
    finally:
        await pool.dispose()


async def _ownership_epoch(conn: asyncpg.Connection) -> int:
    return int(await conn.fetchval("SELECT epoch FROM runner.runner_ownership"))


async def _create_session(
    pool: ApplicationPool, *, case: str, speed: int | str = "instant", seed: int = 42
) -> UUID:
    async with pool.connect() as conn:
        vehicle_id = (
            await conn.execute(
                text("SELECT id FROM observed.vehicles WHERE synthetic_code = 'SYN-VEH-001'")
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


async def _events(conn: asyncpg.Connection, session_id: UUID) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        "SELECT event_id, public_id, sim_ms, event_type, visibility, schema_version, payload "
        "FROM runner.session_events WHERE session_id = $1 ORDER BY event_id",
        session_id,
    )
    events = []
    for row in rows:
        event = dict(row)
        event["payload"] = json.loads(event["payload"])
        events.append(event)
    return events


async def _runner_row(conn: asyncpg.Connection, session_id: UUID) -> dict[str, Any]:
    row = await conn.fetchrow(
        "SELECT runner_state, stop_reason, sim_ms, last_event_id, last_public_id "
        "FROM runner.runner_states WHERE session_id = $1",
        session_id,
    )
    assert row is not None
    return dict(row)


def _assessments(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [event for event in events if event["event_type"] == "ASSESSMENT_CHANGED"]


def _body_signature(event: dict[str, Any]) -> str:
    return json.dumps(event["payload"], sort_keys=True, separators=(",", ":"))


async def _start(
    pool: ApplicationPool,
    urls: DatabaseUrls,
    *,
    case: str,
    speed: int | str = "instant",
    limits: Limits | None = None,
) -> tuple[UUID, Any]:
    async with connected(urls.owner_dsn) as owner:
        epoch = await _ownership_epoch(owner)
    session_id = await _create_session(pool, case=case, speed=speed)
    loaded = await start_session_transaction(
        pool, session_id=session_id, owner_epoch=epoch, limits=limits
    )
    assert loaded.runtime is not None
    return session_id, loaded.runtime


async def _run_to_end(
    pool: ApplicationPool,
    urls: DatabaseUrls,
    *,
    case: str,
    reload_after: set[int] | None = None,
    reload_every: int | None = None,
    speed: int | str = "instant",
    limits: Limits | None = None,
) -> UUID:
    """Run one case with the real store; optionally drop the runtime to reload it."""

    session_id, runtime = await _start(pool, urls, case=case, speed=speed, limits=limits)
    ticks = 0
    while True:
        written = await commit_next_tick(pool, runtime, limits=limits)
        ticks += 1
        if written.finished:
            break
        reload_now = (reload_after is not None and runtime.runner.sim_ms in reload_after) or (
            reload_every is not None and ticks % reload_every == 0
        )
        if reload_now:
            loaded = await load_runtime(pool, session_id, expected_epoch=runtime.owner_epoch)
            assert loaded.runtime is not None
            runtime = loaded.runtime
    return session_id


def _comparable(events: list[dict[str, Any]]) -> list[tuple]:
    return [
        (
            event["event_id"],
            event["public_id"],
            event["sim_ms"],
            event["event_type"],
            event["schema_version"],
            _body_signature(event),
        )
        for event in events
    ]


# --------------------------------------------------------------------------------------
# The start transaction and SESSION_STARTED / SESSION_RESUMED schema version 2
# --------------------------------------------------------------------------------------


def test_start_writes_started_v2_and_the_first_assessment_in_the_same_transaction(
    assessment_database: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with (
            _application_pool(assessment_database) as pool,
            connected(assessment_database.owner_dsn) as owner,
        ):
            epoch = await _ownership_epoch(owner)
            session_id = await _create_session(pool, case="healthy", speed=60)
            before = await _events(owner, session_id)
            assert [event["event_type"] for event in before] == ["SESSION_CREATED"]
            assert before[0]["schema_version"] == 1

            loaded = await start_session_transaction(pool, session_id=session_id, owner_epoch=epoch)
            assert loaded.runtime is not None
            events = await _events(owner, session_id)
            assert [event["event_type"] for event in events] == [
                "SESSION_CREATED",
                "SESSION_STARTED",
                "TELEMETRY_RECEIVED",
                "ASSESSMENT_CHANGED",
            ]
            started = events[1]
            assert started["schema_version"] == 2
            assert started["payload"] == {"speed": 60, "engine_version": ENGINE_VERSION}
            assert started["sim_ms"] == 0
            first = events[3]
            assert first["sim_ms"] == 0
            body = AssessmentChangedPayload.model_validate(first["payload"])
            assert body.assessment.value == "UNKNOWN"
            assert body.summary.value == "INSUFFICIENT_EVIDENCE"
            assert loaded.runtime.last_assessment == first["payload"]

            # The public number is the trigger's: private stage changes are skipped.
            assert [event["public_id"] for event in events] == [1, 2, 3, 4]
            state = await _runner_row(owner, session_id)
            assert state["last_public_id"] == 4
            assert state["last_event_id"] == 4

            # The first tick writes its assessment after the stage change and the
            # report it is based on, and names the same engine version only in the
            # start/resume events.
            written = await commit_next_tick(pool, loaded.runtime)
            assert written.finished is False
            after = await _events(owner, session_id)
            tick = after[4:]
            assert [event["event_type"] for event in tick] == [
                "STAGE_CHANGED",
                "TELEMETRY_RECEIVED",
                "ASSESSMENT_CHANGED",
            ]
            assert tick[0]["public_id"] is None
            assert tick[0]["visibility"] == "PRIVATE"
            assert [event["sim_ms"] for event in tick] == [1000, 1000, 1000]
            assert tick[1]["public_id"] == 5
            assert tick[2]["public_id"] == 6
            AssessmentChangedPayload.model_validate(tick[2]["payload"])
            assert _body_signature(tick[2]) != _body_signature(first)

    _run(scenario())


def test_resume_is_v2_and_commands_and_restart_pauses_write_no_assessment(
    assessment_database: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _application_pool(assessment_database) as pool:
            session_id, runtime = await _start(pool, assessment_database, case="healthy")
            epoch = runtime.owner_epoch
            await commit_next_tick(pool, runtime)
            async with connected(assessment_database.owner_dsn) as owner:
                before = await _events(owner, session_id)
                before_count = len(_assessments(before))

                outcome = await pause_session_transaction(
                    pool, session_id=session_id, owner_epoch=epoch
                )
                assert outcome.state.state is RunnerStatus.OPERATOR_PAUSED
                paused = await _events(owner, session_id)
                assert paused[-1]["event_type"] == "SESSION_PAUSED"
                assert paused[-1]["schema_version"] == 1
                assert len(_assessments(paused)) == before_count

                resumed = await resume_session_transaction(
                    pool, session_id=session_id, owner_epoch=epoch
                )
                assert resumed.state is RunnerStatus.RUNNING
                after_resume = await _events(owner, session_id)
                assert after_resume[-1]["event_type"] == "SESSION_RESUMED"
                assert after_resume[-1]["schema_version"] == 2
                assert after_resume[-1]["payload"] == {
                    "speed": "instant",
                    "engine_version": ENGINE_VERSION,
                }
                assert len(_assessments(after_resume)) == before_count

                assert (
                    await mark_restart_paused(
                        pool,
                        session_id=session_id,
                        owner_epoch=epoch,
                        reason=RestartReason.BACKEND_RESTART,
                    )
                    is True
                )
                after_restart = await _events(owner, session_id)
                assert after_restart[-1]["event_type"] == "RESTART_PAUSED"
                assert len(_assessments(after_restart)) == before_count
                # A reload of the paused session writes nothing either.
                loaded = await load_runtime(pool, session_id, expected_epoch=epoch)
                assert loaded.runtime is None

    _run(scenario())


# --------------------------------------------------------------------------------------
# Only a changed body is stored; the order is findings, assessment, SESSION_FINISHED
# --------------------------------------------------------------------------------------


def test_assessment_is_written_only_when_the_body_changes(
    assessment_database: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with (
            _application_pool(assessment_database) as pool,
            connected(assessment_database.owner_dsn) as owner,
        ):
            session_id, runtime = await _start(pool, assessment_database, case="healthy")
            previous = runtime.last_assessment
            assert previous is not None
            unchanged_ticks = 0
            changed_ticks = 0
            for _ in range(15):
                before = await _events(owner, session_id)
                before_assessments = _assessments(before)
                written = await commit_next_tick(pool, runtime)
                current = await _events(owner, session_id)
                current_assessments = _assessments(current)
                if len(current_assessments) == len(before_assessments):
                    # No new event: the body of this tick is the stored one.
                    assert runtime.last_assessment == previous
                    unchanged_ticks += 1
                else:
                    assert len(current_assessments) == len(before_assessments) + 1
                    assert runtime.last_assessment == current_assessments[-1]["payload"]
                    assert _body_signature(current_assessments[-1]) != _body_signature(
                        before_assessments[-1]
                    )
                    previous = runtime.last_assessment
                    changed_ticks += 1
                if written.finished:
                    break
            assert unchanged_ticks > 0, "no tick kept the same assessment"
            assert changed_ticks > 0, "no tick changed the assessment"

    _run(scenario())


def test_terminal_tick_writes_assessment_after_findings_and_before_finished(
    assessment_database: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _application_pool(assessment_database) as pool:
            session_id = await _run_to_end(pool, assessment_database, case="actual_stall")
            async with connected(assessment_database.owner_dsn) as owner:
                events = await _events(owner, session_id)
                types = [event["event_type"] for event in events]
                assert types[-1] == "SESSION_FINISHED"
                assert types[-2] == "ASSESSMENT_CHANGED"
                # Every ASSESSMENT_CHANGED validates against the published body and
                # follows any finding event of its own tick.
                assessments = _assessments(events)
                assert len(assessments) >= 3
                for index, event in enumerate(events):
                    if event["event_type"] != "ASSESSMENT_CHANGED":
                        continue
                    AssessmentChangedPayload.model_validate(event["payload"])
                    later = [
                        other["event_type"]
                        for other in events[index + 1 :]
                        if other["sim_ms"] == event["sim_ms"]
                    ]
                    assert not any(kind.startswith("FINDING_") for kind in later)
                # No two consecutive stored assessments are equal.
                for older, newer in itertools.pairwise(assessments):
                    assert _body_signature(older) != _body_signature(newer)
                final = AssessmentChangedPayload.model_validate(assessments[-1]["payload"])
                assert final.assessment.value == "ABNORMAL"
                assert final.summary.value == "CONFIRMED_FAILURE"
                state = await _runner_row(owner, session_id)
                assert state["runner_state"] == "FINISHED"

    _run(scenario())


# --------------------------------------------------------------------------------------
# Restart: the last assessment comes back from the event log, no duplicate is written
# --------------------------------------------------------------------------------------


def test_restart_does_not_duplicate_the_assessment_and_matches_the_uninterrupted_run(
    assessment_database: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _application_pool(assessment_database) as pool:
            reference_id = await _run_to_end(pool, assessment_database, case="actual_stall")
            target_id = await _run_to_end(
                pool,
                assessment_database,
                case="actual_stall",
                reload_after={5000, 10000, 15000, 25000, 40000, 45000, 70000, 200000},
                reload_every=75,
            )
            async with connected(assessment_database.owner_dsn) as owner:
                reference = await _events(owner, reference_id)
                target = await _events(owner, target_id)
                assert _comparable(target) == _comparable(reference)
                assert _assessments(target) and _assessments(reference)
                reference_state = await _runner_row(owner, reference_id)
                target_state = await _runner_row(owner, target_id)
                assert target_state["last_public_id"] == reference_state["last_public_id"]
                assert target_state["last_event_id"] == reference_state["last_event_id"]

    _run(scenario())


def test_load_runtime_restores_the_last_assessment_and_refuses_bad_public_numbering(
    assessment_database: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _application_pool(assessment_database) as pool:
            session_id, runtime = await _start(pool, assessment_database, case="healthy")
            await commit_next_tick(pool, runtime)
            epoch = runtime.owner_epoch
            async with connected(assessment_database.owner_dsn) as owner:
                stored = _assessments(await _events(owner, session_id))[-1]["payload"]
            loaded = await load_runtime(pool, session_id, expected_epoch=epoch)
            assert loaded.runtime is not None
            assert loaded.runtime.last_assessment == stored

            async with connected(assessment_database.owner_dsn) as owner:
                original = int(
                    await owner.fetchval(
                        "SELECT last_public_id FROM runner.runner_states WHERE session_id = $1",
                        session_id,
                    )
                )
                await owner.execute(
                    "UPDATE runner.runner_states SET last_public_id = $2 WHERE session_id = $1",
                    session_id,
                    original + 1,
                )
                with pytest.raises(StateUnreadable, match="public event numbers"):
                    await load_runtime(pool, session_id, expected_epoch=epoch)
                await owner.execute(
                    "UPDATE runner.runner_states SET last_public_id = $2 WHERE session_id = $1",
                    session_id,
                    original,
                )
                # Swap two public numbers: the count still fits, the order does not.
                await owner.execute(
                    "UPDATE runner.session_events SET public_id = public_id + 100 "
                    "WHERE session_id = $1 AND public_id IN (1, 2)",
                    session_id,
                )
                await owner.execute(
                    "UPDATE runner.session_events SET public_id = CASE public_id "
                    "WHEN 101 THEN 2 WHEN 102 THEN 1 END "
                    "WHERE session_id = $1 AND public_id IN (101, 102)",
                    session_id,
                )
                with pytest.raises(StateUnreadable, match="internal order"):
                    await load_runtime(pool, session_id, expected_epoch=epoch)

    _run(scenario())


# --------------------------------------------------------------------------------------
# The event limit of earlier limit counts ASSESSMENT_CHANGED
# --------------------------------------------------------------------------------------


def test_the_assessment_event_counts_in_the_event_limit(
    assessment_database: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with _application_pool(assessment_database) as pool:
            # 1 + 1 (started) + 2 (report, assessment) = 4: the start reaches N-1.
            async with connected(assessment_database.owner_dsn) as owner:
                epoch = await _ownership_epoch(owner)
            session_id = await _create_session(pool, case="healthy")
            first_start = await start_session_transaction(
                pool,
                session_id=session_id,
                owner_epoch=epoch,
                limits=Limits(max_event_rows=5),
            )
            assert first_start.runtime is None
            async with connected(assessment_database.owner_dsn) as owner:
                events = await _events(owner, session_id)
                assert [event["event_type"] for event in events] == [
                    "SESSION_CREATED",
                    "SESSION_STARTED",
                    "TELEMETRY_RECEIVED",
                    "ASSESSMENT_CHANGED",
                    "RESOURCE_LIMIT",
                ]
                state = await _runner_row(owner, session_id)
                assert state["runner_state"] == "FINISHED"
                assert state["stop_reason"] == "RESOURCE_LIMIT"
                assert state["last_public_id"] == 5
                assert [event["public_id"] for event in events] == [1, 2, 3, 4, 5]

            # start writes 4; one tick adds a private stage change, a report and the
            # assessment (7), leaving only the reserved row: RESOURCE_LIMIT at 8.
            second_id, second = await _start(
                pool,
                assessment_database,
                case="healthy",
                limits=Limits(max_event_rows=8),
            )
            written = await commit_next_tick(pool, second, limits=Limits(max_event_rows=8))
            assert written.finished is True
            async with connected(assessment_database.owner_dsn) as owner:
                second_events = await _events(owner, second_id)
                assert [event["event_type"] for event in second_events] == [
                    "SESSION_CREATED",
                    "SESSION_STARTED",
                    "TELEMETRY_RECEIVED",
                    "ASSESSMENT_CHANGED",
                    "STAGE_CHANGED",
                    "TELEMETRY_RECEIVED",
                    "ASSESSMENT_CHANGED",
                    "RESOURCE_LIMIT",
                ]
                state = await _runner_row(owner, second_id)
                assert state["runner_state"] == "FINISHED"
                assert state["stop_reason"] == "RESOURCE_LIMIT"
                assert state["last_event_id"] == 8
                assert state["last_public_id"] == 7

    _run(scenario())
