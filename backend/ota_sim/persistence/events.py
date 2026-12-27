"""Typed session-event payloads and the single append-only event writer.

Every event type has one Pydantic payload model per schema version, all with
``extra="forbid"``. A model also declares which visibility it may be written with.
:func:`append_event` is the only writer: it validates the payload against the
(type, version) registry, refuses a mismatched type or visibility, assigns the next
monotonic internal ``event_id`` for the session and inserts inside the caller's
transaction. It never commits and never advances the caller's transaction.

The public number a technician reads is never set here: a database trigger in
revision 0004 assigns ``public_id`` from ``runner.runner_states.last_public_id``
for the rows the allowlist makes public. ``event_id`` stays the internal number.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Annotated, Any, ClassVar, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StrictInt, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from ota_sim.composition.headless import ObservedOutcome
from ota_sim.diagnostics.contracts import (
    Assessment,
    AssessmentBody,
    Check,
    DiagnosticEventType,
    EvidenceGrade,
    FindingEvidence,
    FindingStatus,
    SummaryCode,
)
from ota_sim.observation.contracts import (
    MAX_SEQUENCE,
    MAX_TIME_MS,
    TERMINAL_STAGES,
    Identifier,
    OtaStage,
)
from ota_sim.simulation.config import PLAYBACK_SPEEDS

MAX_PAYLOAD_BYTES = 16_384


class EventType(StrEnum):
    """Closed event vocabulary. Names match the database CHECK constraint."""

    SESSION_CREATED = "SESSION_CREATED"
    SESSION_STARTED = "SESSION_STARTED"
    SESSION_PAUSED = "SESSION_PAUSED"
    SESSION_RESUMED = "SESSION_RESUMED"
    SESSION_FINISHED = "SESSION_FINISHED"
    SESSION_CANCELLED = "SESSION_CANCELLED"
    RESTART_PAUSED = "RESTART_PAUSED"
    SPEED_CHANGED = "SPEED_CHANGED"
    RESOURCE_LIMIT = "RESOURCE_LIMIT"
    OWNER_CHANGED = "OWNER_CHANGED"
    TELEMETRY_RECEIVED = "TELEMETRY_RECEIVED"
    STAGE_CHANGED = "STAGE_CHANGED"
    FINDING_OPENED = "FINDING_OPENED"
    FINDING_SUSPENDED = "FINDING_SUSPENDED"
    FINDING_RESUMED = "FINDING_RESUMED"
    FINDING_RECOVERED = "FINDING_RECOVERED"
    FINDING_ENDED_UNRESOLVED = "FINDING_ENDED_UNRESOLVED"
    ASSESSMENT_CHANGED = "ASSESSMENT_CHANGED"


class EventVisibility(StrEnum):
    """Who may read a row: delivered observers, the terminal administration, nobody."""

    OBSERVED = "OBSERVED"
    ADMIN = "ADMIN"
    PRIVATE = "PRIVATE"


class EventWriteError(ValueError):
    """An append request does not match the closed event schema."""


class EventPayloadMismatch(EventWriteError):
    """The payload model does not belong to the supplied event type."""


class EventVisibilityMismatch(EventWriteError):
    """The event type may not be recorded with the supplied visibility."""


class EventVisibilityRequired(EventVisibilityMismatch):
    """The event type may be PRIVATE, so the caller must name the visibility."""


class EventVersionMismatch(EventWriteError):
    """No payload model exists for the requested event type and schema version."""


class EventPayloadTooLarge(EventWriteError):
    """The serialized payload exceeds the stored-object size limit."""


def _check_playback_speed(value: int | str) -> int | str:
    if isinstance(value, bool):
        raise ValueError("unsupported playback speed")
    if value == "instant":
        return "instant"
    if type(value) is int and value in PLAYBACK_SPEEDS:
        return value
    raise ValueError("unsupported playback speed")


PlaybackSpeed = Annotated[StrictInt | Literal["instant"], AfterValidator(_check_playback_speed)]


class EventPayload(BaseModel):
    """Base class for the closed payload set. Unknown keys and wrong types fail."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    EVENT_TYPE: ClassVar[EventType]
    SCHEMA_VERSION: ClassVar[int] = 1
    # None means the caller must name the visibility; an event type that may be
    # PRIVATE never has an implicit default.
    DEFAULT_VISIBILITY: ClassVar[EventVisibility | None] = None
    ALLOWED_VISIBILITY: ClassVar[frozenset[EventVisibility] | None] = None


