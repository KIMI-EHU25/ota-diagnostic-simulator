"""technician reads: the public event number, the allowlist and the corrected technician views.

Revision 0004 gives ``runner.session_events`` a ``public_id`` that a BEFORE INSERT
trigger numbers from ``runner.runner_states.last_public_id``.  The writer never sets
it.  The allowlist ``runner.is_public_event`` is the only public rule, and
``runner.public_payload`` filters what a technician may see of a payload.  A database
of the v0.2.0-beta.1 schema (revision 0003) is upgraded in one transaction: old rows
keep every old value while the public numbers appear in the order of the internal
event ids; a failure at the end leaves nothing.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import asyncpg
import pytest
from sqlalchemy import text

from ota_sim.api import writes
from ota_sim.diagnostics.contracts import DiagnosticEventType, FindingEvidence, FindingStatus
from ota_sim.persistence.events import (
    AssessmentChangedPayload,
    EventType,
    EventVisibility,
    FindingOpenedPayload,
    OwnerChangedPayload,
    SessionPausedPayload,
    StageChangedPayload,
    TelemetryReceivedPayload,
    append_event,
)
from ota_sim.persistence.pools import ApplicationPool

from . import support
from .support import DatabaseUrls, connected
from .test_events import _assessment_body

pytestmark = pytest.mark.integration

ALEMBIC_HEAD = "0005_comparisons"

# The public rule of CONTRACTS 2: OBSERVED diagnosis/telemetry and ADMIN lifecycle.
OBSERVED_PUBLIC = {
    "TELEMETRY_RECEIVED",
    "FINDING_OPENED",
    "FINDING_SUSPENDED",
    "FINDING_RESUMED",
    "FINDING_RECOVERED",
    "FINDING_ENDED_UNRESOLVED",
    "ASSESSMENT_CHANGED",
}
ADMIN_PUBLIC = {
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
# What runner.public_payload keeps, per public event type (sql/0004).
PUBLIC_FIELDS: dict[str, tuple[str, ...]] = {
    "SESSION_CREATED": ("vehicle_id", "starting_version", "target_version"),
    "SESSION_STARTED": ("speed", "engine_version"),
    "SESSION_RESUMED": ("speed", "engine_version"),
    "SESSION_PAUSED": ("reason",),
    "SPEED_CHANGED": ("old_speed", "new_speed"),
    "RESTART_PAUSED": ("reason", "previous_state"),
    "SESSION_FINISHED": ("observed_outcome",),
    "SESSION_CANCELLED": (),
    "RESOURCE_LIMIT": ("resource", "limit", "observed_outcome"),
    "TELEMETRY_RECEIVED": (
        "source_sequence",
        "source_sim_ms",
        "delivered_sim_ms",
        "reported_stage",
        "heartbeat",
        "terminal_report",
    ),
    "ASSESSMENT_CHANGED": (
        "summary",
        "summary_detail",
        "summary_evidence_grade",
        "assessment",
        "checks",
        "suspended",
    ),
    **{
        kind: ("code", "occurrence_id", "status_after", "evidence")
        for kind in (
            "FINDING_OPENED",
            "FINDING_SUSPENDED",
            "FINDING_RESUMED",
            "FINDING_RECOVERED",
            "FINDING_ENDED_UNRESOLVED",
        )
    },
}


@pytest.fixture(scope="module")
def numbering_urls(db_urls: DatabaseUrls, database_ready: DatabaseUrls) -> Iterator[DatabaseUrls]:
    """A database of its own so no API server owns these sessions."""

    database = support.derived_database_name(db_urls, "public_numbering")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        support.bootstrap_session_database(urls)
        yield urls
    finally:
        support.drop_database(db_urls, database)


@pytest.fixture
def numbering_database(numbering_urls: DatabaseUrls) -> DatabaseUrls:
    support.reset_database(numbering_urls)
    return numbering_urls


def _run(value: Any) -> Any:
    return asyncio.run(value)


@asynccontextmanager
async def _application_pool(urls: DatabaseUrls) -> AsyncIterator[ApplicationPool]:
    pool = ApplicationPool(urls.app.render_as_string(hide_password=False))
    try:
        yield pool
    finally:
        await pool.dispose()


async def _create_session(pool: ApplicationPool) -> UUID:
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
    return await writes.create_session(
        pool,
        vehicle_id=vehicle_id,
        scenario_id=scenario_id,
        target_version="SYN-1.5.0",
        seed=42,
        speed=60,
    )


async def _raw_events(owner: asyncpg.Connection, session_id: UUID) -> list[dict[str, Any]]:
    rows = await owner.fetch(
        "SELECT event_id, public_id, sim_ms, event_type, visibility, schema_version, "
        "payload, recorded_at FROM runner.session_events "
        "WHERE session_id = $1 ORDER BY event_id",
        session_id,
    )
    events = []
    for row in rows:
        event = dict(row)
        event["payload"] = json.loads(event["payload"])
        events.append(event)
    return events


def _finding_payload(status: str, phase: str, sim_ms: int) -> dict[str, Any]:
    return {
        "code": "DOWNLOAD_STALLED",
        "occurrence_id": "occ-1",
        "status_after": status,
        "evidence": {
            "phase": phase,
            "sim_ms": sim_ms,
            "sample_refs": [1],
            "compared_values": {"gap": 3},
            "threshold": "t",
        },
    }


# --------------------------------------------------------------------------------------
# The allowlist, the payload filter and the trigger
# --------------------------------------------------------------------------------------


def test_allowlist_is_the_only_public_rule(db_urls: DatabaseUrls) -> None:
    async def scenario() -> None:
        async with connected(db_urls.owner_dsn) as owner:
            for event_type in EventType:
                for visibility in EventVisibility:
                    value = await owner.fetchval(
                        "SELECT runner.is_public_event($1, $2)",
                        event_type.value,
                        visibility.value,
                    )
                    expected = (
                        visibility is EventVisibility.OBSERVED
                        and event_type.value in OBSERVED_PUBLIC
                    ) or (visibility is EventVisibility.ADMIN and event_type.value in ADMIN_PUBLIC)
                    assert value is expected, (event_type.value, visibility.value, value)
        assert len(OBSERVED_PUBLIC | ADMIN_PUBLIC) == 16
        assert len(OBSERVED_PUBLIC | ADMIN_PUBLIC) == len(EventType) - 2
        assert {"STAGE_CHANGED", "OWNER_CHANGED"} == set(EventType.__members__) - (
            OBSERVED_PUBLIC | ADMIN_PUBLIC
        )

    _run(scenario())


def test_public_payload_keeps_only_the_listed_fields_of_every_public_type(
    db_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with connected(db_urls.owner_dsn) as owner:
            for event_type, allowed in PUBLIC_FIELDS.items():
                payload = {key: f"value-{key}" for key in allowed}
                payload["secret_field"] = "must not be shown"
                filtered = await owner.fetchval(
                    "SELECT runner.public_payload($1, $2::jsonb)::text",
                    event_type,
                    json.dumps(payload),
                )
                assert json.loads(filtered) == {key: f"value-{key}" for key in allowed}, event_type

    _run(scenario())


def test_trigger_numbers_public_rows_and_public_payload_filters_the_view(
    numbering_database: DatabaseUrls,
) -> None:
    urls = numbering_database

    async def scenario() -> None:
        async with _application_pool(urls) as pool:
            session_id = await _create_session(pool)
            async with connected(urls.owner_dsn) as owner:
                only = await _raw_events(owner, session_id)
                assert [event["event_type"] for event in only] == ["SESSION_CREATED"]
                assert only[0]["public_id"] == 1

                async with pool.begin() as conn:
                    telemetry = await append_event(
                        conn,
                        session_id,
                        TelemetryReceivedPayload(
                            source_sequence=1,
                            source_sim_ms=0,
                            delivered_sim_ms=0,
                            reported_stage="DOWNLOADING",
                            heartbeat=True,
                            terminal_report=False,
                        ),
                        sim_ms=0,
                    )
                    private_stage = await append_event(
                        conn,
                        session_id,
                        StageChangedPayload(from_stage="IDLE", to_stage="UPDATE_AVAILABLE"),
                        visibility="PRIVATE",
                        sim_ms=1000,
                    )
                    observed_stage = await append_event(
                        conn,
                        session_id,
                        StageChangedPayload(from_stage="UPDATE_AVAILABLE", to_stage="PRECHECK"),
                        visibility="OBSERVED",
                        sim_ms=2000,
                    )
                    admin_owner = await append_event(
                        conn,
                        session_id,
                        OwnerChangedPayload(owner_epoch=2, previous_epoch=1),
                        visibility="ADMIN",
                        sim_ms=3000,
                    )
                    private_owner = await append_event(
                        conn,
                        session_id,
                        OwnerChangedPayload(owner_epoch=3, previous_epoch=2),
                        visibility="PRIVATE",
                        sim_ms=4000,
                    )
                    paused = await append_event(
                        conn,
                        session_id,
                        SessionPausedPayload(reason="OPERATOR"),
                        sim_ms=5000,
                    )
                    changed = await append_event(
                        conn,
                        session_id,
                        AssessmentChangedPayload.model_validate(_assessment_body()),
                        sim_ms=6000,
                    )
                    opened = await append_event(
                        conn,
                        session_id,
                        FindingOpenedPayload(
                            code="DOWNLOAD_STALLED",
                            occurrence_id="occ-1",
                            status_after=FindingStatus.OPEN,
                            evidence=FindingEvidence(
                                phase=DiagnosticEventType.FINDING_OPENED,
                                sim_ms=7000,
                                sample_refs=(1,),
                                compared_values={"gap": 3},
                                threshold="t",
                            ),
                        ),
                        sim_ms=7000,
                    )

                records = [
                    telemetry,
                    private_stage,
                    observed_stage,
                    admin_owner,
                    private_owner,
                    paused,
                    changed,
                    opened,
                ]
                # The internal number is unchanged; the trigger returned the public one.
                assert [record.event_id for record in records] == list(range(2, 10))
                assert [record.public_id for record in records] == [
                    2,
                    None,
                    None,
                    None,
                    None,
                    3,
                    4,
                    5,
                ]
                events = await _raw_events(owner, session_id)
                assert [event["public_id"] for event in events] == [
                    1,
                    2,
                    None,
                    None,
                    None,
                    None,
                    3,
                    4,
                    5,
                ]
                state = await owner.fetchrow(
                    "SELECT last_event_id, last_public_id FROM runner.runner_states "
                    "WHERE session_id = $1",
                    session_id,
                )
                assert state["last_event_id"] == 9
                assert state["last_public_id"] == 5

                # An explicit public_id in a raw INSERT cannot choose a number: the
                # trigger overwrites it for a public row and clears it for a private one.
                await owner.execute(
                    "INSERT INTO runner.session_events "
                    "(session_id, event_id, public_id, sim_ms, event_type, visibility, "
                    "schema_version, payload) VALUES ($1, 10, 99, 8000, 'SESSION_CANCELLED', "
                    "'ADMIN', 1, '{\"secret_field\": \"raw\"}'::jsonb)",
                    session_id,
                )
                await owner.execute(
                    "INSERT INTO runner.session_events "
                    "(session_id, event_id, public_id, sim_ms, event_type, visibility, "
                    "schema_version, payload) VALUES ($1, 11, 77, 9000, 'STAGE_CHANGED', "
                    '\'OBSERVED\', 1, \'{"from_stage": "IDLE", "to_stage": "PRECHECK"}\'::jsonb)',
                    session_id,
                )
                await owner.execute(
                    "INSERT INTO runner.session_events "
                    "(session_id, event_id, sim_ms, event_type, visibility, "
                    "schema_version, payload) VALUES ($1, 12, 10000, 'SESSION_FINISHED', "
                    '\'ADMIN\', 1, \'{"observed_outcome": "COMPLETED", '
                    '"secret_field": "raw"}\'::jsonb)',
                    session_id,
                )
                raw = await _raw_events(owner, session_id)
                assert [event["public_id"] for event in raw[-3:]] == [6, None, 7]
                assert raw[-1]["payload"]["secret_field"] == "raw"
                state = await owner.fetchrow(
                    "SELECT last_public_id FROM runner.runner_states WHERE session_id = $1",
                    session_id,
                )
                assert state["last_public_id"] == 7

            async with connected(urls.technician_dsn) as technician:
                visible = await technician.fetch(
                    "SELECT event_id, event_type, payload, schema_version "
                    "FROM technician.session_events WHERE session_id = $1 ORDER BY event_id",
                    session_id,
                )
                shown = [dict(row) for row in visible]
                assert [row["event_id"] for row in shown] == [1, 2, 3, 4, 5, 6, 7]
                assert [row["event_type"] for row in shown] == [
                    "SESSION_CREATED",
                    "TELEMETRY_RECEIVED",
                    "SESSION_PAUSED",
                    "ASSESSMENT_CHANGED",
                    "FINDING_OPENED",
                    "SESSION_CANCELLED",
                    "SESSION_FINISHED",
                ]
                assert json.loads(shown[5]["payload"]) == {}
                assert json.loads(shown[6]["payload"]) == {"observed_outcome": "COMPLETED"}
                assert json.loads(shown[4]["payload"])["occurrence_id"] == "occ-1"
                session_view = await technician.fetchrow(
                    "SELECT last_event_id, synthetic_code, vehicle_profile "
                    "FROM technician.sessions WHERE id = $1",
                    session_id,
                )
                observed_vehicle = await technician.fetchrow(
                    "SELECT synthetic_code, profile FROM technician.vehicles "
                    "WHERE id = (SELECT vehicle_id FROM technician.sessions WHERE id = $1)",
                    session_id,
                )
                assert session_view["last_event_id"] == 7
                assert session_view["synthetic_code"] == observed_vehicle["synthetic_code"]
                assert session_view["vehicle_profile"] == observed_vehicle["profile"]

    _run(scenario())


def test_check_constraint_and_unique_index_refuse_inconsistent_public_rows(
    numbering_database: DatabaseUrls,
) -> None:
    urls = numbering_database

    async def scenario() -> None:
        async with _application_pool(urls) as pool:
            session_id = await _create_session(pool)
            async with pool.begin() as conn:
                await append_event(
                    conn,
                    session_id,
                    TelemetryReceivedPayload(
                        source_sequence=1,
                        source_sim_ms=0,
                        delivered_sim_ms=0,
                        reported_stage="DOWNLOADING",
                        heartbeat=True,
                        terminal_report=False,
                    ),
                    sim_ms=0,
                )
                await append_event(
                    conn,
                    session_id,
                    StageChangedPayload(from_stage="IDLE", to_stage="UPDATE_AVAILABLE"),
                    visibility="PRIVATE",
                    sim_ms=1000,
                )
            async with connected(urls.owner_dsn) as owner:
                with pytest.raises(asyncpg.CheckViolationError):
                    async with owner.transaction():
                        await owner.execute(
                            "UPDATE runner.session_events SET public_id = NULL "
                            "WHERE session_id = $1 AND event_type = 'SESSION_CREATED'",
                            session_id,
                        )
                with pytest.raises(asyncpg.CheckViolationError):
                    async with owner.transaction():
                        await owner.execute(
                            "UPDATE runner.session_events SET public_id = 3 "
                            "WHERE session_id = $1 AND event_type = 'STAGE_CHANGED'",
                            session_id,
                        )
                with pytest.raises(asyncpg.UniqueViolationError):
                    async with owner.transaction():
                        await owner.execute(
                            "UPDATE runner.session_events SET public_id = 1 "
                            "WHERE session_id = $1 AND event_type = 'TELEMETRY_RECEIVED'",
                            session_id,
                        )
                # The failed statements changed nothing.
                rows = await owner.fetch(
                    "SELECT event_id, public_id FROM runner.session_events "
                    "WHERE session_id = $1 ORDER BY event_id",
                    session_id,
                )
                assert [(row["event_id"], row["public_id"]) for row in rows] == [
                    (1, 1),
                    (2, 2),
                    (3, None),
                ]

    _run(scenario())


# --------------------------------------------------------------------------------------
# 0004 on a v0.2.0-beta.1 (revision 0003) database
# --------------------------------------------------------------------------------------

_OLD_EVENT_COLUMNS = (
    "event_id, sim_ms, event_type, visibility, schema_version, payload, recorded_at"
)
_OLD_RUNNER_COLUMNS = (
    "runner_state, pause_reason, stop_reason, speed, sim_ms, last_event_id, owner_epoch, "
    "started_at, finished_at"
)


def _migrate_to(revision: str, urls: DatabaseUrls) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", revision],
        cwd=support.REPO_ROOT,
        env=support.manage_env(urls),
        capture_output=True,
        text=True,
        timeout=180,
    )


async def _insert_beta1_history(urls: DatabaseUrls) -> dict[str, Any]:
    """Sessions and events as v0.2.0-beta.1 (revision 0003) stored them."""

    async with connected(urls.owner_dsn) as owner:
        vehicle_id = await owner.fetchval(
            "SELECT id FROM observed.vehicles WHERE synthetic_code = 'SYN-VEH-001'"
        )
        policy_hash = await owner.fetchval(
            "SELECT hash FROM observed.diagnostic_policies WHERE version = '1.1.0'"
        )
        scenario_id = await owner.fetchval(
            "SELECT id FROM private.scenario_presets WHERE slug = 'healthy'"
        )
        created = datetime(2026, 12, 20, 8, 0, tzinfo=UTC)
        telemetry = {
            "source_sequence": 1,
            "source_sim_ms": 0,
            "delivered_sim_ms": 0,
            "reported_stage": "DOWNLOADING",
            "heartbeat": True,
            "terminal_report": False,
        }
        session_created = {
            "vehicle_id": str(vehicle_id),
            "starting_version": "SYN-1.4.0",
            "target_version": "SYN-1.5.0",
        }

        specs: list[dict[str, Any]] = [
            {
                "label": "created",
                "runner_state": "CREATED",
                "pause_reason": None,
                "stop_reason": None,
                "sim_ms": 0,
                "owner_epoch": 0,
                "started_at": None,
                "finished_at": None,
                "outcome": "PENDING",
                "events": [
                    (0, "SESSION_CREATED", "ADMIN", 1, session_created),
                ],
            },
            {
                "label": "interrupted",
                "runner_state": "RESTART_PAUSED",
                "pause_reason": "BACKEND_RESTART",
                "stop_reason": None,
                "sim_ms": 30000,
                "owner_epoch": 2,
                "started_at": created,
                "finished_at": None,
                "outcome": "PENDING",
                "events": [
                    (0, "SESSION_CREATED", "ADMIN", 1, session_created),
                    # An extra old field is preserved in the row and hidden by the view.
                    (0, "SESSION_STARTED", "ADMIN", 1, {"speed": 60, "old_extra": "kept"}),
                    (
                        1000,
                        "STAGE_CHANGED",
                        "PRIVATE",
                        1,
                        {"from_stage": "IDLE", "to_stage": "UPDATE_AVAILABLE"},
                    ),
                    (1000, "TELEMETRY_RECEIVED", "OBSERVED", 1, telemetry),
                    (
                        20000,
                        "FINDING_OPENED",
                        "OBSERVED",
                        1,
                        _finding_payload("OPEN", "FINDING_OPENED", 20000),
                    ),
                    (20000, "OWNER_CHANGED", "ADMIN", 1, {"owner_epoch": 2, "previous_epoch": 1}),
                    (25000, "SESSION_PAUSED", "ADMIN", 1, {"reason": "OPERATOR"}),
                    (
                        30000,
                        "RESTART_PAUSED",
                        "ADMIN",
                        1,
                        {"reason": "BACKEND_RESTART", "previous_state": "RUNNING"},
                    ),
                ],
            },
            {
                "label": "finished",
                "runner_state": "FINISHED",
                "pause_reason": None,
                "stop_reason": "COMPLETED",
                "sim_ms": 70000,
                "owner_epoch": 2,
                "started_at": created,
                "finished_at": created,
                "outcome": "COMPLETED",
                "events": [
                    (0, "SESSION_CREATED", "ADMIN", 1, session_created),
                    (0, "SESSION_STARTED", "ADMIN", 1, {"speed": 30}),
                    (1000, "TELEMETRY_RECEIVED", "OBSERVED", 1, telemetry),
                    (
                        20000,
                        "FINDING_OPENED",
                        "OBSERVED",
                        1,
                        _finding_payload("OPEN", "FINDING_OPENED", 20000),
                    ),
                    (
                        30000,
                        "FINDING_SUSPENDED",
                        "OBSERVED",
                        1,
                        _finding_payload("SUSPENDED", "FINDING_SUSPENDED", 30000),
                    ),
                    (
                        40000,
                        "FINDING_RESUMED",
                        "OBSERVED",
                        1,
                        _finding_payload("OPEN", "FINDING_RESUMED", 40000),
                    ),
                    (
                        50000,
                        "FINDING_RECOVERED",
                        "OBSERVED",
                        1,
                        _finding_payload("RESOLVED", "FINDING_RECOVERED", 50000),
                    ),
                    (60000, "SPEED_CHANGED", "ADMIN", 1, {"old_speed": 30, "new_speed": 60}),
                    (
                        70000,
                        "SESSION_FINISHED",
                        "ADMIN",
                        1,
                        {"observed_outcome": "COMPLETED"},
                    ),
                ],
            },
        ]

        history: dict[str, Any] = {"sessions": {}}
        for spec in specs:
            session_id = uuid.uuid4()
            await owner.execute(
                "INSERT INTO runner.update_sessions "
                "(id, vehicle_id, starting_version, target_version, policy_hash, engine_version) "
                "VALUES ($1, $2, 'SYN-1.4.0', 'SYN-1.5.0', $3, '0.2.0')",
                session_id,
                vehicle_id,
                policy_hash,
            )
            await owner.execute(
                "INSERT INTO runner.runner_states "
                "(session_id, runner_state, pause_reason, stop_reason, speed, sim_ms, "
                "last_event_id, owner_epoch, started_at, finished_at) "
                "VALUES ($1, $2, $3, $4, '60', $5, $6, $7, $8, $9)",
                session_id,
                spec["runner_state"],
                spec["pause_reason"],
                spec["stop_reason"],
                spec["sim_ms"],
                len(spec["events"]),
                spec["owner_epoch"],
                spec["started_at"],
                spec["finished_at"],
            )
            await owner.execute(
                "INSERT INTO observed.session_summaries "
                "(session_id, observed_outcome, duplicate_count, late_count) "
                "VALUES ($1, $2, 0, 0)",
                session_id,
                spec["outcome"],
            )
            await owner.execute(
                "INSERT INTO private.simulation_configs "
                "(session_id, scenario_preset_id, seed, config, config_schema_version) "
                "VALUES ($1, $2, 42, '{}', 1)",
                session_id,
                scenario_id,
            )
            await owner.execute(
                "INSERT INTO private.session_truth "
                "(session_id, internal_outcome, installed_version) "
                "VALUES ($1, 'PENDING', 'SYN-1.4.0')",
                session_id,
            )
            expected_public: list[int | None] = []
            public_next = 0
            for event_id, (sim_ms, event_type, visibility, version, payload) in enumerate(
                spec["events"], start=1
            ):
                await owner.execute(
                    "INSERT INTO runner.session_events "
                    "(session_id, event_id, sim_ms, event_type, visibility, "
                    "schema_version, payload) "
                    "VALUES ($1, $2, $3, $4, $5, $6, $7::jsonb)",
                    session_id,
                    event_id,
                    sim_ms,
                    event_type,
                    visibility,
                    version,
                    json.dumps(payload),
                )
                public = (visibility == "OBSERVED" and event_type in OBSERVED_PUBLIC) or (
                    visibility == "ADMIN" and event_type in ADMIN_PUBLIC
                )
                if public:
                    public_next += 1
                    expected_public.append(public_next)
                else:
                    expected_public.append(None)
            history["sessions"][spec["label"]] = {
                "id": session_id,
                "expected_public": expected_public,
                "event_types": [event[1] for event in spec["events"]],
                "last_public_id": public_next,
            }
        return history


def _prepare_beta1_database(db_urls: DatabaseUrls, purpose: str) -> DatabaseUrls:
    database = support.derived_database_name(db_urls, purpose)
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    assert support.run_manage("bootstrap", urls).returncode == 0
    migrated = _migrate_to("0003_runner_recovery", urls)
    assert migrated.returncode == 0, migrated.stderr[-1000:]
    seeded = support.run_manage("seed", urls)
    assert seeded.returncode == 0, seeded.stderr[-1000:]
    return urls


def test_0004_backfills_a_beta1_database_in_internal_order_and_preserves_old_rows(
    db_urls: DatabaseUrls,
) -> None:
    urls = _prepare_beta1_database(db_urls, "public_numbering_backfill")
    try:
        history = _run(_insert_beta1_history(urls))

        async def old_state() -> dict[str, Any]:
            async with connected(urls.owner_dsn) as owner:
                sessions: dict[str, Any] = {}
                for label, info in history["sessions"].items():
                    events = await owner.fetch(
                        f"SELECT {_OLD_EVENT_COLUMNS} FROM runner.session_events "
                        "WHERE session_id = $1 ORDER BY event_id",
                        info["id"],
                    )
                    runner = await owner.fetchrow(
                        f"SELECT {_OLD_RUNNER_COLUMNS} FROM runner.runner_states "
                        "WHERE session_id = $1",
                        info["id"],
                    )
                    sessions[label] = {
                        "events": [dict(row) for row in events],
                        "runner": dict(runner),
                    }
                return sessions

        before_sessions = _run(old_state())
        before_tables = support.snapshot_database(urls)

        migrated = support.run_manage("migrate", urls)
        assert migrated.returncode == 0, (migrated.stdout + migrated.stderr)[-1500:]
        assert f"head {ALEMBIC_HEAD}" in migrated.stdout

        after_sessions = _run(old_state())
        assert after_sessions == before_sessions, "an old event or runner value changed"

        after_tables = support.snapshot_database(urls)
        changed = {"runner.session_events", "runner.runner_states"}
        for name, digest in before_tables.items():
            if name in changed:
                continue
            assert after_tables[name] == digest, f"{name} changed during the backfill"
        assert "runner.comparisons" in after_tables

        async def read_numbering() -> dict[str, Any]:
            async with connected(urls.owner_dsn) as owner:
                out: dict[str, Any] = {}
                for label, info in history["sessions"].items():
                    rows = await owner.fetch(
                        "SELECT event_id, public_id, event_type, visibility "
                        "FROM runner.session_events WHERE session_id = $1 ORDER BY event_id",
                        info["id"],
                    )
                    last_public_id = await owner.fetchval(
                        "SELECT last_public_id FROM runner.runner_states WHERE session_id = $1",
                        info["id"],
                    )
                    out[label] = {
                        "public_ids": [row["public_id"] for row in rows],
                        "last_public_id": int(last_public_id),
                    }
                return out

        numbering = _run(read_numbering())
        for label, info in history["sessions"].items():
            assert numbering[label]["public_ids"] == info["expected_public"], label
            assert numbering[label]["last_public_id"] == info["last_public_id"], label
            assert [public for public in info["expected_public"] if public is not None] == list(
                range(1, info["last_public_id"] + 1)
            )

        async def read_technician() -> dict[str, Any]:
            async with connected(urls.technician_dsn) as technician:
                out: dict[str, Any] = {}
                for label, info in history["sessions"].items():
                    visible = await technician.fetch(
                        "SELECT event_id, event_type, payload FROM technician.session_events "
                        "WHERE session_id = $1 ORDER BY event_id",
                        info["id"],
                    )
                    session = await technician.fetchrow(
                        "SELECT last_event_id, synthetic_code, vehicle_profile "
                        "FROM technician.sessions WHERE id = $1",
                        info["id"],
                    )
                    out[label] = {
                        "event_ids": [row["event_id"] for row in visible],
                        "event_types": [row["event_type"] for row in visible],
                        "payloads": [json.loads(row["payload"]) for row in visible],
                        "last_event_id": int(session["last_event_id"]),
                        "synthetic_code": session["synthetic_code"],
                        "vehicle_profile": session["vehicle_profile"],
                    }
                vehicle = await technician.fetchrow(
                    "SELECT synthetic_code, profile FROM technician.vehicles "
                    "WHERE synthetic_code = 'SYN-VEH-001'"
                )
                return {"sessions": out, "vehicle": dict(vehicle)}

        technician = _run(read_technician())
        for label, info in history["sessions"].items():
            visible = technician["sessions"][label]
            assert visible["event_ids"] == list(range(1, info["last_public_id"] + 1)), label
            assert visible["last_event_id"] == info["last_public_id"], label
            assert visible["synthetic_code"] == technician["vehicle"]["synthetic_code"]
            assert visible["vehicle_profile"] == technician["vehicle"]["profile"]
        interrupted = technician["sessions"]["interrupted"]
        assert interrupted["event_types"] == [
            "SESSION_CREATED",
            "SESSION_STARTED",
            "TELEMETRY_RECEIVED",
            "FINDING_OPENED",
            "SESSION_PAUSED",
            "RESTART_PAUSED",
        ]
        # The old row keeps its extra field; the view lets only the listed fields through.
        assert interrupted["payloads"][1] == {"speed": 60}
    finally:
        support.drop_database(db_urls, urls.database)


def test_0004_failure_near_the_end_rolls_back_the_whole_migration(
    db_urls: DatabaseUrls,
) -> None:
    urls = _prepare_beta1_database(db_urls, "public_numbering_rollback")
    try:
        history = _run(_insert_beta1_history(urls))

        async def add_blocker() -> None:
            async with connected(urls.owner_dsn) as owner:
                # A conflicting constraint makes 0004 fail after the backfill UPDATEs.
                await owner.execute(
                    "ALTER TABLE runner.session_events ADD CONSTRAINT "
                    "session_events_public_id_check CHECK (true)"
                )

        _run(add_blocker())
        before = support.snapshot_database(urls, include_alembic=True)

        failed = support.run_manage("migrate", urls)
        assert failed.returncode != 0
        assert "Traceback" not in (failed.stdout + failed.stderr)
        assert support.snapshot_database(urls, include_alembic=True) == before

        async def leftovers() -> dict[str, Any]:
            async with connected(urls.owner_dsn) as owner:
                return {
                    "public_column": await owner.fetchval(
                        "SELECT count(*) FROM information_schema.columns "
                        "WHERE table_schema = 'runner' AND table_name = 'session_events' "
                        "AND column_name = 'public_id'"
                    ),
                    "last_public_column": await owner.fetchval(
                        "SELECT count(*) FROM information_schema.columns "
                        "WHERE table_schema = 'runner' AND table_name = 'runner_states' "
                        "AND column_name = 'last_public_id'"
                    ),
                    "allowlist": await owner.fetchval(
                        "SELECT to_regprocedure('runner.is_public_event(text,text)')"
                    ),
                    "trigger": await owner.fetchval(
                        "SELECT count(*) FROM pg_trigger WHERE tgname = 'session_events_public_id'"
                    ),
                    "version": await owner.fetchval(
                        "SELECT version_num FROM runner.alembic_version"
                    ),
                }

        state = _run(leftovers())
        assert state == {
            "public_column": 0,
            "last_public_column": 0,
            "allowlist": None,
            "trigger": 0,
            "version": "0003_runner_recovery",
        }

        async def drop_blocker() -> None:
            async with connected(urls.owner_dsn) as owner:
                await owner.execute(
                    "ALTER TABLE runner.session_events DROP CONSTRAINT "
                    "session_events_public_id_check"
                )

        _run(drop_blocker())
        migrated = support.run_manage("migrate", urls)
        assert migrated.returncode == 0, (migrated.stdout + migrated.stderr)[-1500:]
        assert f"head {ALEMBIC_HEAD}" in migrated.stdout

        async def numbered() -> list[tuple[int, int | None]]:
            async with connected(urls.owner_dsn) as owner:
                rows = await owner.fetch(
                    "SELECT event_id, public_id FROM runner.session_events "
                    "WHERE session_id = $1 ORDER BY event_id",
                    history["sessions"]["interrupted"]["id"],
                )
                return [(int(row["event_id"]), row["public_id"]) for row in rows]

        assert _run(numbered()) == [
            (1, 1),
            (2, 2),
            (3, None),
            (4, 3),
            (5, 4),
            (6, None),
            (7, 5),
            (8, 6),
        ]
    finally:
        support.drop_database(db_urls, urls.database)
