"""Checkpoint persistence, row-to-engine restore and one-tick write plans."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from ota_sim import ENGINE_VERSION
from ota_sim.diagnostics.contracts import (
    DiagnosticEvent,
    DiagnosticEventType,
    Finding,
)
from ota_sim.diagnostics.engine import DiagnosticEngine
from ota_sim.diagnostics.policy import DiagnosticPolicy, policy_from_stored
from ota_sim.observation.contracts import ObservedSnapshot, OtaStage
from ota_sim.observation.delivery import ObservationSequencer, SuppressionWindow
from ota_sim.persistence.events import (
    AssessmentChangedPayload,
    FindingEndedUnresolvedPayload,
    FindingOpenedPayload,
    FindingRecoveredPayload,
    FindingResumedPayload,
    FindingSuspendedPayload,
    ResourceLimitPayload,
    RestartReason,
    SessionFinishedPayload,
    SessionResumedPayloadV2,
    SessionStartedPayloadV2,
    StageChangedPayload,
    TelemetryReceivedPayload,
)
from ota_sim.persistence.pools import ApplicationPool
from ota_sim.runner.barrier import barrier_second, pause_at_barrier
from ota_sim.runner.config import (
    CHECKPOINT_SCHEMA_VERSION,
    CONFIG_SCHEMA_VERSION,
    LIMIT_LOCK_KEY,
)
from ota_sim.runner.db import (
    app_transaction,
    emit_runner_log,
    event_log_fits,
)
from ota_sim.runner.limits import Limits
from ota_sim.runner.state import RunnerState, RunnerStatus, allowed_commands
from ota_sim.simulation.config import SimulationConfig
from ota_sim.simulation.edges import StageTransition
from ota_sim.simulation.engine import SimulationEngine

_DIAGNOSTIC_EVENT_TYPES = frozenset(
    {
        "FINDING_OPENED",
        "FINDING_SUSPENDED",
        "FINDING_RESUMED",
        "FINDING_RECOVERED",
        "FINDING_ENDED_UNRESOLVED",
    }
)


class StateUnreadable(RuntimeError):
    """The stored checkpoint, policy or cursor cannot be resumed safely."""


async def _load_session_policy(conn: AsyncConnection, policy_hash: str) -> DiagnosticPolicy:
    """Load the session's own stored policy by hash.

    The canonical text must still hash to the stored hash and name the stored
    version.  An unknown or damaged row is refused; it is never replaced by the
    newest packaged policy.
    """

    row = (
        (
            await conn.execute(
                text(
                    "SELECT hash, version, canonical_json FROM observed.diagnostic_policies "
                    "WHERE hash = :hash"
                ),
                {"hash": policy_hash},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        raise StateUnreadable("session policy is missing")
    try:
        return policy_from_stored(str(row["hash"]), str(row["version"]), str(row["canonical_json"]))
    except Exception as error:
        raise StateUnreadable("stored policy text does not match its hash") from error


@dataclass
class SessionRuntime:
    session_id: UUID
    vehicle_id: UUID
    vehicle_code: str
    vehicle_profile: str
    starting_version: str
    target_version: str
    runner: RunnerState
    config: SimulationConfig
    policy: DiagnosticPolicy
    simulation: SimulationEngine
    sequencer: ObservationSequencer
    diagnostics: DiagnosticEngine
    observations: list[ObservedSnapshot]
    finding_map: dict[str, Finding]
    diagnostic_events: list[DiagnosticEvent]
    observed_outcome: str
    last_source_sequence: int
    last_accepted_sequence: int
    last_accepted_source_sim_ms: int
    # The last stored ASSESSMENT_CHANGED payload, compared on every tick and read
    # back from the event log on restart so a change is written once, never twice.
    last_assessment: dict[str, Any] | None = None
    # The bundle barrier second, read once when the session was started or loaded.
    # A tick never asks for it again; only the barrier second checks for an earlier
    # barrier pause.
    barrier_sim_ms: int | None = None

    @property
    def sim_ms(self) -> int:
        return self.runner.sim_ms

    @property
    def owner_epoch(self) -> int:
        return self.runner.owner_epoch

    @property
    def speed(self) -> int | str:
        return self.runner.speed


@dataclass(frozen=True)
class LoadedRuntime:
    runner: RunnerState
    runtime: SessionRuntime | None


@dataclass
class PendingEvent:
    payload: Any
    sim_ms: int
    visibility: str | None = None


@dataclass
class TickPlan:
    sim_ms: int
    events: list[PendingEvent]
    transition_count: int
    telemetry: ObservedSnapshot | None
    changed_findings: list[Finding]
    sim_state: dict[str, Any]
    delivery_state: dict[str, Any]
    rule_memory: dict[str, Any]
    last_source_sequence: int
    terminal: bool
    observed_outcome: str | None
    stop_reason: str | None
    truth_internal_outcome: str | None
    truth_failure_reason: str | None
    truth_installed_version: str | None
    completed_version: str | None
    completed_vehicle_id: UUID | None
    assessment: dict[str, Any] | None


@dataclass
class WrittenTick:
    last_event_id: int
    finished: bool


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _window_for(config: SimulationConfig) -> SuppressionWindow:
    suppression = config.faults.telemetry_suppression
    if suppression is None:
        return SuppressionWindow()
    return SuppressionWindow(
        after_download_ms=suppression.after_download_ms,
        resume_at_download_ms=suppression.resume_at_download_ms,
    )


def new_runtime(
    *,
    session_id: UUID,
    vehicle_id: UUID,
    vehicle_code: str,
    vehicle_profile: str,
    starting_version: str,
    target_version: str,
    config: SimulationConfig,
    policy: DiagnosticPolicy,
    owner_epoch: int,
    speed: int | str,
    started_at: datetime | None,
    barrier_sim_ms: int | None = None,
) -> SessionRuntime:
    """Build the in-memory engines for a busily starting CREATED session."""

    runner = RunnerState(
        session_id=session_id,
        state=RunnerStatus.RUNNING,
        sim_ms=0,
        speed=speed,
        owner_epoch=owner_epoch,
        last_event_id=0,
        started_at=started_at,
    )
    return SessionRuntime(
        session_id=session_id,
        vehicle_id=vehicle_id,
        vehicle_code=vehicle_code,
        vehicle_profile=vehicle_profile,
        starting_version=starting_version,
        target_version=target_version,
        runner=runner,
        config=config,
        policy=policy,
        simulation=SimulationEngine(config),
        sequencer=ObservationSequencer(delivery_window=_window_for(config)),
        diagnostics=DiagnosticEngine(policy),
        observations=[],
        finding_map={},
        diagnostic_events=[],
        observed_outcome="PENDING",
        last_source_sequence=0,
        last_accepted_sequence=0,
        last_accepted_source_sim_ms=-1,
        last_assessment=None,
        barrier_sim_ms=barrier_sim_ms,
    )


def _diagnostic_payload(event: DiagnosticEvent) -> Any:
    common = {
        "code": event.code,
        "occurrence_id": event.occurrence_id,
        "status_after": event.status_after,
        "evidence": event.evidence,
    }
    if event.event_type is DiagnosticEventType.FINDING_OPENED:
        return FindingOpenedPayload(**common)
    if event.event_type is DiagnosticEventType.FINDING_SUSPENDED:
        return FindingSuspendedPayload(**common)
    if event.event_type is DiagnosticEventType.FINDING_RESUMED:
        return FindingResumedPayload(**common)
    if event.event_type is DiagnosticEventType.FINDING_RECOVERED:
        return FindingRecoveredPayload(**common)
    if event.event_type is DiagnosticEventType.FINDING_ENDED_UNRESOLVED:
        return FindingEndedUnresolvedPayload(**common)
    raise StateUnreadable("unexpected diagnostic event type")


def _observed_outcome(snapshot: ObservedSnapshot | None, simulation_terminal: bool) -> str | None:
    if snapshot is not None and snapshot.terminal_report:
        return {
            OtaStage.COMPLETED: "COMPLETED",
            OtaStage.FAILED: "FAILED",
            OtaStage.CANCELLED: "CANCELLED",
        }[snapshot.reported_stage]
    if simulation_terminal:
        return "UNCONFIRMED"
    return None


def _plan_for_tick(runtime: SessionRuntime, *, initial: bool) -> TickPlan:
    """Advance the in-memory engines one tick (or initialise t=0) and plan writes."""

    if initial:
        candidate = runtime.simulation.initial_candidate()
        snapshot = runtime.sequencer.register(
            candidate.payload,
            sim_ms=0,
            heartbeat=True,
            download_started_sim_ms=None,
        )
        sim_ms = 0
        transitions: tuple[StageTransition, ...] = ()
        diagnostic_sim = 0
    else:
        step = runtime.simulation.step()
        snapshot = None
        if step.candidate is not None:
            snapshot = runtime.sequencer.register(
                step.candidate.payload,
                sim_ms=step.sim_ms,
                heartbeat=step.candidate.heartbeat,
                download_started_sim_ms=runtime.simulation.state.download_started_sim_ms,
            )
        sim_ms = step.sim_ms
        transitions = step.transitions
        diagnostic_sim = sim_ms
    if snapshot is not None:
        runtime.observations.append(snapshot)
        if snapshot.source_sequence > runtime.last_accepted_sequence:
            # The simulator always delivers in order; duplicate/late rows are only
            # written through the storage audit function, never here.
            runtime.last_accepted_sequence = snapshot.source_sequence
            runtime.last_accepted_source_sim_ms = snapshot.source_sim_ms
    result = runtime.diagnostics.evaluate(runtime.observations, diagnostic_sim)
    previous_findings = runtime.finding_map
    current_findings = {finding.occurrence_id: finding for finding in result.findings}
    changed = [
        finding
        for finding in result.findings
        if previous_findings.get(finding.occurrence_id) != finding
    ]
    new_diagnostic_events = list(result.events[len(runtime.diagnostic_events) :])
    runtime.finding_map = current_findings
    runtime.diagnostic_events = list(result.events)

    terminal = runtime.simulation.state.terminal
    outcome = _observed_outcome(snapshot, terminal)
    if outcome is None:
        outcome = runtime.observed_outcome

    events: list[PendingEvent] = []
    for transition in transitions:
        events.append(
            PendingEvent(
                payload=StageChangedPayload(
                    from_stage=transition.from_stage, to_stage=transition.to_stage
                ),
                sim_ms=transition.sim_ms,
                visibility="PRIVATE",
            )
        )
    if snapshot is not None:
        events.append(
            PendingEvent(
                payload=TelemetryReceivedPayload(
                    source_sequence=snapshot.source_sequence,
                    source_sim_ms=snapshot.source_sim_ms,
                    delivered_sim_ms=snapshot.delivered_sim_ms,
                    reported_stage=snapshot.reported_stage,
                    heartbeat=snapshot.heartbeat,
                    terminal_report=snapshot.terminal_report,
                ),
                sim_ms=snapshot.delivered_sim_ms,
            )
        )
    for event in new_diagnostic_events:
        events.append(PendingEvent(payload=_diagnostic_payload(event), sim_ms=event.sim_ms))

    # The assessment of this tick goes after its findings and before SESSION_FINISHED,
    # and only when the published body changed since the last stored one.
    assessment: dict[str, Any] | None = result.to_assessment_body().model_dump(mode="json")
    if assessment != runtime.last_assessment:
        events.append(
            PendingEvent(payload=AssessmentChangedPayload.model_validate(assessment), sim_ms=sim_ms)
        )
    else:
        assessment = None

    state = runtime.simulation.state
    truth_internal: str | None = None
    truth_failure: str | None = None
    truth_installed: str | None = None
    stop_reason: str | None = None
    if terminal:
        truth_internal = state.stage.value
        failure = state.failure_reason
        truth_failure = failure.value if failure is not None else None
        if state.stage is OtaStage.COMPLETED:
            truth_installed = runtime.target_version
        stop_reason = truth_failure or state.stage.value
        events.append(
            PendingEvent(
                payload=SessionFinishedPayload(observed_outcome=outcome),
                sim_ms=sim_ms,
            )
        )

    completed_version: str | None = None
    completed_vehicle_id: UUID | None = None
    if (
        snapshot is not None
        and snapshot.terminal_report
        and snapshot.reported_stage is OtaStage.COMPLETED
    ):
        completed_version = snapshot.reported_version
        completed_vehicle_id = runtime.vehicle_id

    sim_memory = runtime.simulation.export_memory()
    delivery_memory = runtime.sequencer.export_memory()
    diagnostic_memory = runtime.diagnostics.export_memory()
    return TickPlan(
        sim_ms=sim_ms,
        events=events,
        transition_count=len(transitions),
        telemetry=snapshot,
        changed_findings=changed,
        sim_state=sim_memory.model_dump(mode="json"),
        delivery_state=delivery_memory.model_dump(mode="json"),
        rule_memory=diagnostic_memory.model_dump(mode="json"),
        last_source_sequence=runtime.sequencer.last_sequence,
        terminal=terminal,
        observed_outcome=outcome if terminal else None,
        stop_reason=stop_reason,
        truth_internal_outcome=truth_internal,
        truth_failure_reason=truth_failure,
        truth_installed_version=truth_installed,
        completed_version=completed_version,
        completed_vehicle_id=completed_vehicle_id,
        assessment=assessment,
    )


def plan_initial(runtime: SessionRuntime) -> TickPlan:
    return _plan_for_tick(runtime, initial=True)


def plan_next_tick(runtime: SessionRuntime) -> TickPlan:
    return _plan_for_tick(runtime, initial=False)


async def _reserve(
    conn: AsyncConnection,
    session_id: UUID,
    owner_epoch: int,
    *,
    previous_sim_ms: int,
    new_sim_ms: int,
    event_count: int,
    expected_speed: str,
) -> int:
    """The first statement of a tick: conditional cursor reservation."""

    reserved = (
        await conn.execute(
            text(
                "UPDATE runner.runner_states "
                "SET sim_ms = :new_sim_ms, last_event_id = last_event_id + :event_count "
                "WHERE session_id = :session_id AND owner_epoch = :epoch "
                "AND sim_ms = :previous_sim_ms AND runner_state = 'RUNNING' "
                "AND speed = :expected_speed "
                "RETURNING last_event_id"
            ),
            {
                "session_id": session_id,
                "epoch": owner_epoch,
                "previous_sim_ms": previous_sim_ms,
                "new_sim_ms": new_sim_ms,
                "event_count": event_count,
                "expected_speed": expected_speed,
            },
        )
    ).scalar_one_or_none()
    if reserved is None:
        raise TickRejected()
    return int(reserved)


class TickRejected(RuntimeError):
    """The conditional runner-state update matched no row."""


async def _insert_telemetry(
    conn: AsyncConnection, session_id: UUID, snapshot: ObservedSnapshot
) -> None:
    await conn.execute(
        text(
            "INSERT INTO observed.telemetry_samples "
            "(session_id, source_sequence, source_sim_ms, delivered_sim_ms, heartbeat, "
            "terminal_report, reported_stage, retained_bytes, package_size_bytes, "
            "displayed_progress_pct, throughput_mbps, connected, retries, latency_ms, "
            "storage_available_bytes, reported_version, target_version, failure_code) "
            "VALUES (:session_id, :source_sequence, :source_sim_ms, :delivered_sim_ms, "
            ":heartbeat, :terminal_report, :reported_stage, :retained_bytes, "
            ":package_size_bytes, :displayed_progress_pct, :throughput_mbps, :connected, "
            ":retries, :latency_ms, :storage_available_bytes, :reported_version, "
            ":target_version, :failure_code)"
        ),
        {
            "session_id": session_id,
            "source_sequence": snapshot.source_sequence,
            "source_sim_ms": snapshot.source_sim_ms,
            "delivered_sim_ms": snapshot.delivered_sim_ms,
            "heartbeat": snapshot.heartbeat,
            "terminal_report": snapshot.terminal_report,
            "reported_stage": snapshot.reported_stage.value,
            "retained_bytes": snapshot.retained_bytes,
            "package_size_bytes": snapshot.package_size_bytes,
            "displayed_progress_pct": snapshot.displayed_progress_pct,
            "throughput_mbps": snapshot.throughput_mbps,
            "connected": snapshot.connected,
            "retries": snapshot.retries,
            "latency_ms": snapshot.latency_ms,
            "storage_available_bytes": snapshot.storage_available_bytes,
            "reported_version": snapshot.reported_version,
            "target_version": snapshot.target_version,
            "failure_code": snapshot.failure_code.value if snapshot.failure_code else None,
        },
    )


async def _upsert_findings(
    conn: AsyncConnection, session_id: UUID, findings: list[Finding]
) -> None:
    for finding in findings:
        await conn.execute(
            text(
                "INSERT INTO observed.findings "
                "(session_id, occurrence_id, code, scope, classification, severity, "
                "evidence_grade, status, status_reason, first_seen_sim_ms, detected_sim_ms, "
                "last_seen_sim_ms, resolved_sim_ms, resolution, sample_refs, compared_values, "
                "threshold, suggested_next_check, uncertainty, evidence_history) "
                "VALUES (:session_id, :occurrence_id, :code, :scope, :classification, "
                ":severity, :evidence_grade, :status, :status_reason, :first_seen_sim_ms, "
                ":detected_sim_ms, :last_seen_sim_ms, :resolved_sim_ms, :resolution, "
                "CAST(:sample_refs AS jsonb), CAST(:compared_values AS jsonb), :threshold, "
                ":suggested_next_check, :uncertainty, CAST(:evidence_history AS jsonb)) "
                "ON CONFLICT (session_id, occurrence_id) DO UPDATE SET "
                "status = EXCLUDED.status, status_reason = EXCLUDED.status_reason, "
                "last_seen_sim_ms = EXCLUDED.last_seen_sim_ms, "
                "resolved_sim_ms = EXCLUDED.resolved_sim_ms, "
                "resolution = EXCLUDED.resolution, sample_refs = EXCLUDED.sample_refs, "
                "compared_values = EXCLUDED.compared_values, "
                "evidence_history = EXCLUDED.evidence_history"
            ),
            {
                "session_id": session_id,
                "occurrence_id": finding.occurrence_id,
                "code": finding.code,
                "scope": finding.scope,
                "classification": finding.classification.value,
                "severity": finding.severity.value,
                "evidence_grade": finding.evidence_grade.value,
                "status": finding.status.value,
                "status_reason": finding.status_reason,
                "first_seen_sim_ms": finding.first_seen_sim_ms,
                "detected_sim_ms": finding.detected_sim_ms,
                "last_seen_sim_ms": finding.last_seen_sim_ms,
                "resolved_sim_ms": finding.resolved_sim_ms,
                "resolution": finding.resolution.value if finding.resolution else None,
                "sample_refs": _json(list(finding.sample_refs)),
                "compared_values": _json(finding.model_dump(mode="json")["compared_values"]),
                "threshold": finding.threshold,
                "suggested_next_check": finding.suggested_next_check,
                "uncertainty": finding.uncertainty,
                "evidence_history": _json(finding.model_dump(mode="json")["evidence_history"]),
            },
        )


async def _insert_transitions(
    conn: AsyncConnection,
    session_id: UUID,
    runtime: SessionRuntime,
    plan: TickPlan,
    first_event_id: int,
) -> None:
    transitions = list(runtime.simulation.transitions)[-plan.transition_count :]
    for index, transition in enumerate(transitions):
        await conn.execute(
            text(
                "INSERT INTO private.state_transitions "
                "(session_id, event_id, sim_ms, from_stage, to_stage, reason) "
                "VALUES (:session_id, :event_id, :sim_ms, :from_stage, :to_stage, :reason)"
            ),
            {
                "session_id": session_id,
                "event_id": first_event_id + index,
                "sim_ms": transition.sim_ms,
                "from_stage": transition.from_stage.value,
                "to_stage": transition.to_stage.value,
                "reason": transition.reason,
            },
        )


async def _write_checkpoint(
    conn: AsyncConnection,
    runtime: SessionRuntime,
    plan: TickPlan,
    last_event_id: int,
) -> None:
    await conn.execute(
        text(
            "UPDATE private.session_checkpoints SET sim_ms = :sim_ms, "
            "last_event_id = :last_event_id, last_source_sequence = :last_source_sequence, "
            "state_schema_version = :state_schema_version, sim_state = CAST(:sim_state AS jsonb), "
            "rng_state = CAST(:rng_state AS jsonb), "
            "delivery_state = CAST(:delivery_state AS jsonb), "
            "rule_memory = CAST(:rule_memory AS jsonb) WHERE session_id = :session_id"
        ),
        {
            "session_id": runtime.session_id,
            "sim_ms": plan.sim_ms,
            "last_event_id": last_event_id,
            "last_source_sequence": plan.last_source_sequence,
            "state_schema_version": CHECKPOINT_SCHEMA_VERSION,
            "sim_state": _json(plan.sim_state),
            "rng_state": _json(plan.sim_state["rng_state"]),
            "delivery_state": _json(plan.delivery_state),
            "rule_memory": _json(plan.rule_memory),
        },
    )


async def _commit_plan(
    conn: AsyncConnection,
    runtime: SessionRuntime,
    plan: TickPlan,
    reserved: int,
) -> WrittenTick:
    event_count = len(plan.events)
    first_event_id = reserved - event_count + 1
    from ota_sim.persistence.events import append_event

    for index, event in enumerate(plan.events):
        await append_event(
            conn,
            runtime.session_id,
            event.payload,
            event_id=first_event_id + index,
            sim_ms=event.sim_ms,
            visibility=event.visibility,
        )
    if plan.transition_count:
        await _insert_transitions(conn, runtime.session_id, runtime, plan, first_event_id)
    if plan.telemetry is not None:
        await _insert_telemetry(conn, runtime.session_id, plan.telemetry)
    if plan.changed_findings:
        await _upsert_findings(conn, runtime.session_id, plan.changed_findings)
    if plan.completed_version is not None and plan.completed_vehicle_id is not None:
        await conn.execute(
            text(
                "UPDATE observed.vehicles SET last_confirmed_version = :version "
                "WHERE id = :vehicle_id"
            ),
            {"version": plan.completed_version, "vehicle_id": plan.completed_vehicle_id},
        )
    if plan.observed_outcome is not None and plan.observed_outcome != runtime.observed_outcome:
        await conn.execute(
            text(
                "UPDATE observed.session_summaries SET observed_outcome = :outcome "
                "WHERE session_id = :session_id"
            ),
            {"outcome": plan.observed_outcome, "session_id": runtime.session_id},
        )
    if plan.terminal:
        installed = plan.truth_installed_version
        await conn.execute(
            text(
                "UPDATE private.session_truth SET internal_outcome = :outcome, "
                "failure_reason = :failure_reason, "
                "installed_version = COALESCE(:installed, installed_version) "
                "WHERE session_id = :session_id AND internal_outcome = 'PENDING'"
            ),
            {
                "outcome": plan.truth_internal_outcome,
                "failure_reason": plan.truth_failure_reason,
                "installed": installed,
                "session_id": runtime.session_id,
            },
        )
        await conn.execute(
            text(
                "UPDATE runner.runner_states SET runner_state = 'FINISHED', "
                "stop_reason = :stop_reason, finished_at = now(), pause_reason = NULL "
                "WHERE session_id = :session_id AND owner_epoch = :epoch "
                "AND sim_ms = :sim_ms AND runner_state = 'RUNNING'"
            ),
            {
                "session_id": runtime.session_id,
                "epoch": runtime.owner_epoch,
                "sim_ms": plan.sim_ms,
                "stop_reason": plan.stop_reason,
            },
        )
    await _write_checkpoint(conn, runtime, plan, reserved)
    # In-memory cursor/state are only adopted after the transaction commits.
    runtime.runner = runtime.runner.model_copy(
        update={
            "sim_ms": plan.sim_ms,
            "last_event_id": reserved,
            "state": RunnerStatus.FINISHED if plan.terminal else RunnerStatus.RUNNING,
            "stop_reason": plan.stop_reason if plan.terminal else runtime.runner.stop_reason,
            "finished_at": runtime.runner.finished_at,
        }
    )
    runtime.observed_outcome = plan.observed_outcome or runtime.observed_outcome
    runtime.last_source_sequence = plan.last_source_sequence
    if plan.assessment is not None:
        runtime.last_assessment = plan.assessment
    return WrittenTick(last_event_id=reserved, finished=plan.terminal)


async def start_session_transaction(
    pool: ApplicationPool,
    *,
    session_id: UUID,
    owner_epoch: int,
    limits: Limits | None = None,
) -> LoadedRuntime:
    """CREATED -> RUNNING plus t=0 report/events/findings/checkpoint, one transaction."""

    limits = limits or Limits()
    async with pool.begin() as conn:
        owner = (
            await conn.execute(text("SELECT epoch FROM runner.runner_ownership FOR SHARE"))
        ).scalar_one_or_none()
        if owner is None or int(owner) != owner_epoch:
            raise StaleOwner()
        row = (
            (
                await conn.execute(
                    text(
                        "SELECT * FROM runner.runner_states "
                        "WHERE session_id = :session_id FOR UPDATE"
                    ),
                    {"session_id": session_id},
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise SessionNotFound()
        state = RunnerState.from_row(row)
        if state.state is RunnerStatus.RUNNING and state.owner_epoch == owner_epoch:
            return LoadedRuntime(runner=state, runtime=None)
        if state.state is not RunnerStatus.CREATED:
            raise SessionConflict(state.state)
        if not await event_log_fits(conn, session_id, state.last_event_id):
            # A damaged cursor must be refused before any event is appended: the
            # generic unique-key error would otherwise be an unreadable-row 500.
            raise SessionConflict(RunnerStatus.CREATED, ("cancel",))
        await _acquire_limit_lock(conn)
        running = await _running_session_count(conn)
        if running >= limits.max_live_sessions:
            raise _live_limit(limits, running)
        session = (
            (
                await conn.execute(
                    text(
                        "SELECT s.vehicle_id, s.policy_hash, s.starting_version, s.target_version, "
                        "v.synthetic_code, v.profile FROM runner.update_sessions s "
                        "JOIN observed.vehicles v ON v.id = s.vehicle_id WHERE s.id = :session_id"
                    ),
                    {"session_id": session_id},
                )
            )
            .mappings()
            .first()
        )
        config_row = (
            (
                await conn.execute(
                    text(
                        "SELECT config, seed, config_schema_version "
                        "FROM private.simulation_configs WHERE session_id = :session_id"
                    ),
                    {"session_id": session_id},
                )
            )
            .mappings()
            .first()
        )
        if session is None or config_row is None:
            raise StateUnreadable("session config is missing")
        policy = await _load_session_policy(conn, str(session["policy_hash"]))
        # Read the bundle barrier once, here; the runtime keeps it for every tick.
        barrier_sim_ms = await barrier_second(conn, session_id)
        if int(config_row["config_schema_version"]) != CONFIG_SCHEMA_VERSION:
            raise StateUnreadable("policy or config version does not match")
        try:
            config = SimulationConfig.model_validate(config_row["config"])
            if config.seed != int(config_row["seed"]):
                raise StateUnreadable("seed mismatch")
            runtime = new_runtime(
                session_id=session_id,
                vehicle_id=session["vehicle_id"],
                vehicle_code=session["synthetic_code"],
                vehicle_profile=session["profile"],
                starting_version=session["starting_version"],
                target_version=session["target_version"],
                config=config,
                policy=policy,
                owner_epoch=owner_epoch,
                speed=state.speed,
                started_at=datetime.now(UTC),
                barrier_sim_ms=barrier_sim_ms,
            )
        except StateUnreadable:
            raise
        except Exception as error:
            raise StateUnreadable(
                f"initial runtime could not be built: {type(error).__name__}"
            ) from error

        from ota_sim.persistence.events import append_event

        plan = plan_initial(runtime)
        budget = event_budget(state.last_event_id, 1 + len(plan.events), limits.max_event_rows)
        if budget == "finish_instead":
            # Even the start events do not fit below the reserved row: the session
            # ends as RESOURCE_LIMIT without starting its clock or a checkpoint.
            current = await read_observed_outcome(conn, session_id)
            event_id, outcome = await write_resource_limit(
                conn,
                session_id=session_id,
                sim_ms=0,
                last_event_id=state.last_event_id,
                resource="event_rows",
                limit=limits.max_event_rows,
                current_outcome=current,
            )
            await conn.execute(
                text(
                    "UPDATE runner.runner_states SET owner_epoch = :epoch "
                    "WHERE session_id = :session_id"
                ),
                {"epoch": owner_epoch, "session_id": session_id},
            )
            finished = state.model_copy(
                update={
                    "state": RunnerStatus.FINISHED,
                    "stop_reason": "RESOURCE_LIMIT",
                    "pause_reason": None,
                    "finished_at": datetime.now(UTC),
                    "last_event_id": event_id,
                    "owner_epoch": owner_epoch,
                }
            )
            runtime.observed_outcome = outcome
            return LoadedRuntime(runner=finished, runtime=None)

        now = runtime.runner.started_at
        await conn.execute(
            text(
                "UPDATE runner.runner_states SET runner_state = 'RUNNING', "
                "owner_epoch = :epoch, sim_ms = 0, pause_reason = NULL, started_at = :now "
                "WHERE session_id = :session_id AND runner_state = 'CREATED'"
            ),
            {"session_id": session_id, "epoch": owner_epoch, "now": now},
        )
        await append_event(
            conn,
            session_id,
            SessionStartedPayloadV2(speed=state.speed, engine_version=ENGINE_VERSION),
            sim_ms=0,
        )
        reserved = await _reserve(
            conn,
            session_id,
            owner_epoch,
            previous_sim_ms=0,
            new_sim_ms=0,
            event_count=len(plan.events),
            expected_speed="instant" if state.speed == "instant" else str(state.speed),
        )
        await conn.execute(
            text(
                "INSERT INTO private.session_checkpoints "
                "(session_id, sim_ms, last_event_id, last_source_sequence, state_schema_version, "
                "sim_state, rng_state, delivery_state, rule_memory) "
                "VALUES (:session_id, :sim_ms, :last_event_id, :last_source_sequence, 1, "
                "CAST(:sim_state AS jsonb), CAST(:rng_state AS jsonb), "
                "CAST(:delivery_state AS jsonb), CAST(:rule_memory AS jsonb))"
            ),
            {
                "session_id": session_id,
                "sim_ms": plan.sim_ms,
                "last_event_id": reserved,
                "last_source_sequence": plan.last_source_sequence,
                "sim_state": _json(plan.sim_state),
                "rng_state": _json(plan.sim_state["rng_state"]),
                "delivery_state": _json(plan.delivery_state),
                "rule_memory": _json(plan.rule_memory),
            },
        )
        await _commit_plan(conn, runtime, plan, reserved)
        runtime.runner = runtime.runner.model_copy(
            update={"sim_ms": plan.sim_ms, "last_event_id": reserved}
        )
        if budget == "finish_after" and not plan.terminal:
            # The start reached N-1 while the session is alive: use the reserved
            # row in the same transaction and return the real FINISHED state.
            event_id, outcome = await write_resource_limit(
                conn,
                session_id=session_id,
                sim_ms=runtime.sim_ms,
                last_event_id=reserved,
                resource="event_rows",
                limit=limits.max_event_rows,
                current_outcome=runtime.observed_outcome,
            )
            runtime.runner = runtime.runner.model_copy(
                update={
                    "state": RunnerStatus.FINISHED,
                    "stop_reason": "RESOURCE_LIMIT",
                    "pause_reason": None,
                    "finished_at": datetime.now(UTC),
                    "last_event_id": event_id,
                }
            )
            runtime.observed_outcome = outcome
            return LoadedRuntime(runner=runtime.runner, runtime=None)
        return LoadedRuntime(runner=runtime.runner, runtime=runtime)


async def resume_session_transaction(
    pool: ApplicationPool,
    *,
    session_id: UUID,
    owner_epoch: int,
    limits: Limits | None = None,
) -> RunnerState:
    """A paused session becomes RUNNING again; RUNNING is unchanged 200."""

    limits = limits or Limits()
    async with pool.begin() as conn:
        owner = (
            await conn.execute(text("SELECT epoch FROM runner.runner_ownership FOR SHARE"))
        ).scalar_one_or_none()
        if owner is None or int(owner) != owner_epoch:
            raise StaleOwner()
        row = (
            (
                await conn.execute(
                    text(
                        "SELECT * FROM runner.runner_states "
                        "WHERE session_id = :session_id FOR UPDATE"
                    ),
                    {"session_id": session_id},
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise SessionNotFound()
        state = RunnerState.from_row(row)
        if state.state is RunnerStatus.RUNNING:
            if state.owner_epoch != owner_epoch:
                raise StaleOwner()
            return state
        if state.state not in {RunnerStatus.OPERATOR_PAUSED, RunnerStatus.RESTART_PAUSED}:
            raise SessionConflict(state.state)
        await _acquire_limit_lock(conn)
        running = await _running_session_count(conn)
        if running >= limits.max_live_sessions:
            raise _live_limit(limits, running)
        from ota_sim.persistence.events import append_event

        if not await event_log_fits(conn, session_id, int(row["last_event_id"])):
            # The event log cannot accept a SESSION_RESUMED id. Accept the resume
            # call, but leave the session taken out with the unreadable reason and
            # write no event into a log whose numbers do not fit.
            await conn.execute(
                text(
                    "UPDATE runner.runner_states SET runner_state = 'RESTART_PAUSED', "
                    "pause_reason = 'STATE_UNREADABLE' WHERE session_id = :session_id"
                ),
                {"session_id": session_id},
            )
            if state.state is not RunnerStatus.RESTART_PAUSED:
                emit_runner_log(
                    "paused",
                    session_id=session_id,
                    sim_ms=state.sim_ms,
                    reason=RestartReason.STATE_UNREADABLE.value,
                    error=StateUnreadable("event cursor mismatch"),
                )
            return state.model_copy(
                update={
                    "state": RunnerStatus.RESTART_PAUSED,
                    "pause_reason": RestartReason.STATE_UNREADABLE.value,
                }
            )
        budget = event_budget(state.last_event_id, 1, limits.max_event_rows)
        current = await read_observed_outcome(conn, session_id)
        if budget == "finish_instead":
            event_id, _outcome = await write_resource_limit(
                conn,
                session_id=session_id,
                sim_ms=state.sim_ms,
                last_event_id=state.last_event_id,
                resource="event_rows",
                limit=limits.max_event_rows,
                current_outcome=current,
            )
            return state.model_copy(
                update={
                    "state": RunnerStatus.FINISHED,
                    "stop_reason": "RESOURCE_LIMIT",
                    "pause_reason": None,
                    "finished_at": datetime.now(UTC),
                    "last_event_id": event_id,
                }
            )
        await conn.execute(
            text(
                "UPDATE runner.runner_states SET runner_state = 'RUNNING', "
                "owner_epoch = :epoch, pause_reason = NULL WHERE session_id = :session_id"
            ),
            {"session_id": session_id, "epoch": owner_epoch},
        )
        record = await append_event(
            conn,
            session_id,
            SessionResumedPayloadV2(speed=state.speed, engine_version=ENGINE_VERSION),
            sim_ms=state.sim_ms,
        )
        resumed = state.model_copy(
            update={
                "state": RunnerStatus.RUNNING,
                "owner_epoch": owner_epoch,
                "pause_reason": None,
                "last_event_id": record.event_id,
            }
        )
        if budget == "finish_after":
            event_id, _outcome = await write_resource_limit(
                conn,
                session_id=session_id,
                sim_ms=state.sim_ms,
                last_event_id=record.event_id,
                resource="event_rows",
                limit=limits.max_event_rows,
                current_outcome=current,
            )
            return resumed.model_copy(
                update={
                    "state": RunnerStatus.FINISHED,
                    "stop_reason": "RESOURCE_LIMIT",
                    "pause_reason": None,
                    "finished_at": datetime.now(UTC),
                    "last_event_id": event_id,
                }
            )
        return resumed


class StaleOwner(RuntimeError):
    pass


class SessionNotFound(RuntimeError):
    pass


class SessionConflict(RuntimeError):
    """A command does not fit the current state; a 409 names state and allowed commands."""

    def __init__(
        self,
        state: RunnerStatus | None = None,
        allowed: tuple[str, ...] | None = None,
    ) -> None:
        super().__init__("session state conflict")
        self.state = state
        self.allowed = (
            tuple(allowed) if allowed is not None else allowed_commands(state) if state else ()
        )


class LimitExceeded(RuntimeError):
    """A configured limit rejected a create/start/resume before anything was written."""

    def __init__(self, limit: str, limit_value: int, current: int, action: str) -> None:
        super().__init__(f"{limit} limit reached")
        self.limit = limit
        self.limit_value = limit_value
        self.current = current
        self.action = action


async def _acquire_limit_lock(conn: AsyncConnection) -> None:
    """Serialize creation/start/resume limit counts inside the command transaction.

    A fixed transaction advisory lock is taken after the ownership lock (and, for
    start/resume, after the session row): commands already hold their session row,
    a tick holds only that row and never takes this lock, and a takeover waits for
    ownership before taking any session row.  Hence there is no lock cycle.
    """

    await conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LIMIT_LOCK_KEY})


async def _running_session_count(conn: AsyncConnection) -> int:
    return int(
        (
            await conn.execute(
                text("SELECT count(*) FROM runner.runner_states WHERE runner_state = 'RUNNING'")
            )
        ).scalar_one()
    )


def _live_limit(limits: Limits, current: int) -> LimitExceeded:
    return LimitExceeded(
        "live_sessions",
        limits.max_live_sessions,
        current,
        "Pause or cancel a running session before starting or resuming another.",
    )


def _observations_from_rows(rows: list[Any], *, code: str, profile: str) -> list[ObservedSnapshot]:
    snapshots: list[ObservedSnapshot] = []
    for row in rows:
        snapshots.append(
            ObservedSnapshot(
                vehicle_id=code,
                vehicle_profile=profile,
                reported_stage=row["reported_stage"],
                retained_bytes=int(row["retained_bytes"]),
                package_size_bytes=int(row["package_size_bytes"]),
                displayed_progress_pct=row["displayed_progress_pct"],
                throughput_mbps=row["throughput_mbps"],
                connected=bool(row["connected"]),
                retries=int(row["retries"]),
                storage_available_bytes=int(row["storage_available_bytes"]),
                latency_ms=int(row["latency_ms"]) if row["latency_ms"] is not None else None,
                reported_version=row["reported_version"],
                target_version=row["target_version"],
                failure_code=row["failure_code"],
                source_sequence=int(row["source_sequence"]),
                source_sim_ms=int(row["source_sim_ms"]),
                delivered_sim_ms=int(row["delivered_sim_ms"]),
                heartbeat=bool(row["heartbeat"]),
                terminal_report=bool(row["terminal_report"]),
            )
        )
    return snapshots


def _accepted_only(reports: list[ObservedSnapshot]) -> list[ObservedSnapshot]:
    seen: set[int] = set()
    max_sequence = 0
    max_source = -1
    accepted: list[ObservedSnapshot] = []
    for report in reports:
        if report.source_sequence in seen:
            continue
        seen.add(report.source_sequence)
        if report.source_sequence <= max_sequence or report.source_sim_ms < max_source:
            continue
        accepted.append(report)
        max_sequence = report.source_sequence
        max_source = report.source_sim_ms
    return accepted


def _diagnostic_events(rows: list[Any]) -> list[DiagnosticEvent]:
    events: list[DiagnosticEvent] = []
    for row in rows:
        if row["event_type"] not in _DIAGNOSTIC_EVENT_TYPES:
            continue
        payload = row["payload"]
        if not isinstance(payload, dict):
            raise StateUnreadable("diagnostic event payload is not an object")
        events.append(
            DiagnosticEvent(
                event_index=len(events),
                event_type=row["event_type"],
                sim_ms=int(row["sim_ms"]),
                code=payload["code"],
                occurrence_id=payload["occurrence_id"],
                status_after=payload["status_after"],
                evidence=payload["evidence"],
            )
        )
    return events


async def load_runtime(
    pool: ApplicationPool,
    session_id: UUID,
    *,
    expected_epoch: int,
) -> LoadedRuntime:
    """Read a session back in the required order and restore all engines.

    The first statement locks the runner-state row alone; the remaining reads are
    later statements in READ COMMITTED. Actual CHECK failures mean the state is
    unreadable and the caller should pause with STATE_UNREADABLE.
    """

    async with app_transaction(pool) as conn:
        row = (
            (
                await conn.execute(
                    text(
                        "SELECT * FROM runner.runner_states "
                        "WHERE session_id = :session_id FOR UPDATE"
                    ),
                    {"session_id": session_id},
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise SessionNotFound()
        try:
            runner = RunnerState.from_row(row)
        except Exception as error:
            raise StateUnreadable("runner state row is invalid") from error
        if runner.state is not RunnerStatus.RUNNING:
            return LoadedRuntime(runner=runner, runtime=None)
        if runner.owner_epoch != expected_epoch:
            return LoadedRuntime(runner=runner, runtime=None)
        checkpoint = (
            (
                await conn.execute(
                    text(
                        "SELECT * FROM private.session_checkpoints WHERE session_id = :session_id"
                    ),
                    {"session_id": session_id},
                )
            )
            .mappings()
            .first()
        )
        if checkpoint is None:
            raise StateUnreadable("checkpoint is missing")
        if int(checkpoint["state_schema_version"]) != CHECKPOINT_SCHEMA_VERSION:
            raise StateUnreadable("checkpoint schema version is unknown")
        if int(checkpoint["sim_ms"]) != runner.sim_ms:
            raise StateUnreadable("checkpoint clock differs from runner state")
        if int(checkpoint["last_event_id"]) > runner.last_event_id:
            raise StateUnreadable("checkpoint event cursor is ahead of runner state")
        if int(checkpoint["last_source_sequence"]) < 0:
            raise StateUnreadable("checkpoint source cursor is invalid")
        session = (
            (
                await conn.execute(
                    text(
                        "SELECT s.vehicle_id, s.policy_hash, s.starting_version, s.target_version, "
                        "v.synthetic_code, v.profile FROM runner.update_sessions s "
                        "JOIN observed.vehicles v ON v.id = s.vehicle_id WHERE s.id = :session_id"
                    ),
                    {"session_id": session_id},
                )
            )
            .mappings()
            .first()
        )
        config_row = (
            (
                await conn.execute(
                    text(
                        "SELECT config, seed, config_schema_version "
                        "FROM private.simulation_configs WHERE session_id = :session_id"
                    ),
                    {"session_id": session_id},
                )
            )
            .mappings()
            .first()
        )
        if session is None or config_row is None:
            raise StateUnreadable("session configuration is missing")
        policy = await _load_session_policy(conn, str(session["policy_hash"]))
        if int(config_row["config_schema_version"]) != CONFIG_SCHEMA_VERSION:
            raise StateUnreadable("config schema version is unknown")
        try:
            config = SimulationConfig.model_validate(config_row["config"])
        except Exception as error:
            raise StateUnreadable("simulation configuration is invalid") from error
        if config.seed != int(config_row["seed"]):
            raise StateUnreadable("simulation seed differs from its configuration")

        event_stats = (
            (
                await conn.execute(
                    text(
                        "SELECT COALESCE(MAX(event_id), 0) AS max_id, COUNT(*) AS count, "
                        "COUNT(*) FILTER (WHERE public_id IS NOT NULL) AS public_count, "
                        "COALESCE(MAX(public_id), 0) AS max_public_id, "
                        "COALESCE(MIN(public_id), 0) AS min_public_id "
                        "FROM runner.session_events WHERE session_id = :session_id"
                    ),
                    {"session_id": session_id},
                )
            )
            .mappings()
            .one()
        )
        max_event_id = int(event_stats["max_id"])
        event_count = int(event_stats["count"])
        if max_event_id != runner.last_event_id or event_count != max_event_id:
            raise StateUnreadable("event cursor does not match the contiguous event log")
        last_public_id = int(row["last_public_id"])
        public_count = int(event_stats["public_count"])
        if (
            public_count != last_public_id
            or int(event_stats["max_public_id"]) != last_public_id
            or (public_count > 0 and int(event_stats["min_public_id"]) != 1)
        ):
            raise StateUnreadable("public event numbers do not match the runner cursor")
        out_of_order = int(
            (
                await conn.execute(
                    text(
                        "SELECT count(*) FROM ("
                        "SELECT public_id, row_number() OVER (ORDER BY event_id) AS expected "
                        "FROM runner.session_events WHERE session_id = :session_id "
                        "AND public_id IS NOT NULL"
                        ") AS numbered WHERE public_id <> expected"
                    ),
                    {"session_id": session_id},
                )
            ).scalar_one()
        )
        if out_of_order:
            raise StateUnreadable("public event numbers do not follow the internal order")
        event_rows = (
            (
                await conn.execute(
                    text(
                        "SELECT event_id, event_type, payload, sim_ms FROM runner.session_events "
                        "WHERE session_id = :session_id ORDER BY event_id"
                    ),
                    {"session_id": session_id},
                )
            )
            .mappings()
            .all()
        )
        diagnostic_events = _diagnostic_events(list(event_rows))
        last_assessment_row = (
            await conn.execute(
                text(
                    "SELECT payload FROM runner.session_events "
                    "WHERE session_id = :session_id AND event_type = 'ASSESSMENT_CHANGED' "
                    "ORDER BY public_id DESC LIMIT 1"
                ),
                {"session_id": session_id},
            )
        ).scalar_one_or_none()
        if last_assessment_row is None:
            last_assessment = None
        elif isinstance(last_assessment_row, dict):
            last_assessment = last_assessment_row
        else:
            raise StateUnreadable("stored assessment payload is not an object")

        transition_rows = (
            (
                await conn.execute(
                    text(
                        "SELECT event_id, sim_ms, from_stage, to_stage, reason "
                        "FROM private.state_transitions WHERE session_id = :session_id "
                        "ORDER BY event_id"
                    ),
                    {"session_id": session_id},
                )
            )
            .mappings()
            .all()
        )
        report_rows = (
            (
                await conn.execute(
                    text(
                        "SELECT * FROM observed.telemetry_samples WHERE session_id = :session_id "
                        "AND delivered_sim_ms <= :sim_ms "
                        "ORDER BY delivered_sim_ms, source_sequence, source_sim_ms"
                    ),
                    {"session_id": session_id, "sim_ms": runner.sim_ms},
                )
            )
            .mappings()
            .all()
        )
        reports = _observations_from_rows(
            list(report_rows), code=session["synthetic_code"], profile=session["profile"]
        )
        accepted_reports = _accepted_only(reports)
        finding_rows = (
            (
                await conn.execute(
                    text("SELECT * FROM observed.findings WHERE session_id = :session_id"),
                    {"session_id": session_id},
                )
            )
            .mappings()
            .all()
        )
        summary = (
            await conn.execute(
                text(
                    "SELECT observed_outcome FROM observed.session_summaries "
                    "WHERE session_id = :session_id"
                ),
                {"session_id": session_id},
            )
        ).scalar_one_or_none()
        if summary is None:
            raise StateUnreadable("session summary is missing")
        try:
            simulation = SimulationEngine.restore(
                config,
                checkpoint["sim_state"],
                transitions=list(transition_rows),
                reports=accepted_reports,
            )
            sequencer = ObservationSequencer.restore(checkpoint["delivery_state"])
            if len(accepted_reports) != sequencer.delivered_count:
                raise StateUnreadable("accepted report count differs from the delivery memory")
            # The live engine only ever ingested accepted reports. Late audit rows that
            # are stored without reaching it must not change its write-only counters on
            # restore; restore itself still applies the same acceptance rule for every
            # row list a caller supplies.
            diagnostics = DiagnosticEngine.restore(
                policy,
                checkpoint["rule_memory"],
                reports=accepted_reports,
                findings=list(finding_rows),
                events=diagnostic_events,
            )
        except StateUnreadable:
            raise
        except Exception as error:
            raise StateUnreadable(f"engine restore failed: {type(error).__name__}") from error

        if simulation.export_memory().model_dump(mode="json") != checkpoint["sim_state"]:
            raise StateUnreadable("restored simulation memory does not match the checkpoint")
        if sequencer.export_memory().model_dump(mode="json") != checkpoint["delivery_state"]:
            raise StateUnreadable("restored delivery memory does not match the checkpoint")
        exported_rule_memory = diagnostics.export_memory().model_dump(mode="json")
        stored_rule_memory = checkpoint["rule_memory"]
        if isinstance(stored_rule_memory, dict) and stored_rule_memory.get("memory_version") == 1:
            # A version 1 checkpoint was written before the low-rate pattern start
            # existed.  Compare it in its own form; the restored version 2 memory is
            # converted back only for this equality check.  A changed or damaged
            # version 1 checkpoint still differs and is refused.
            comparable = dict(exported_rule_memory)
            comparable["memory_version"] = 1
            comparable.pop("low_pattern_start_sim_ms", None)
            memory_matches = comparable == stored_rule_memory
        else:
            memory_matches = exported_rule_memory == stored_rule_memory
        if not memory_matches:
            raise StateUnreadable("restored diagnostic memory does not match the checkpoint")
        sim_dump = checkpoint["sim_state"]
        if (
            isinstance(sim_dump, dict)
            and "sim_ms" in sim_dump
            and int(sim_dump["sim_ms"]) != runner.sim_ms
        ):
            raise StateUnreadable("simulation memory clock differs from runner state")
        if sequencer.last_sequence != int(checkpoint["last_source_sequence"]):
            raise StateUnreadable("checkpoint source cursor differs from the delivery memory")
        if diagnostics_last_evaluated(diagnostics) != runner.sim_ms:
            raise StateUnreadable("diagnostic memory clock differs from runner state")

        finding_map: dict[str, Finding] = {}
        for finding_row in finding_rows:
            payload = dict(finding_row)
            payload.setdefault("policy_version", policy.version)
            payload.setdefault("policy_hash", policy.policy_hash)
            payload.pop("id", None)
            payload.pop("session_id", None)
            try:
                finding = Finding.model_validate(payload)
            except Exception as error:
                raise StateUnreadable("stored finding is invalid") from error
            finding_map[finding.occurrence_id] = finding

        # Read the bundle barrier once, here; the runtime keeps it for every tick.
        barrier_sim_ms = await barrier_second(conn, session_id)
        runtime = SessionRuntime(
            session_id=session_id,
            vehicle_id=session["vehicle_id"],
            vehicle_code=session["synthetic_code"],
            vehicle_profile=session["profile"],
            starting_version=session["starting_version"],
            target_version=session["target_version"],
            runner=runner,
            config=config,
            policy=policy,
            simulation=simulation,
            sequencer=sequencer,
            diagnostics=diagnostics,
            observations=accepted_reports,
            finding_map=finding_map,
            diagnostic_events=diagnostic_events,
            observed_outcome=str(summary),
            last_source_sequence=int(checkpoint["last_source_sequence"]),
            last_accepted_sequence=(
                accepted_reports[-1].source_sequence if accepted_reports else 0
            ),
            last_accepted_source_sim_ms=(
                accepted_reports[-1].source_sim_ms if accepted_reports else -1
            ),
            last_assessment=last_assessment,
            barrier_sim_ms=barrier_sim_ms,
        )
        return LoadedRuntime(runner=runner, runtime=runtime)


def diagnostics_last_evaluated(diagnostics: DiagnosticEngine) -> int | None:
    """Small accessor for the restored diagnostic clock without exposing internals."""

    memory = diagnostics.export_memory()
    return memory.last_evaluated_sim_ms


def _speed_text(speed: int | str) -> str:
    return "instant" if speed == "instant" else str(speed)


def _final_observed_outcome(current: str) -> str:
    """A limit never invents a failure; a delivered confirmation is kept."""

    if current in {"COMPLETED", "FAILED", "CANCELLED"}:
        return current
    return "UNCONFIRMED"


def event_budget(
    last_event_id: int, normal_events: int, max_event_rows: int
) -> Literal["ok", "finish_after", "finish_instead"]:
    """How a non-cancel event write treats the last reserved event row.

    ``ok`` leaves at least the reserved row plus one more free row, so the session
    stays alive with L <= N-2. ``finish_after`` means the normal events fit up to
    N-1 but would leave only the reserved row: the same transaction must also write
    RESOURCE_LIMIT at N and finish. ``finish_instead`` means the normal events do
    not fit below the reserved row: the operation is not executed, and only
    RESOURCE_LIMIT is written at the next event number (which can be above N when
    the limit was lowered below the rows already stored).
    """

    if last_event_id >= max_event_rows - 1:
        # Only the reserved row is left (or the limit was lowered below the rows
        # already stored): any non-cancel attempt ends the session with the limit
        # event instead of doing its normal work.
        return "finish_instead"
    after = last_event_id + normal_events
    if after <= max_event_rows - 1:
        return "finish_after" if after == max_event_rows - 1 else "ok"
    return "finish_instead"


async def read_observed_outcome(conn: AsyncConnection, session_id: UUID) -> str:
    value = (
        await conn.execute(
            text(
                "SELECT observed_outcome FROM observed.session_summaries "
                "WHERE session_id = :session_id"
            ),
            {"session_id": session_id},
        )
    ).scalar_one_or_none()
    return str(value) if value is not None else "PENDING"


async def write_resource_limit(
    conn: AsyncConnection,
    *,
    session_id: UUID,
    sim_ms: int,
    last_event_id: int,
    resource: str,
    limit: int,
    current_outcome: str,
) -> tuple[int, str]:
    """Append RESOURCE_LIMIT at the next id and set FINISHED / RESOURCE_LIMIT.

    Callers have already locked the session row. The event is the only event this
    operation writes (plus any normal event that brought L to N-1). No truth,
    vehicle, telemetry, transition or finding row is touched, and no
    SESSION_FINISHED is written. Returns (new last_event_id, final outcome).
    """

    from ota_sim.persistence.events import append_event

    outcome = _final_observed_outcome(current_outcome)
    # append_event without an explicit id reserves the next cursor value on the
    # locked runner row and advances last_event_id; this is the next event. Then
    # the same transaction marks the session finished with that reason.
    record = await append_event(
        conn,
        session_id,
        ResourceLimitPayload(resource=resource, limit=limit, observed_outcome=outcome),
        sim_ms=sim_ms,
    )
    event_id = record.event_id
    await conn.execute(
        text(
            "UPDATE runner.runner_states SET last_event_id = :last_event_id, "
            "runner_state = 'FINISHED', stop_reason = 'RESOURCE_LIMIT', "
            "finished_at = now(), pause_reason = NULL WHERE session_id = :session_id"
        ),
        {"session_id": session_id, "last_event_id": event_id},
    )
    if outcome != current_outcome:
        await conn.execute(
            text(
                "UPDATE observed.session_summaries SET observed_outcome = :outcome "
                "WHERE session_id = :session_id"
            ),
            {"outcome": outcome, "session_id": session_id},
        )
    return event_id, outcome


async def _finish_resource_limit(
    conn: AsyncConnection,
    runtime: SessionRuntime,
    row: Any,
    resource: str,
    limit: int,
) -> WrittenTick:
    """Write the one reserved RESOURCE_LIMIT event and finish; no tick data changes."""

    event_id, outcome = await write_resource_limit(
        conn,
        session_id=runtime.session_id,
        sim_ms=int(row["sim_ms"]),
        last_event_id=int(row["last_event_id"]),
        resource=resource,
        limit=limit,
        current_outcome=runtime.observed_outcome,
    )
    runtime.runner = runtime.runner.model_copy(
        update={
            "state": RunnerStatus.FINISHED,
            "stop_reason": "RESOURCE_LIMIT",
            "pause_reason": None,
            "finished_at": datetime.now(UTC),
            "last_event_id": event_id,
        }
    )
    runtime.observed_outcome = outcome
    return WrittenTick(last_event_id=event_id, finished=True)


async def commit_next_tick(
    pool: ApplicationPool, runtime: SessionRuntime, *, limits: Limits | None = None
) -> WrittenTick:
    """Advance one tick, reserve its event range and commit it atomically.

    The session row is locked before the budget check, so a tick, pause/cancel/speed
    and a takeover serialize on that row.  A tick that would exceed the telemetry
    budget, or would leave no room for the reserved final limit event, is not
    executed: only the RESOURCE_LIMIT event and the finished runner row are written.
    """

    limits = limits or Limits()
    plan = plan_next_tick(runtime)
    async with app_transaction(pool) as conn:
        row = (
            (
                await conn.execute(
                    text(
                        "SELECT * FROM runner.runner_states "
                        "WHERE session_id = :session_id FOR UPDATE"
                    ),
                    {"session_id": runtime.session_id},
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise SessionNotFound()
        if (
            row["runner_state"] != "RUNNING"
            or int(row["owner_epoch"]) != runtime.owner_epoch
            or int(row["sim_ms"]) != runtime.runner.sim_ms
            or _speed_text(row["speed"]) != _speed_text(runtime.speed)
        ):
            raise TickRejected()

        # A bundle session stops once at its barrier second. The barrier pause is
        # written without an ASSESSMENT_CHANGED and the planned tick is not committed.
        paused_event_id = await pause_at_barrier(conn, runtime, row, limits=limits)
        if paused_event_id is not None:
            return WrittenTick(last_event_id=paused_event_id, finished=True)

        last_event_id = int(row["last_event_id"])
        limit_hit: tuple[str, int] | None = None
        if plan.telemetry is not None:
            # Count stored rows, not the accepted-report cursor: late audit rows can
            # exist without moving the cursor. This runs under the session row lock.
            telemetry_count = int(
                (
                    await conn.execute(
                        text(
                            "SELECT count(*) FROM observed.telemetry_samples "
                            "WHERE session_id = :session_id"
                        ),
                        {"session_id": runtime.session_id},
                    )
                ).scalar_one()
            )
            if telemetry_count + 1 > limits.max_telemetry_samples:
                limit_hit = ("telemetry_samples", limits.max_telemetry_samples)
        budget = event_budget(last_event_id, len(plan.events), limits.max_event_rows)
        if limit_hit is not None:
            return await _finish_resource_limit(conn, runtime, row, *limit_hit)
        if budget == "finish_instead":
            return await _finish_resource_limit(
                conn, runtime, row, "event_rows", limits.max_event_rows
            )

        reserved = await _reserve(
            conn,
            runtime.session_id,
            runtime.owner_epoch,
            previous_sim_ms=runtime.runner.sim_ms,
            new_sim_ms=plan.sim_ms,
            event_count=len(plan.events),
            expected_speed=_speed_text(runtime.speed),
        )
        written = await _commit_plan(conn, runtime, plan, reserved)
        if budget == "finish_after" and not plan.terminal:
            # The tick brought the log to N-1 while the session is still alive:
            # the same transaction uses the reserved last row and finishes it.
            event_id, outcome = await write_resource_limit(
                conn,
                session_id=runtime.session_id,
                sim_ms=runtime.sim_ms,
                last_event_id=written.last_event_id,
                resource="event_rows",
                limit=limits.max_event_rows,
                current_outcome=runtime.observed_outcome,
            )
            runtime.runner = runtime.runner.model_copy(
                update={
                    "state": RunnerStatus.FINISHED,
                    "stop_reason": "RESOURCE_LIMIT",
                    "pause_reason": None,
                    "finished_at": datetime.now(UTC),
                    "last_event_id": event_id,
                }
            )
            runtime.observed_outcome = outcome
            return WrittenTick(last_event_id=event_id, finished=True)
        return written


async def mark_restart_paused(
    pool: ApplicationPool,
    *,
    session_id: UUID,
    owner_epoch: int,
    reason: RestartReason,
    error: BaseException | None = None,
    limits: Limits | None = None,
) -> bool:
    """Pause a still-RUNNING session owned by this epoch with one reason event."""

    limits = limits or Limits()
    async with app_transaction(pool) as conn:
        owner = (
            await conn.execute(text("SELECT epoch FROM runner.runner_ownership FOR SHARE"))
        ).scalar_one_or_none()
        if owner is None or int(owner) != owner_epoch:
            return False
        row = (
            (
                await conn.execute(
                    text(
                        "SELECT session_id, runner_state, sim_ms, owner_epoch, last_event_id "
                        "FROM runner.runner_states WHERE session_id = :session_id FOR UPDATE"
                    ),
                    {"session_id": session_id},
                )
            )
            .mappings()
            .first()
        )
        if (
            row is None
            or row["runner_state"] != "RUNNING"
            or int(row["owner_epoch"]) != owner_epoch
        ):
            return False
        from ota_sim.persistence.events import RestartPausedPayload, append_event

        sim_ms = int(row["sim_ms"])
        last_event_id = int(row["last_event_id"])
        if await event_log_fits(conn, session_id, last_event_id):
            budget = event_budget(last_event_id, 1, limits.max_event_rows)
            if budget == "finish_instead":
                # Even the reason event does not fit below the reserved row: only
                # RESOURCE_LIMIT is written and the session is FINISHED.
                current = await read_observed_outcome(conn, session_id)
                await write_resource_limit(
                    conn,
                    session_id=session_id,
                    sim_ms=sim_ms,
                    last_event_id=last_event_id,
                    resource="event_rows",
                    limit=limits.max_event_rows,
                    current_outcome=current,
                )
                paused_reason = "RESOURCE_LIMIT"
            else:
                record = await append_event(
                    conn,
                    session_id,
                    RestartPausedPayload(reason=reason),
                    sim_ms=sim_ms,
                )
                paused_reason = reason.value
                await conn.execute(
                    text(
                        "UPDATE runner.runner_states SET runner_state = 'RESTART_PAUSED', "
                        "pause_reason = :reason WHERE session_id = :session_id"
                    ),
                    {"session_id": session_id, "reason": paused_reason},
                )
                if budget == "finish_after":
                    # The reason event reached N-1 while the session is alive: the
                    # reserved last row ends it in the same transaction.
                    current = await read_observed_outcome(conn, session_id)
                    await write_resource_limit(
                        conn,
                        session_id=session_id,
                        sim_ms=sim_ms,
                        last_event_id=record.event_id,
                        resource="event_rows",
                        limit=limits.max_event_rows,
                        current_outcome=current,
                    )
                    paused_reason = "RESOURCE_LIMIT"
        else:
            # The event cursor does not fit this log. The session is still taken
            # out, with the unreadable reason and without writing an event number
            # into a log it does not match; the rest of its rows stay unchanged.
            paused_reason = RestartReason.STATE_UNREADABLE.value
            await conn.execute(
                text(
                    "UPDATE runner.runner_states SET runner_state = 'RESTART_PAUSED', "
                    "pause_reason = :reason WHERE session_id = :session_id"
                ),
                {"session_id": session_id, "reason": paused_reason},
            )
            if error is None:
                error = StateUnreadable("event cursor mismatch")
    emit_runner_log(
        "paused",
        session_id=session_id,
        sim_ms=sim_ms,
        reason=paused_reason,
        error=error,
    )
    return True


async def store_delivery(
    conn: AsyncConnection,
    session_id: UUID,
    snapshot: ObservedSnapshot,
    *,
    last_accepted_sequence: int,
    last_accepted_source_sim_ms: int,
) -> Literal["accepted", "duplicate", "late"]:
    """Store one delivered report with the audit rules, without evaluating it.

    A repeated source sequence is not stored twice and increments duplicate_count.
    A report older than the accepted cursor is stored for audit, increments
    late_count, and changes nothing else (no event, cursor, checkpoint or finding).
    """

    repeated = (
        await conn.execute(
            text(
                "SELECT 1 FROM observed.telemetry_samples WHERE session_id = :session_id "
                "AND source_sequence = :source_sequence"
            ),
            {"session_id": session_id, "source_sequence": snapshot.source_sequence},
        )
    ).scalar_one_or_none()
    if repeated is not None:
        await conn.execute(
            text(
                "UPDATE observed.session_summaries SET duplicate_count = duplicate_count + 1 "
                "WHERE session_id = :session_id"
            ),
            {"session_id": session_id},
        )
        return "duplicate"
    await _insert_telemetry(conn, session_id, snapshot)
    late = (
        snapshot.source_sequence <= last_accepted_sequence
        or snapshot.source_sim_ms < last_accepted_source_sim_ms
    )
    if late:
        await conn.execute(
            text(
                "UPDATE observed.session_summaries SET late_count = late_count + 1 "
                "WHERE session_id = :session_id"
            ),
            {"session_id": session_id},
        )
        return "late"
    return "accepted"