class SessionCreatedPayload(EventPayload):
    """Event 1. It names the vehicle and both versions, never the scenario or seed."""

    EVENT_TYPE: ClassVar[EventType] = EventType.SESSION_CREATED
    DEFAULT_VISIBILITY: ClassVar[EventVisibility] = EventVisibility.ADMIN

    vehicle_id: UUID
    starting_version: Identifier
    target_version: Identifier


class SessionStartedPayload(EventPayload):
    EVENT_TYPE: ClassVar[EventType] = EventType.SESSION_STARTED
    DEFAULT_VISIBILITY: ClassVar[EventVisibility] = EventVisibility.ADMIN

    speed: PlaybackSpeed = 1


class SessionPausedPayload(EventPayload):
    EVENT_TYPE: ClassVar[EventType] = EventType.SESSION_PAUSED
    DEFAULT_VISIBILITY: ClassVar[EventVisibility] = EventVisibility.ADMIN

    reason: str | None = Field(default=None, min_length=1, max_length=64)


class SessionResumedPayload(EventPayload):
    EVENT_TYPE: ClassVar[EventType] = EventType.SESSION_RESUMED
    DEFAULT_VISIBILITY: ClassVar[EventVisibility] = EventVisibility.ADMIN

    speed: PlaybackSpeed = 1


class SessionStartedPayloadV2(EventPayload):
    """SESSION_STARTED schema version 2: the payload names the engine that ran it."""

    EVENT_TYPE: ClassVar[EventType] = EventType.SESSION_STARTED
    SCHEMA_VERSION: ClassVar[int] = 2
    DEFAULT_VISIBILITY: ClassVar[EventVisibility] = EventVisibility.ADMIN

    speed: PlaybackSpeed = 1
    engine_version: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class SessionResumedPayloadV2(EventPayload):
    """SESSION_RESUMED schema version 2: the payload names the engine that ran it."""

    EVENT_TYPE: ClassVar[EventType] = EventType.SESSION_RESUMED
    SCHEMA_VERSION: ClassVar[int] = 2
    DEFAULT_VISIBILITY: ClassVar[EventVisibility] = EventVisibility.ADMIN

    speed: PlaybackSpeed = 1
    engine_version: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class SessionFinishedPayload(EventPayload):
    EVENT_TYPE: ClassVar[EventType] = EventType.SESSION_FINISHED
    DEFAULT_VISIBILITY: ClassVar[EventVisibility] = EventVisibility.ADMIN

    observed_outcome: ObservedOutcome = "UNCONFIRMED"


class SessionCancelledPayload(EventPayload):
    EVENT_TYPE: ClassVar[EventType] = EventType.SESSION_CANCELLED
    DEFAULT_VISIBILITY: ClassVar[EventVisibility] = EventVisibility.ADMIN


class RestartReason(StrEnum):
    """Why a RUNNING session was put into RESTART_PAUSED."""

    BACKEND_RESTART = "BACKEND_RESTART"
    DATABASE_LOST = "DATABASE_LOST"
    SESSION_ERROR = "SESSION_ERROR"
    STATE_UNREADABLE = "STATE_UNREADABLE"


class RestartPausedPayload(EventPayload):
    EVENT_TYPE: ClassVar[EventType] = EventType.RESTART_PAUSED
    DEFAULT_VISIBILITY: ClassVar[EventVisibility] = EventVisibility.ADMIN

    reason: RestartReason
    previous_state: Literal["RUNNING"] = "RUNNING"


class SpeedChangedPayload(EventPayload):
    """SIM-09: the event envelope carries sim_ms and the UTC recorded_at."""

    EVENT_TYPE: ClassVar[EventType] = EventType.SPEED_CHANGED
    DEFAULT_VISIBILITY: ClassVar[EventVisibility] = EventVisibility.ADMIN

    old_speed: PlaybackSpeed
    new_speed: PlaybackSpeed

    @model_validator(mode="after")
    def validate_change(self) -> Self:
        if self.old_speed == self.new_speed:
            raise ValueError("a speed change must change the speed")
        return self


