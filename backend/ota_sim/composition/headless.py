"""Deterministic no-server runner for core-scenario and diagnostic replay tests."""

from __future__ import annotations

import copy
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from ota_sim.composition.audit import AuditJournal, AuditRecord
from ota_sim.diagnostics.contracts import DiagnosticEvent, DiagnosticResult, SummaryCode
from ota_sim.diagnostics.engine import DiagnosticEngine
from ota_sim.diagnostics.policy import DiagnosticPolicy, load_policy_v1
from ota_sim.observation.contracts import ObservedSnapshot, OtaStage
from ota_sim.observation.delivery import ObservationSequencer, SuppressionWindow
from ota_sim.simulation.config import SimulationConfig
from ota_sim.simulation.edges import StageTransition
from ota_sim.simulation.engine import SimulationEngine, SimulationState

ObservedOutcome = Literal["PENDING", "COMPLETED", "FAILED", "CANCELLED", "UNCONFIRMED"]

PHASE_ORDER = (
    "apply_scheduled_inputs",
    "advance_work",
    "commit_transitions",
    "deliver_due_observations",
    "evaluate_rules",
    "persist_results",
    "emit",
)


@dataclass(frozen=True)
class TickRecord:
    sim_ms: int
    phases: tuple[str, ...]
    delivered_sequence: int | None
    diagnostic_summary: SummaryCode
    retained_bytes_delta: int
    transferred_bytes_delta: int
    transitions: tuple[StageTransition, ...]


@dataclass(frozen=True)
class HeadlessResult:
    config: SimulationConfig
    policy: DiagnosticPolicy
    final_state: SimulationState
    transitions: tuple[StageTransition, ...]
    observations: tuple[ObservedSnapshot, ...]
    diagnostics: DiagnosticResult
    ticks: int
    stopped_by_tick_limit: bool
    observed_outcome: ObservedOutcome
    tick_records: tuple[TickRecord, ...]
    initial_observation: ObservedSnapshot | None
    emitted_events: tuple[DiagnosticEvent, ...]
    audit_records: tuple[AuditRecord, ...] = ()

    @property
    def private_terminal(self) -> bool:
        return self.final_state.terminal

    @property
    def observed_stage(self) -> OtaStage | None:
        if not self.observations:
            return None
        return self.observations[-1].reported_stage

    @property
    def observed_version(self) -> str | None:
        if not self.observations:
            return None
        return self.observations[-1].reported_version


