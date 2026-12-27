"""Typed event payload registry and the append_event writer against PostgreSQL.

The registry must give every one of the 18 database event types exactly one
``extra=forbid`` payload model for schema version 1; SESSION_STARTED and
SESSION_RESUMED also have version 2 with the running engine version.  ``append_event``
validates the payload, assigns the next monotonic internal event id, advances the
runner state cursor and never commits the caller's transaction.  The public number is
the BEFORE INSERT trigger's business and is not part of the append request.
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid

import pytest
from pydantic import ValidationError
from sqlalchemy import text

from . import support
from .support import DatabaseUrls, connected

pytestmark = pytest.mark.integration


def _run(coroutine):
    return asyncio.run(coroutine)


def _finding_evidence(phase, *, threshold: str = "threshold"):
    from ota_sim.diagnostics.contracts import FindingEvidence

    return FindingEvidence(
        phase=phase,
        sim_ms=10,
        sample_refs=(1,),
        compared_values={"gap": 3},
        threshold=threshold,
    )


def _assessment_body() -> dict:
    """A valid present assessment (the OTHER_STAGE situation at VERIFYING)."""

    def check(code: str, result: str, reason_code: str, reason: str) -> dict:
        return {
            "code": code,
            "result": result,
            "reason_code": reason_code,
            "reason": reason,
            "window_start_sim_ms": None,
            "required_ms": None,
            "occurrence_id": None,
        }

    return {
        "summary": "NORMAL_OPERATION",
        "summary_detail": (
            "Fresh evidence is sufficient and no supported abnormal observation is active."
        ),
        "summary_evidence_grade": "STRONG",
        "assessment": "UNKNOWN",
        "checks": [
            check("TELEMETRY_STALE", "PASSED", "CONDITION_FALSE", "Reports arrive in time."),
            check(
                "EXCESSIVE_RETRIES", "PASSED", "CONDITION_FALSE", "At most five retries in 600 s."
            ),
            check(
                "DOWNLOAD_STALLED",
                "NOT_APPLICABLE",
                "OTHER_STAGE",
                "This check belongs to the download, not to VERIFYING.",
            ),
            check(
                "NETWORK_THROUGHPUT_LOW",
                "NOT_APPLICABLE",
                "OTHER_STAGE",
                "This check belongs to the download, not to VERIFYING.",
            ),
            check(
                "PROGRESS_REPORTING_MISMATCH",
                "NOT_APPLICABLE",
                "OTHER_STAGE",
                "This check belongs to the download, not to VERIFYING.",
            ),
            check("COVERAGE", "NO_MONITOR", "STAGE_WITHOUT_RULE", "No rule watches the stage."),
        ],
        "suspended": [],
    }


def _valid_payloads(vehicle_id: uuid.UUID) -> dict:
    """One valid registered payload instance for every EventType."""

    from ota_sim.diagnostics.contracts import DiagnosticEventType, FindingStatus
    from ota_sim.observation.contracts import OtaStage
    from ota_sim.persistence.events import (
        AssessmentChangedPayload,
        EventType,
        FindingEndedUnresolvedPayload,
        FindingOpenedPayload,
        FindingRecoveredPayload,
        FindingResumedPayload,
        FindingSuspendedPayload,
        OwnerChangedPayload,
        ResourceLimitPayload,
        RestartPausedPayload,
        SessionCancelledPayload,
        SessionCreatedPayload,
        SessionFinishedPayload,
        SessionPausedPayload,
        SessionResumedPayload,
        SessionStartedPayload,
        SpeedChangedPayload,
        StageChangedPayload,
        TelemetryReceivedPayload,
    )

    def finding_payload(payload_class, status, phase):
        return payload_class(
            code="DOWNLOAD_STALLED",
            occurrence_id="occurrence-1",
            status_after=status,
            evidence=_finding_evidence(phase),
        )

    payloads = {
        EventType.SESSION_CREATED: SessionCreatedPayload(
            vehicle_id=vehicle_id,
            starting_version="SYN-1.4.0",
            target_version="SYN-1.5.0",
        ),
        EventType.SESSION_STARTED: SessionStartedPayload(speed=5),
        EventType.SESSION_PAUSED: SessionPausedPayload(reason="operator"),
        EventType.SESSION_RESUMED: SessionResumedPayload(speed=1),
        EventType.SESSION_FINISHED: SessionFinishedPayload(observed_outcome="COMPLETED"),
        EventType.SESSION_CANCELLED: SessionCancelledPayload(),
        EventType.RESTART_PAUSED: RestartPausedPayload(reason="BACKEND_RESTART"),
        EventType.SPEED_CHANGED: SpeedChangedPayload(old_speed=1, new_speed=5),
        EventType.RESOURCE_LIMIT: ResourceLimitPayload(resource="event_rows", limit=100),
        EventType.OWNER_CHANGED: OwnerChangedPayload(owner_epoch=2, previous_epoch=1),
        EventType.TELEMETRY_RECEIVED: TelemetryReceivedPayload(
            source_sequence=1,
            source_sim_ms=0,
            delivered_sim_ms=0,
            reported_stage=OtaStage.DOWNLOADING,
            heartbeat=True,
            terminal_report=False,
        ),
        EventType.STAGE_CHANGED: StageChangedPayload(
            from_stage=OtaStage.IDLE, to_stage=OtaStage.UPDATE_AVAILABLE
        ),
        EventType.FINDING_OPENED: finding_payload(
            FindingOpenedPayload, FindingStatus.OPEN, DiagnosticEventType.FINDING_OPENED
        ),
        EventType.FINDING_SUSPENDED: finding_payload(
            FindingSuspendedPayload,
            FindingStatus.SUSPENDED,
            DiagnosticEventType.FINDING_SUSPENDED,
        ),
        EventType.FINDING_RESUMED: finding_payload(
            FindingResumedPayload, FindingStatus.OPEN, DiagnosticEventType.FINDING_RESUMED
        ),
        EventType.FINDING_RECOVERED: finding_payload(
            FindingRecoveredPayload,
            FindingStatus.RESOLVED,
            DiagnosticEventType.FINDING_RECOVERED,
        ),
        EventType.FINDING_ENDED_UNRESOLVED: finding_payload(
            FindingEndedUnresolvedPayload,
            FindingStatus.ENDED_UNRESOLVED,
            DiagnosticEventType.FINDING_ENDED_UNRESOLVED,
        ),
        EventType.ASSESSMENT_CHANGED: AssessmentChangedPayload.model_validate(_assessment_body()),
    }
    assert set(payloads) == set(EventType)
    return payloads


@pytest.fixture
def created_session(api_client) -> dict:
    vehicle = support.create_vehicle(api_client, code=f"SYN-EVENTS-{uuid.uuid4().hex[:8].upper()}")
    scenario_id = support.scenario_id_by_slug(api_client, "healthy")
    return support.create_session(api_client, vehicle["id"], scenario_id)


def _app_pool(urls: DatabaseUrls):
    from ota_sim.persistence.pools import ApplicationPool

    return ApplicationPool(urls.raw_env()["OTA_DATABASE_URL"])


async def _stored_events(urls: DatabaseUrls, session_id: uuid.UUID):
    async with connected(urls.owner_dsn) as connection:
        rows = await connection.fetch(
            "SELECT event_id, sim_ms, event_type, visibility, schema_version, "
            "payload::text AS payload FROM runner.session_events "
            "WHERE session_id = $1 ORDER BY event_id",
            session_id,
        )
        last_event_id = await connection.fetchval(
            "SELECT last_event_id FROM runner.runner_states WHERE session_id = $1",
            session_id,
        )
    return [dict(row) for row in rows], int(last_event_id)


async def _expect_rejected(pool, call, expected: type[BaseException]) -> None:
    try:
        async with pool.begin() as connection:
            await call(connection)
    except expected:
        return
    raise AssertionError(f"append_event did not raise {expected.__name__}")


def test_registry_has_one_forbid_payload_model_per_event_type_and_covers_dat02_kinds(
    db_urls: DatabaseUrls,
) -> None:
    from ota_sim.persistence.events import (
        EVENT_SPECS,
        EventPayload,
        EventType,
        EventVisibility,
        event_spec,
        payload_model_for,
    )

    expected = {event_type.value for event_type in EventType}
    assert len(EventType) == 18

    async def database_event_types() -> set[str]:
        async with connected(db_urls.owner_dsn) as connection:
            definition = await connection.fetchval(
                "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                "WHERE conrelid = 'runner.session_events'::regclass "
                "AND conname = 'session_events_event_type_check'"
            )
        return set(re.findall(r"'([A-Z_]+)'::text", definition or ""))

    assert _run(database_event_types()) == expected

    # One registered model for every (EventType, schema_version=1), plus version 2 of
    # the two lifecycle events that now carry the running engine version.
    expected_specs = {(event_type, 1) for event_type in EventType}
    expected_specs |= {
        (EventType.SESSION_STARTED, 2),
        (EventType.SESSION_RESUMED, 2),
    }
    assert set(EVENT_SPECS) == expected_specs
    assert len(EVENT_SPECS) == 20
    assert {spec.schema_version for spec in EVENT_SPECS.values()} == {1, 2}

    models = []
    for event_type in EventType:
        spec = event_spec(event_type, 1)
        assert spec.event_type is event_type
        assert spec.schema_version == 1
        assert issubclass(spec.payload_model, EventPayload)
        assert spec.payload_model.EVENT_TYPE is event_type
        assert spec.payload_model.SCHEMA_VERSION == 1
        assert spec.payload_model.model_config.get("extra") == "forbid"
        if EventVisibility.PRIVATE in spec.allowed_visibility:
            assert spec.default_visibility is None, event_type
        else:
            assert spec.default_visibility in spec.allowed_visibility
        assert payload_model_for(event_type) is spec.payload_model
        assert payload_model_for(event_type, 1) is spec.payload_model
        models.append(spec.payload_model)
    assert len(set(models)) == 18

    for event_type in (EventType.SESSION_STARTED, EventType.SESSION_RESUMED):
        spec = event_spec(event_type, 2)
        assert spec.event_type is event_type
        assert spec.schema_version == 2
        assert spec.payload_model.EVENT_TYPE is event_type
        assert spec.payload_model.SCHEMA_VERSION == 2
        assert spec.payload_model.model_config.get("extra") == "forbid"
        assert spec.default_visibility is EventVisibility.ADMIN
        assert "engine_version" in spec.payload_model.model_fields

    # DAT-02 kinds are all represented by at least one event type.
    kinds = {
        "lifecycle": {
            "SESSION_CREATED",
            "SESSION_STARTED",
            "SESSION_PAUSED",
            "SESSION_RESUMED",
            "SESSION_FINISHED",
            "SESSION_CANCELLED",
        },
        "speed": {"SPEED_CHANGED"},
        "telemetry": {"TELEMETRY_RECEIVED"},
        "transition": {"STAGE_CHANGED"},
        "diagnosis": {"FINDING_OPENED", "FINDING_SUSPENDED", "FINDING_RESUMED"},
        "resolution": {"FINDING_RECOVERED", "FINDING_ENDED_UNRESOLVED"},
        "assessment": {"ASSESSMENT_CHANGED"},
        "restart": {"RESTART_PAUSED"},
        "administration": {"OWNER_CHANGED", "RESOURCE_LIMIT"},
    }
    assert set().union(*kinds.values()) == expected
    for kind, names in kinds.items():
        assert names <= expected, (kind, names - expected)

    # Unknown event types and versions are refused by the registry itself.
    from ota_sim.persistence.events import EventVersionMismatch

    for call in (
        lambda: event_spec("NOT_A_TYPE"),
        lambda: event_spec("SESSION_CREATED", 2),
        lambda: event_spec("SESSION_CREATED", 0),
        lambda: payload_model_for("STAGE_CHANGED", 2),
        lambda: event_spec("SESSION_STARTED", 3),
    ):
        with pytest.raises(EventVersionMismatch):
            call()


def test_every_registered_payload_model_validates_a_sample_and_forbids_extra_fields() -> None:
    from ota_sim.persistence.events import EventType, payload_model_for

    samples = _valid_payloads(uuid.uuid4())
    assert set(samples) == set(EventType)
    for event_type, sample in samples.items():
        model = payload_model_for(event_type)
        assert isinstance(sample, model)
        dumped = sample.model_dump(mode="json")
        assert model.model_validate(dumped) == sample
        with pytest.raises(ValidationError):
            model.model_validate({**dumped, "unexpected_extra": "value"})


def test_started_and_resumed_v2_require_engine_version_and_v1_stays_readable() -> None:
    from ota_sim.persistence.events import (
        EventType,
        SessionResumedPayload,
        SessionResumedPayloadV2,
        SessionStartedPayload,
        SessionStartedPayloadV2,
        payload_model_for,
    )

    for version1, version2, event_type in (
        (SessionStartedPayload, SessionStartedPayloadV2, EventType.SESSION_STARTED),
        (SessionResumedPayload, SessionResumedPayloadV2, EventType.SESSION_RESUMED),
    ):
        old = version1(speed=60)
        assert old.model_dump(mode="json") == {"speed": 60}
        assert payload_model_for(event_type) is version1
        assert payload_model_for(event_type, 1) is version1
        assert payload_model_for(event_type, 2) is version2
        new = version2(speed="instant", engine_version="0.2.0")
        assert new.model_dump(mode="json") == {
            "speed": "instant",
            "engine_version": "0.2.0",
        }
        assert version2.model_validate(new.model_dump(mode="json")) == new
        with pytest.raises(ValidationError):
            version2(speed=60)
        with pytest.raises(ValidationError):
            version2(speed=60, engine_version="")
        with pytest.raises(ValidationError):
            version2(speed=60, engine_version="not a version")
        with pytest.raises(ValidationError):
            version2(speed=60, engine_version="0.2.0", extra="x")


def test_append_event_stores_a_v2_started_payload_and_the_trigger_numbers_it(
    created_session: dict, db_urls: DatabaseUrls
) -> None:
    from ota_sim.persistence.events import SessionStartedPayloadV2, append_event

    session_id = uuid.UUID(created_session["id"])
    pool = _app_pool(db_urls)

    async def scenario():
        try:
            async with pool.begin() as connection:
                record = await append_event(
                    connection,
                    session_id,
                    SessionStartedPayloadV2(speed=5, engine_version="0.2.0"),
                    sim_ms=0,
                )
            stored, last_event_id = await _stored_events(db_urls, session_id)
            return record, stored, last_event_id
        finally:
            await pool.dispose()

    record, stored, last_event_id = _run(scenario())
    assert record.event_id == 2
    assert record.public_id == 2
    assert record.schema_version == 2
    assert stored[1]["schema_version"] == 2
    assert json.loads(stored[1]["payload"]) == {"speed": 5, "engine_version": "0.2.0"}
    assert last_event_id == 2


FINDING_CASES = [
    (
        "FindingOpenedPayload",
        "OPEN",
        "FINDING_OPENED",
        "opened",
    ),
    (
        "FindingSuspendedPayload",
        "SUSPENDED",
        "FINDING_SUSPENDED",
        "suspended",
    ),
    (
        "FindingResumedPayload",
        "OPEN",
        "FINDING_RESUMED",
        "resumed",
    ),
    (
        "FindingRecoveredPayload",
        "RESOLVED",
        "FINDING_RECOVERED",
        "recovered",
    ),
    (
        "FindingEndedUnresolvedPayload",
        "ENDED_UNRESOLVED",
        "FINDING_ENDED_UNRESOLVED",
        "ended_unresolved",
    ),
]


@pytest.mark.parametrize(
    ("class_name", "expected_status", "expected_phase", "case_id"),
    FINDING_CASES,
    ids=[case[3] for case in FINDING_CASES],
)
def test_finding_payload_rejects_a_mismatched_status_or_phase(
    class_name: str, expected_status: str, expected_phase: str, case_id: str
) -> None:
    from ota_sim.diagnostics.contracts import DiagnosticEventType, FindingStatus
    from ota_sim.persistence import events as event_module

    payload_class = getattr(event_module, class_name)
    expected_status_value = FindingStatus(expected_status)
    expected_phase_value = DiagnosticEventType(expected_phase)
    assert payload_class.EXPECTED_STATUS is expected_status_value
    assert payload_class.EXPECTED_PHASE is expected_phase_value

    valid = payload_class(
        code="DOWNLOAD_STALLED",
        occurrence_id="occ-1",
        status_after=expected_status_value,
        evidence=_finding_evidence(expected_phase_value),
    )
    assert valid.status_after is expected_status_value
    assert valid.evidence.phase is expected_phase_value

    wrong_status = (
        FindingStatus.SUSPENDED
        if expected_status_value is FindingStatus.OPEN
        else FindingStatus.OPEN
    )
    with pytest.raises(ValidationError, match="status_after does not match"):
        payload_class(
            code="DOWNLOAD_STALLED",
            occurrence_id="occ-1",
            status_after=wrong_status,
            evidence=_finding_evidence(expected_phase_value),
        )

    wrong_phase = (
        DiagnosticEventType.FINDING_SUSPENDED
        if expected_phase_value is not DiagnosticEventType.FINDING_SUSPENDED
        else DiagnosticEventType.FINDING_OPENED
    )
    with pytest.raises(ValidationError, match=r"evidence\.phase does not match"):
        payload_class(
            code="DOWNLOAD_STALLED",
            occurrence_id="occ-1",
            status_after=expected_status_value,
            evidence=_finding_evidence(wrong_phase),
        )


def test_append_event_assigns_monotonic_ids_updates_cursor_and_preserves_sim_ms(
    created_session: dict, db_urls: DatabaseUrls
) -> None:
    from ota_sim.persistence.events import (
        EventType,
        EventVisibility,
        SessionStartedPayload,
        StageChangedPayload,
        append_event,
    )

    session_id = uuid.UUID(created_session["id"])
    pool = _app_pool(db_urls)

    async def scenario():
        try:
            async with pool.begin() as connection:
                first = await append_event(
                    connection, session_id, SessionStartedPayload(speed=5), sim_ms=1234
                )
                after_first = await connection.scalar(
                    text(
                        "SELECT last_event_id FROM runner.runner_states "
                        "WHERE session_id = :session_id"
                    ),
                    {"session_id": session_id},
                )
                second = await append_event(
                    connection,
                    session_id,
                    StageChangedPayload(from_stage="IDLE", to_stage="UPDATE_AVAILABLE"),
                    visibility="PRIVATE",
                    sim_ms=5678,
                )
                after_second = await connection.scalar(
                    text(
                        "SELECT last_event_id FROM runner.runner_states "
                        "WHERE session_id = :session_id"
                    ),
                    {"session_id": session_id},
                )
            stored, last_event_id = await _stored_events(db_urls, session_id)
            return first, second, after_first, after_second, stored, last_event_id
        finally:
            await pool.dispose()

    first, second, after_first, after_second, stored, last_event_id = _run(scenario())
    assert first.event_id == 2
    assert second.event_id == 3
    assert after_first == 2 and after_second == 3
    assert first.sim_ms == 1234 and second.sim_ms == 5678
    assert first.event_type is EventType.SESSION_STARTED
    assert second.event_type is EventType.STAGE_CHANGED
    assert first.visibility is EventVisibility.ADMIN
    assert second.visibility is EventVisibility.PRIVATE
    assert first.schema_version == second.schema_version == 1
    assert first.session_id == session_id and second.session_id == session_id
    assert first.recorded_at.tzinfo is not None
    assert first.payload == {"speed": 5}
    assert second.payload == {"from_stage": "IDLE", "to_stage": "UPDATE_AVAILABLE"}

    assert [row["event_id"] for row in stored] == [1, 2, 3]
    assert [(row["event_type"], row["visibility"], row["sim_ms"]) for row in stored] == [
        ("SESSION_CREATED", "ADMIN", 0),
        ("SESSION_STARTED", "ADMIN", 1234),
        ("STAGE_CHANGED", "PRIVATE", 5678),
    ]
    assert [row["schema_version"] for row in stored] == [1, 1, 1]
    assert json.loads(stored[1]["payload"]) == {"speed": 5}
    assert json.loads(stored[2]["payload"]) == {
        "from_stage": "IDLE",
        "to_stage": "UPDATE_AVAILABLE",
    }
    assert last_event_id == 3


def test_append_event_never_commits_the_callers_transaction(
    created_session: dict, db_urls: DatabaseUrls
) -> None:
    from ota_sim.persistence.events import SessionPausedPayload, append_event

    session_id = uuid.UUID(created_session["id"])
    pool = _app_pool(db_urls)

    class _Rollback(Exception):
        pass

    async def scenario():
        try:
            inside_event_id = None
            inside_last_event_id = None
            record = None
            try:
                async with pool.begin() as connection:
                    record = await append_event(
                        connection,
                        session_id,
                        SessionPausedPayload(reason="operator"),
                        sim_ms=42,
                    )
                    inside_event_id = record.event_id
                    inside_last_event_id = await connection.scalar(
                        text(
                            "SELECT last_event_id FROM runner.runner_states "
                            "WHERE session_id = :session_id"
                        ),
                        {"session_id": session_id},
                    )
                    raise _Rollback
            except _Rollback:
                pass
            stored, last_event_id = await _stored_events(db_urls, session_id)
            return record, inside_event_id, inside_last_event_id, stored, last_event_id
        finally:
            await pool.dispose()

    record, inside_event_id, inside_last_event_id, stored, last_event_id = _run(scenario())
    assert record is not None
    assert record.event_id == 2
    assert inside_event_id == 2
    assert inside_last_event_id == 2
    assert [row["event_id"] for row in stored] == [1]
    assert [row["event_type"] for row in stored] == ["SESSION_CREATED"]
    assert last_event_id == 1


def test_append_event_rejects_mismatches_unknown_types_visibility_and_extra_fields(
    created_session: dict, db_urls: DatabaseUrls
) -> None:
    from ota_sim.persistence.events import (
        EventPayloadMismatch,
        EventType,
        EventVersionMismatch,
        EventVisibilityMismatch,
        EventWriteError,
        SessionCreatedPayload,
        SessionStartedPayload,
        TelemetryReceivedPayload,
        append_event,
    )

    session_id = uuid.UUID(created_session["id"])
    vehicle_id = uuid.UUID(created_session["vehicle_id"])
    pool = _app_pool(db_urls)
    created_payload = SessionCreatedPayload(
        vehicle_id=vehicle_id,
        starting_version="SYN-1.4.0",
        target_version="SYN-1.5.0",
    )
    telemetry_payload = TelemetryReceivedPayload(
        source_sequence=1,
        source_sim_ms=0,
        delivered_sim_ms=0,
        reported_stage="DOWNLOADING",
        heartbeat=True,
        terminal_report=False,
    )
    finding_evidence = {
        "phase": "FINDING_OPENED",
        "sim_ms": 10,
        "sample_refs": [1],
        "compared_values": {},
        "threshold": "t",
    }
    wrong_phase_evidence = {**finding_evidence, "phase": "FINDING_SUSPENDED"}

    cases = [
        (
            "mismatched payload model vs event_type",
            lambda connection: append_event(
                connection,
                session_id,
                SessionStartedPayload(speed=5),
                event_type=EventType.SESSION_PAUSED,
            ),
            EventPayloadMismatch,
        ),
        (
            "payload model with wrong schema_version",
            lambda connection: append_event(
                connection, session_id, SessionStartedPayload(speed=5), schema_version=2
            ),
            EventVersionMismatch,
        ),
        (
            "mapping without event_type",
            lambda connection: append_event(connection, session_id, {"speed": 5}),
            EventPayloadMismatch,
        ),
        (
            "mapping with unknown event type",
            lambda connection: append_event(
                connection, session_id, {"speed": 5}, event_type="NOT_A_TYPE"
            ),
            EventVersionMismatch,
        ),
        (
            "mapping with unknown schema version",
            lambda connection: append_event(
                connection,
                session_id,
                {"speed": 5},
                event_type="SESSION_STARTED",
                schema_version=3,
            ),
            EventVersionMismatch,
        ),
        (
            "SESSION_CREATED cannot be OBSERVED",
            lambda connection: append_event(
                connection, session_id, created_payload, visibility="OBSERVED"
            ),
            EventVisibilityMismatch,
        ),
        (
            "TELEMETRY_RECEIVED cannot be ADMIN",
            lambda connection: append_event(
                connection, session_id, telemetry_payload, visibility="ADMIN"
            ),
            EventVisibilityMismatch,
        ),
        (
            "unknown visibility",
            lambda connection: append_event(
                connection, session_id, SessionStartedPayload(speed=5), visibility="OTHER"
            ),
            EventVisibilityMismatch,
        ),
        (
            "extra payload field in a mapping",
            lambda connection: append_event(
                connection,
                session_id,
                {"speed": 5, "extra": "value"},
                event_type="SESSION_STARTED",
            ),
            ValidationError,
        ),
        (
            "extra payload field on a model",
            lambda connection: append_event(
                connection,
                session_id,
                {"owner_epoch": 2, "previous_epoch": 1, "extra": "value"},
                event_type="OWNER_CHANGED",
            ),
            ValidationError,
        ),
        (
            "finding mapping with mismatched status_after",
            lambda connection: append_event(
                connection,
                session_id,
                {
                    "code": "DOWNLOAD_STALLED",
                    "occurrence_id": "occ-1",
                    "status_after": "SUSPENDED",
                    "evidence": finding_evidence,
                },
                event_type="FINDING_OPENED",
            ),
            ValidationError,
        ),
        (
            "finding mapping with mismatched evidence phase",
            lambda connection: append_event(
                connection,
                session_id,
                {
                    "code": "DOWNLOAD_STALLED",
                    "occurrence_id": "occ-1",
                    "status_after": "OPEN",
                    "evidence": wrong_phase_evidence,
                },
                event_type="FINDING_OPENED",
            ),
            ValidationError,
        ),
        (
            "negative sim_ms",
            lambda connection: append_event(
                connection, session_id, SessionStartedPayload(speed=5), sim_ms=-1
            ),
            EventWriteError,
        ),
        (
            "boolean sim_ms",
            lambda connection: append_event(
                connection, session_id, SessionStartedPayload(speed=5), sim_ms=True
            ),
            EventWriteError,
        ),
        (
            "session_id must be a UUID",
            lambda connection: append_event(
                connection, "not-a-uuid", SessionStartedPayload(speed=5)
            ),
            EventWriteError,
        ),
    ]

    async def scenario():
        try:
            for name, call, expected in cases:
                await _expect_rejected(pool, call, expected)
                stored, last_event_id = await _stored_events(db_urls, session_id)
                assert [row["event_id"] for row in stored] == [1], name
                assert last_event_id == 1, name
            return await _stored_events(db_urls, session_id)
        finally:
            await pool.dispose()

    stored, last_event_id = _run(scenario())
    assert [row["event_id"] for row in stored] == [1]
    assert stored[0]["event_type"] == "SESSION_CREATED"
    assert last_event_id == 1


def test_append_event_accepts_the_exact_payload_limit_and_refuses_one_byte_more(
    created_session: dict, db_urls: DatabaseUrls
) -> None:
    from ota_sim.diagnostics.contracts import DiagnosticEventType, FindingEvidence, FindingStatus
    from ota_sim.persistence.events import (
        EventPayloadTooLarge,
        FindingOpenedPayload,
        append_event,
    )

    session_id = uuid.UUID(created_session["id"])

    def payload_with_threshold(length: int) -> FindingOpenedPayload:
        return FindingOpenedPayload(
            code="DOWNLOAD_STALLED",
            occurrence_id="occ-limit",
            status_after=FindingStatus.OPEN,
            evidence=FindingEvidence(
                phase=DiagnosticEventType.FINDING_OPENED,
                sim_ms=10,
                sample_refs=(1,),
                compared_values={},
                threshold="x" * length,
            ),
        )

    def encoded_length(payload: FindingOpenedPayload) -> int:
        return len(json.dumps(payload.model_dump(mode="json"), ensure_ascii=False).encode("utf-8"))

    base_length = encoded_length(payload_with_threshold(0))
    at_limit = payload_with_threshold(16_384 - base_length)
    over_limit = payload_with_threshold(16_385 - base_length)
    assert encoded_length(at_limit) == 16_384
    assert encoded_length(over_limit) == 16_385

    pool = _app_pool(db_urls)

    async def scenario():
        try:
            async with pool.begin() as connection:
                record = await append_event(connection, session_id, at_limit, sim_ms=77)
            await _expect_rejected(
                pool,
                lambda connection: append_event(connection, session_id, over_limit, sim_ms=78),
                EventPayloadTooLarge,
            )
            return record, await _stored_events(db_urls, session_id)
        finally:
            await pool.dispose()

    record, (stored, last_event_id) = _run(scenario())
    assert record.event_id == 2
    assert record.sim_ms == 77
    assert [row["event_id"] for row in stored] == [1, 2]
    assert last_event_id == 2
    stored_payload = json.loads(stored[1]["payload"])
    assert len(stored_payload["evidence"]["threshold"]) == 16_384 - base_length
    assert stored[1]["event_type"] == "FINDING_OPENED"
    assert stored[1]["visibility"] == "OBSERVED"


def test_every_registered_event_type_can_be_appended_with_its_default_or_named_visibility(
    created_session: dict, db_urls: DatabaseUrls
) -> None:
    from ota_sim.persistence.events import EventType, EventVisibility, append_event, event_spec

    session_id = uuid.UUID(created_session["id"])
    vehicle_id = uuid.UUID(created_session["vehicle_id"])
    samples = _valid_payloads(vehicle_id)
    # These two types may be PRIVATE, so the writer has no default for them: the caller
    # names a visibility. The other sixteen keep their natural default.
    named = {
        EventType.OWNER_CHANGED: EventVisibility.PRIVATE,
        EventType.STAGE_CHANGED: EventVisibility.OBSERVED,
    }
    pool = _app_pool(db_urls)

    def chosen_visibility(event_type: EventType) -> EventVisibility:
        spec = event_spec(event_type)
        if spec.default_visibility is not None:
            return spec.default_visibility
        return named[event_type]

    async def scenario():
        try:
            async with pool.begin() as connection:
                records = []
                for offset, event_type in enumerate(EventType):
                    sim_ms = 20 + offset * 10
                    spec = event_spec(event_type)
                    extra = (
                        {"visibility": chosen_visibility(event_type)}
                        if spec.default_visibility is None
                        else {}
                    )
                    records.append(
                        await append_event(
                            connection,
                            session_id,
                            samples[event_type],
                            sim_ms=sim_ms,
                            **extra,
                        )
                    )
            stored, last_event_id = await _stored_events(db_urls, session_id)
            return records, stored, last_event_id
        finally:
            await pool.dispose()

    records, stored, last_event_id = _run(scenario())
    assert len(records) == 18
    assert [record.event_id for record in records] == list(range(2, 20))
    for offset, (event_type, record) in enumerate(zip(EventType, records, strict=True)):
        assert record.event_type is event_type
        assert record.visibility is chosen_visibility(event_type)
        assert record.schema_version == 1
        assert record.sim_ms == 20 + offset * 10
        assert record.payload == samples[event_type].model_dump(mode="json")

    assert [row["event_id"] for row in stored] == list(range(1, 20))
    assert [row["event_type"] for row in stored[1:]] == [
        event_type.value for event_type in EventType
    ]
    assert [row["visibility"] for row in stored[1:]] == [
        chosen_visibility(event_type).value for event_type in EventType
    ]
    assert [row["sim_ms"] for row in stored[1:]] == [20 + offset * 10 for offset in range(18)]
    assert all(row["schema_version"] == 1 for row in stored)
    for event_type, row in zip(EventType, stored[1:], strict=True):
        assert json.loads(row["payload"]) == samples[event_type].model_dump(mode="json")
    assert last_event_id == 19