class ResourceLimitPayload(EventPayload):
    EVENT_TYPE: ClassVar[EventType] = EventType.RESOURCE_LIMIT
    DEFAULT_VISIBILITY: ClassVar[EventVisibility] = EventVisibility.ADMIN

    resource: Literal["telemetry_samples", "event_rows"]
    limit: StrictInt = Field(gt=0)
    observed_outcome: ObservedOutcome = "UNCONFIRMED"


class OwnerChangedPayload(EventPayload):
    """May be recorded as PRIVATE, so the writer never chooses a visibility for it."""

    EVENT_TYPE: ClassVar[EventType] = EventType.OWNER_CHANGED
    DEFAULT_VISIBILITY: ClassVar[EventVisibility | None] = None
    ALLOWED_VISIBILITY: ClassVar[frozenset[EventVisibility]] = frozenset(
        {EventVisibility.ADMIN, EventVisibility.PRIVATE}
    )

    owner_epoch: StrictInt = Field(ge=0)
    previous_epoch: StrictInt | None = Field(default=None, ge=0)


class TelemetryReceivedPayload(EventPayload):
    """An observed delivery notification; the full sample lives in observed.telemetry_samples."""

    EVENT_TYPE: ClassVar[EventType] = EventType.TELEMETRY_RECEIVED
    DEFAULT_VISIBILITY: ClassVar[EventVisibility] = EventVisibility.OBSERVED

    source_sequence: StrictInt = Field(ge=1, le=MAX_SEQUENCE)
    source_sim_ms: StrictInt = Field(ge=0, le=MAX_TIME_MS)
    delivered_sim_ms: StrictInt = Field(ge=0, le=MAX_TIME_MS)
    reported_stage: OtaStage
    heartbeat: bool
    terminal_report: bool

    @model_validator(mode="after")
    def validate_delivery(self) -> Self:
        if self.delivered_sim_ms < self.source_sim_ms:
            raise ValueError("a report cannot be delivered before its source timestamp")
        if self.terminal_report != (self.reported_stage in TERMINAL_STAGES):
            raise ValueError("terminal_report must match a terminal reported_stage")
        return self


class StageChangedPayload(EventPayload):
    """Observed stage changes are visible; an actual internal stage change is PRIVATE.

    Because this type may be PRIVATE it has no default visibility: every call must
    name OBSERVED or PRIVATE explicitly.
    """

    EVENT_TYPE: ClassVar[EventType] = EventType.STAGE_CHANGED
    DEFAULT_VISIBILITY: ClassVar[EventVisibility | None] = None
    ALLOWED_VISIBILITY: ClassVar[frozenset[EventVisibility]] = frozenset(
        {EventVisibility.OBSERVED, EventVisibility.PRIVATE}
    )

    from_stage: OtaStage
    to_stage: OtaStage

    @model_validator(mode="after")
    def validate_change(self) -> Self:
        if self.from_stage is self.to_stage:
            raise ValueError("a stage change must change the stage")
        return self


class _FindingEventPayload(EventPayload):
    """Shared shape of diagnosis and resolution events; each kind fixes its status."""

    code: str = Field(min_length=1, max_length=64)
    occurrence_id: str = Field(min_length=1, max_length=128)
    status_after: FindingStatus
    evidence: FindingEvidence

    EXPECTED_STATUS: ClassVar[FindingStatus]
    EXPECTED_PHASE: ClassVar[DiagnosticEventType]

    @model_validator(mode="after")
    def validate_matches_event_type(self) -> Self:
        if self.status_after != self.EXPECTED_STATUS:
            raise ValueError("status_after does not match the event type")
        if self.evidence.phase != self.EXPECTED_PHASE:
            raise ValueError("evidence.phase does not match the event type")
        return self


class FindingOpenedPayload(_FindingEventPayload):
    EVENT_TYPE: ClassVar[EventType] = EventType.FINDING_OPENED
    DEFAULT_VISIBILITY: ClassVar[EventVisibility] = EventVisibility.OBSERVED
    EXPECTED_STATUS: ClassVar[FindingStatus] = FindingStatus.OPEN
    EXPECTED_PHASE: ClassVar[DiagnosticEventType] = DiagnosticEventType.FINDING_OPENED


class FindingSuspendedPayload(_FindingEventPayload):
    EVENT_TYPE: ClassVar[EventType] = EventType.FINDING_SUSPENDED
    DEFAULT_VISIBILITY: ClassVar[EventVisibility] = EventVisibility.OBSERVED
    EXPECTED_STATUS: ClassVar[FindingStatus] = FindingStatus.SUSPENDED
    EXPECTED_PHASE: ClassVar[DiagnosticEventType] = DiagnosticEventType.FINDING_SUSPENDED