class HeadlessRunner:
    """Runs one configuration without wall time, database, API or browser."""

    def __init__(
        self,
        config: SimulationConfig,
        *,
        policy: DiagnosticPolicy | None = None,
        max_ticks: int | None = None,
        audit_clock: Callable[[], datetime] | None = None,
    ) -> None:
        if max_ticks is not None and max_ticks < 1:
            raise ValueError("max_ticks must be positive when supplied")
        self.config = config
        self.policy = policy if policy is not None else load_policy_v1()
        self._require_matching_heartbeat_profile()
        self.max_ticks = max_ticks
        self.audit_clock = audit_clock
        self.engine: SimulationEngine | None = None
        self.diagnostics: DiagnosticEngine | None = None
        self.observations: list[ObservedSnapshot] = []

    def _require_matching_heartbeat_profile(self) -> None:
        """Refuse a run whose simulated heartbeat differs from its diagnostic policy."""

        if self.config.heartbeat_ms == self.policy.expected_heartbeat_ms:
            return
        raise ValueError(
            "simulation config heartbeat_ms="
            f"{self.config.heartbeat_ms} does not match diagnostic policy profile "
            f"'{self.policy.profile}' expected_heartbeat_ms="
            f"{self.policy.expected_heartbeat_ms}; supply a matching independent "
            "policy profile before running"
        )

    def run(self) -> HeadlessResult:
        self._require_matching_heartbeat_profile()
        config = self.config
        policy = self.policy
        engine = SimulationEngine(config)
        self.engine = engine
        diagnostics = DiagnosticEngine(policy)
        self.diagnostics = diagnostics

        suppression = config.faults.telemetry_suppression
        window = SuppressionWindow(
            after_download_ms=(suppression.after_download_ms if suppression is not None else None),
            resume_at_download_ms=(
                suppression.resume_at_download_ms if suppression is not None else None
            ),
        )
        sequencer = ObservationSequencer(delivery_window=window)
        observations = self.observations = []
        tick_records: list[TickRecord] = []
        emitted_events: list[DiagnosticEvent] = []
        emitted_count = 0
        last_diagnostic: DiagnosticResult
        audit = AuditJournal(clock=self.audit_clock)

        initial = engine.initial_candidate()
        initial_snapshot = sequencer.register(
            initial.payload,
            sim_ms=0,
            heartbeat=True,
            download_started_sim_ms=None,
        )
        if initial_snapshot is not None:
            observations.append(initial_snapshot)
            audit.record(
                sim_ms=0,
                event_type="observation",
                detail=f"source_sequence={initial_snapshot.source_sequence}",
            )
        last_diagnostic = diagnostics.evaluate(observations, 0)

        ticks = 0
        stopped_by_tick_limit = False
        while not engine.state.terminal:
            if self.max_ticks is not None and ticks >= self.max_ticks:
                stopped_by_tick_limit = True
                break
            phases: list[str] = []
            retained_before = engine.state.downloaded_bytes
            transferred_before = engine.state.transferred_bytes
            step = engine.step(phase_callback=phases.append)
            ticks += 1
            for transition in step.transitions:
                audit.record(
                    sim_ms=step.sim_ms,
                    event_type="transition",
                    detail=f"{transition.from_stage.value}->{transition.to_stage.value}",
                )
            delivered_sequence: int | None = None
            if step.candidate is not None:
                snapshot = sequencer.register(
                    step.candidate.payload,
                    sim_ms=step.sim_ms,
                    heartbeat=step.candidate.heartbeat,
                    download_started_sim_ms=engine.state.download_started_sim_ms,
                )
                if snapshot is not None:
                    observations.append(snapshot)
                    delivered_sequence = snapshot.source_sequence
                    audit.record(
                        sim_ms=step.sim_ms,
                        event_type="observation",
                        detail=f"source_sequence={snapshot.source_sequence}",
                    )
            phases.append("deliver_due_observations")
            last_diagnostic = diagnostics.evaluate(observations, step.sim_ms)
            phases.append("evaluate_rules")
            # This core has no durable store; the complete diagnostic result is
            # retained before any event is exposed from this composition layer.
            phases.append("persist_results")
            new_events = last_diagnostic.events[emitted_count:]
            emitted_count = len(last_diagnostic.events)
            emitted_events.extend(new_events)
            for new_event in new_events:
                audit.record(
                    sim_ms=new_event.sim_ms,
                    event_type="diagnostic",
                    detail=f"{new_event.event_type.value}:{new_event.code}",
                )
            phases.append("emit")
            tick_records.append(
                TickRecord(
                    sim_ms=step.sim_ms,
                    phases=tuple(phases),
                    delivered_sequence=delivered_sequence,
                    diagnostic_summary=last_diagnostic.summary,
                    retained_bytes_delta=engine.state.downloaded_bytes - retained_before,
                    transferred_bytes_delta=engine.state.transferred_bytes - transferred_before,
                    transitions=step.transitions,
                )
            )

        state_copy = copy.deepcopy(engine.state)
        observed_outcome = self._observed_outcome(
            snapshot=observations[-1] if observations else None
        )
        return HeadlessResult(
            config=config,
            policy=policy,
            final_state=state_copy,
            transitions=tuple(engine.transitions),
            observations=tuple(observations),
            diagnostics=last_diagnostic,
            ticks=ticks,
            stopped_by_tick_limit=stopped_by_tick_limit,
            observed_outcome=observed_outcome,
            tick_records=tuple(tick_records),
            initial_observation=initial_snapshot,
            emitted_events=tuple(emitted_events),
            audit_records=audit.records,
        )

    def _observed_outcome(self, *, snapshot: ObservedSnapshot | None) -> ObservedOutcome:
        if snapshot is not None and snapshot.terminal_report:
            if snapshot.reported_stage is OtaStage.COMPLETED:
                return "COMPLETED"
            if snapshot.reported_stage is OtaStage.FAILED:
                return "FAILED"
            if snapshot.reported_stage is OtaStage.CANCELLED:
                return "CANCELLED"
        engine = self.engine
        assert engine is not None
        if engine.state.stage is OtaStage.COMPLETED:
            return "UNCONFIRMED"
        if engine.state.terminal:
            return "UNCONFIRMED"
        return "PENDING"