class FindingResumedPayload(_FindingEventPayload):
    EVENT_TYPE: ClassVar[EventType] = EventType.FINDING_RESUMED
    DEFAULT_VISIBILITY: ClassVar[EventVisibility] = EventVisibility.OBSERVED
    EXPECTED_STATUS: ClassVar[FindingStatus] = FindingStatus.OPEN
    EXPECTED_PHASE: ClassVar[DiagnosticEventType] = DiagnosticEventType.FINDING_RESUMED


class FindingRecoveredPayload(_FindingEventPayload):
    EVENT_TYPE: ClassVar[EventType] = EventType.FINDING_RECOVERED
    DEFAULT_VISIBILITY: ClassVar[EventVisibility] = EventVisibility.OBSERVED
    EXPECTED_STATUS: ClassVar[FindingStatus] = FindingStatus.RESOLVED
    EXPECTED_PHASE: ClassVar[DiagnosticEventType] = DiagnosticEventType.FINDING_RECOVERED


class FindingEndedUnresolvedPayload(_FindingEventPayload):
    EVENT_TYPE: ClassVar[EventType] = EventType.FINDING_ENDED_UNRESOLVED
    DEFAULT_VISIBILITY: ClassVar[EventVisibility] = EventVisibility.OBSERVED
    EXPECTED_STATUS: ClassVar[FindingStatus] = FindingStatus.ENDED_UNRESOLVED
    EXPECTED_PHASE: ClassVar[DiagnosticEventType] = DiagnosticEventType.FINDING_ENDED_UNRESOLVED


class AssessmentChangedPayload(EventPayload):
    """Payload of ``ASSESSMENT_CHANGED``: the present assessment, with no running number.

    The writer validates the same decision table the read models enforce, so a body
    that could not be published cannot be stored either.
    """

    EVENT_TYPE: ClassVar[EventType] = EventType.ASSESSMENT_CHANGED
    DEFAULT_VISIBILITY: ClassVar[EventVisibility] = EventVisibility.OBSERVED

    summary: SummaryCode
    summary_detail: str = Field(min_length=1, max_length=600)
    summary_evidence_grade: EvidenceGrade
    assessment: Assessment
    checks: tuple[Check, ...] = Field(min_length=5, max_length=6)
    suspended: tuple[str, ...]

    @model_validator(mode="after")
    def validate_assessment(self) -> Self:
        AssessmentBody.model_validate(self.model_dump())
        return self


@dataclass(frozen=True, slots=True)
class EventSpec:
    """One registered (event type, schema version) payload model.

    ``default_visibility`` is None for an event type that may be PRIVATE; the writer
    then requires the caller to name the visibility.
    """

    event_type: EventType
    schema_version: int
    payload_model: type[EventPayload]
    default_visibility: EventVisibility | None
    allowed_visibility: frozenset[EventVisibility]


_PAYLOAD_MODELS: tuple[type[EventPayload], ...] = (
    SessionCreatedPayload,
    SessionStartedPayload,
    SessionStartedPayloadV2,
    SessionPausedPayload,
    SessionResumedPayload,
    SessionResumedPayloadV2,
    SessionFinishedPayload,
    SessionCancelledPayload,
    RestartPausedPayload,
    SpeedChangedPayload,
    ResourceLimitPayload,
    OwnerChangedPayload,
    TelemetryReceivedPayload,
    StageChangedPayload,
    FindingOpenedPayload,
    FindingSuspendedPayload,
    FindingResumedPayload,
    FindingRecoveredPayload,
    FindingEndedUnresolvedPayload,
    AssessmentChangedPayload,
)


def _make_spec(model: type[EventPayload]) -> EventSpec:
    if model.ALLOWED_VISIBILITY is not None:
        allowed = frozenset(model.ALLOWED_VISIBILITY)
    elif model.DEFAULT_VISIBILITY is not None:
        allowed = frozenset({model.DEFAULT_VISIBILITY})
    else:
        raise RuntimeError(f"{model.__name__} must name the visibility it may be written with")
    if EventVisibility.PRIVATE in allowed and model.DEFAULT_VISIBILITY is not None:
        raise RuntimeError(
            f"{model.__name__} may be PRIVATE and must not have a default visibility"
        )
    if model.DEFAULT_VISIBILITY is not None and model.DEFAULT_VISIBILITY not in allowed:
        raise RuntimeError(f"{model.__name__} default visibility is not allowed")
    return EventSpec(
        event_type=model.EVENT_TYPE,
        schema_version=model.SCHEMA_VERSION,
        payload_model=model,
        default_visibility=model.DEFAULT_VISIBILITY,
        allowed_visibility=frozenset(allowed),
    )


_SPECS: tuple[EventSpec, ...] = tuple(_make_spec(model) for model in _PAYLOAD_MODELS)

EVENT_SPECS: Mapping[tuple[EventType, int], EventSpec] = dict(
    {(spec.event_type, spec.schema_version): spec for spec in _SPECS}
)
_PAYLOAD_SPECS: Mapping[type[EventPayload], EventSpec] = {
    spec.payload_model: spec for spec in _SPECS
}


def event_spec(event_type: str | EventType, schema_version: int = 1) -> EventSpec:
    """Return the registered payload model for one event type and version."""

    try:
        resolved = event_type if isinstance(event_type, EventType) else EventType(event_type)
    except ValueError:
        raise EventVersionMismatch("unsupported event type") from None
    spec = EVENT_SPECS.get((resolved, schema_version))
    if spec is None:
        raise EventVersionMismatch(
            f"no payload model for event type {resolved.value} schema_version {schema_version}"
        )
    return spec


def payload_model_for(event_type: str | EventType, schema_version: int = 1) -> type[EventPayload]:
    """The Pydantic payload model for one event type and version."""

    return event_spec(event_type, schema_version).payload_model


def _coerce_event_type(value: str | EventType) -> EventType:
    if isinstance(value, EventType):
        return value
    try:
        return EventType(value)
    except ValueError:
        raise EventVersionMismatch("unsupported event type") from None


def _coerce_visibility(value: str | EventVisibility) -> EventVisibility:
    if isinstance(value, EventVisibility):
        return value
    try:
        return EventVisibility(value)
    except ValueError:
        raise EventVisibilityMismatch("unsupported event visibility") from None


@dataclass(frozen=True, slots=True)
class EventRecord:
    """The row inserted by :func:`append_event`."""

    session_id: UUID
    event_id: int
    public_id: int | None
    sim_ms: int
    recorded_at: datetime
    event_type: EventType
    visibility: EventVisibility
    schema_version: int
    payload: dict[str, Any]


async def append_event(
    conn: AsyncConnection,
    session_id: UUID,
    payload: EventPayload | Mapping[str, Any],
    *,
    event_type: str | EventType | None = None,
    visibility: str | EventVisibility | None = None,
    schema_version: int | None = None,
    sim_ms: int = 0,
    event_id: int | None = None,
) -> EventRecord:
    """Validate, number and insert one event inside the caller's transaction.

    ``payload`` is either an instance of the registered Pydantic model or a mapping
    validated through that model. A payload instance fixes its own event type and
    version; an explicit ``event_type`` must agree with it. ``visibility`` must be
    one the event type allows. An event type that may be PRIVATE has no default:
    a call without a named visibility is refused before anything is written.

    Without ``event_id`` the next id is reserved by locking the session's
    ``runner_states`` row (``FOR UPDATE``) and incrementing its cursor: the writer
    never takes an advisory lock before the row lock, because a tick already holds
    that row first. With ``event_id`` the caller must be inside the tick transaction
    that reserved the ids by advancing ``last_event_id``; no cursor update is made.
    The writer never commits: the caller's transaction owns atomicity.
    """

    if not isinstance(session_id, UUID):
        raise EventWriteError("session_id must be a UUID")
    if type(sim_ms) is not int or sim_ms < 0 or sim_ms > MAX_TIME_MS:
        raise EventWriteError("sim_ms must be a non-negative integer inside the time range")

    supplied_type = None if event_type is None else _coerce_event_type(event_type)

    if isinstance(payload, EventPayload):
        spec = _PAYLOAD_SPECS.get(type(payload))
        if spec is None:
            raise EventPayloadMismatch("unregistered event payload model")
        if supplied_type is not None and supplied_type != spec.event_type:
            raise EventPayloadMismatch(
                f"payload {type(payload).__name__} does not match event type {supplied_type.value}"
            )
        resolved_version = spec.schema_version
        if schema_version is not None and schema_version != resolved_version:
            raise EventVersionMismatch(
                f"{spec.event_type.value} has no schema_version {schema_version}"
            )
        payload_json = payload.model_dump(mode="json")
    elif isinstance(payload, Mapping):
        if supplied_type is None:
            raise EventPayloadMismatch("event_type is required for a mapping payload")
        resolved_version = 1 if schema_version is None else schema_version
        if type(resolved_version) is not int or resolved_version < 1:
            raise EventVersionMismatch("schema_version must be a positive integer")
        spec = EVENT_SPECS.get((supplied_type, resolved_version))
        if spec is None:
            raise EventVersionMismatch(
                f"no payload model for event type {supplied_type.value} "
                f"schema_version {resolved_version}"
            )
        # Raises pydantic.ValidationError (a ValueError) for missing, extra or
        # wrongly typed fields, before anything is written.
        payload_json = spec.payload_model.model_validate(payload).model_dump(mode="json")
    else:
        raise EventPayloadMismatch("payload must be an event payload model or a mapping")

    if visibility is None:
        if spec.default_visibility is None:
            allowed = ", ".join(sorted(item.value for item in spec.allowed_visibility))
            raise EventVisibilityRequired(
                f"{spec.event_type.value} has no default visibility; name one of: {allowed}"
            )
        resolved_visibility = spec.default_visibility
    else:
        resolved_visibility = _coerce_visibility(visibility)
        if resolved_visibility not in spec.allowed_visibility:
            allowed = ", ".join(sorted(item.value for item in spec.allowed_visibility))
            raise EventVisibilityMismatch(
                f"{spec.event_type.value} cannot be recorded as {resolved_visibility.value}; "
                f"allowed visibility: {allowed}"
            )

    if not isinstance(payload_json, dict):
        raise EventPayloadMismatch("a payload must serialize to a JSON object")
    encoded = json.dumps(payload_json, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise EventPayloadTooLarge(
            f"payload exceeds the {MAX_PAYLOAD_BYTES} byte event payload limit"
        )

    if event_id is None:
        current = (
            await conn.execute(
                text(
                    "SELECT last_event_id FROM runner.runner_states "
                    "WHERE session_id = :session_id FOR UPDATE"
                ),
                {"session_id": session_id},
            )
        ).scalar_one_or_none()
        if current is None:
            raise EventWriteError("session has no runner state")
        event_id = int(current) + 1
        await conn.execute(
            text(
                "UPDATE runner.runner_states SET last_event_id = :event_id "
                "WHERE session_id = :session_id"
            ),
            {"session_id": session_id, "event_id": event_id},
        )
    else:
        if type(event_id) is not int or event_id < 1:
            raise EventWriteError("event_id must be a positive integer")
        current = (
            await conn.execute(
                text(
                    "SELECT last_event_id FROM runner.runner_states WHERE session_id = :session_id"
                ),
                {"session_id": session_id},
            )
        ).scalar_one_or_none()
        if current is None:
            raise EventWriteError("session has no runner state")
        if event_id > int(current):
            raise EventWriteError("event_id is not inside the reserved cursor range")

    row = (
        (
            await conn.execute(
                text(
                    "INSERT INTO runner.session_events "
                    "(session_id, event_id, sim_ms, event_type, visibility, "
                    "schema_version, payload) "
                    "VALUES (:session_id, :event_id, :sim_ms, :event_type, :visibility, "
                    ":schema_version, CAST(:payload AS jsonb)) "
                    "RETURNING event_id, public_id, recorded_at"
                ),
                {
                    "session_id": session_id,
                    "event_id": event_id,
                    "sim_ms": sim_ms,
                    "event_type": spec.event_type.value,
                    "visibility": resolved_visibility.value,
                    "schema_version": spec.schema_version,
                    "payload": encoded,
                },
            )
        )
        .mappings()
        .one()
    )

    return EventRecord(
        session_id=session_id,
        event_id=int(row["event_id"]),
        public_id=int(row["public_id"]) if row["public_id"] is not None else None,
        sim_ms=sim_ms,
        recorded_at=row["recorded_at"],
        event_type=spec.event_type,
        visibility=resolved_visibility,
        schema_version=spec.schema_version,
        payload=payload_json,
    )
