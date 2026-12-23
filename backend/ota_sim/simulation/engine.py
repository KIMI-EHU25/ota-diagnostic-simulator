"""Pure deterministic simulation engine.

The engine owns private state and emits only allowlisted observation payloads at
heartbeat/transition boundaries. It has no clock derived from wall time and no
diagnostic knowledge.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Annotated, Any, Literal, Self

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    PlainSerializer,
    StrictBool,
    StrictInt,
    model_validator,
)

from ota_sim.observation.contracts import (
    MAX_SEQUENCE,
    TERMINAL_STAGES,
    ObservationPayload,
    ObservedSnapshot,
    OtaStage,
    ReportableFailureCode,
)
from ota_sim.simulation.config import (
    TICK_MS,
    CheckpointLoss,
    NetworkOutage,
    SimulationConfig,
)
from ota_sim.simulation.edges import (
    FailureReason,
    InvalidTransition,
    StageTransition,
    TransitionReason,
    validate_transition,
)

_PERCENT_QUANTUM = Decimal("0.001")
_MEGABIT = Decimal(1_000_000)


def clamp_displayed_pct(value: Decimal) -> Decimal:
    return max(Decimal(0), min(Decimal(100), value))


def _as_percent(part: int, whole: int) -> Decimal:
    return (Decimal(part) * Decimal(100) / Decimal(whole)).quantize(
        _PERCENT_QUANTUM, rounding=ROUND_HALF_UP
    )


@dataclass
class SimulationState:
    sim_ms: int = 0
    ticks: int = 0
    stage: OtaStage = OtaStage.IDLE
    stage_elapsed_ms: int = 0
    download_started_sim_ms: int | None = None
    downloaded_bytes: int = 0
    transferred_bytes: int = 0
    fractional_carry: Decimal = Decimal(0)
    retries: int = 0
    connected: bool = True
    installed_version: str = ""
    failure_reason: FailureReason | None = None
    completion_committed: bool = False
    checkpoint_loss_index: int = 0
    network_outage_index: int = 0
    network_resume_sim_ms: int | None = None
    retry_resume_sim_ms: int | None = None
    retrying: bool = False
    connecting_target_ms: int = 0
    last_report_sim_ms: int = 0
    last_report_retained_bytes: int = 0
    heartbeat_reports: int = 0
    transition_reports: int = 0

    @property
    def terminal(self) -> bool:
        return self.stage in TERMINAL_STAGES

    @property
    def redundant_bytes(self) -> int:
        return self.transferred_bytes - self.downloaded_bytes


@dataclass(frozen=True)
class ObservationCandidate:
    payload: ObservationPayload
    sim_ms: int
    heartbeat: bool


@dataclass(frozen=True)
class StepResult:
    sim_ms: int
    stage: OtaStage
    transitioned: bool
    terminal: bool
    candidate: ObservationCandidate | None
    transitions: tuple[StageTransition, ...] = ()


@dataclass
class TickTrace:
    """Phase record for assertions that ordering, not just outcomes, is correct."""

    sim_ms: int
    phases: list[str] = field(default_factory=list)


class SimulationTerminated(RuntimeError):
    pass


NonNegativeInt = Annotated[StrictInt, Field(ge=0)]


def _stage_from_value(value: object) -> object:
    return OtaStage(value) if isinstance(value, str) else value


def _failure_reason_from_value(value: object) -> object:
    return FailureReason(value) if isinstance(value, str) else value


def _decimal_from_text(value: object) -> object:
    return Decimal(value) if isinstance(value, str) else value


StageValue = Annotated[OtaStage, BeforeValidator(_stage_from_value)]
FailureReasonValue = Annotated[FailureReason, BeforeValidator(_failure_reason_from_value)]
DecimalText = Annotated[
    Decimal,
    BeforeValidator(_decimal_from_text),
    PlainSerializer(lambda value: str(value), return_type=str, when_used="always"),
]


class RngState(BaseModel):
    """Record that simulation is deterministic and draws no random numbers."""

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    memory_version: Literal[1] = 1
    strategy: Literal["deterministic"] = "deterministic"
    random_numbers_used: Literal[False] = False
    seed: StrictInt = Field(ge=0, le=MAX_SEQUENCE)


class SimulationMemory(BaseModel):
    """Complete simulator continuation state for one checkpoint.

    The model mirrors every field of ``SimulationState`` and adds only what the
    next tick needs: whether the initial candidate was already produced and the
    explicit "no random numbers are drawn" record with the seed. Transition
    history, reports and candidates are not stored here; they come from their
    own rows.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
        allow_inf_nan=False,
    )

    memory_version: Literal[1] = 1

    sim_ms: NonNegativeInt
    ticks: NonNegativeInt
    stage: StageValue
    stage_elapsed_ms: NonNegativeInt
    download_started_sim_ms: NonNegativeInt | None
    downloaded_bytes: NonNegativeInt
    transferred_bytes: NonNegativeInt
    fractional_carry: DecimalText
    retries: NonNegativeInt
    connected: StrictBool
    installed_version: str = Field(min_length=1)
    failure_reason: FailureReasonValue | None
    completion_committed: StrictBool
    checkpoint_loss_index: NonNegativeInt
    network_outage_index: NonNegativeInt
    network_resume_sim_ms: NonNegativeInt | None
    retry_resume_sim_ms: NonNegativeInt | None
    retrying: StrictBool
    connecting_target_ms: NonNegativeInt
    last_report_sim_ms: NonNegativeInt
    last_report_retained_bytes: NonNegativeInt
    heartbeat_reports: NonNegativeInt
    transition_reports: NonNegativeInt

    started: StrictBool
    rng_state: RngState

    @model_validator(mode="after")
    def validate_state_consistency(self) -> Self:
        if self.downloaded_bytes > self.transferred_bytes:
            raise ValueError("transferred bytes cannot be below retained bytes")
        if self.stage_elapsed_ms > self.sim_ms:
            raise ValueError("stage elapsed time cannot exceed simulated time")
        if self.completion_committed and self.stage is not OtaStage.COMPLETED:
            raise ValueError("completion can only be committed in COMPLETED")
        if self.stage is OtaStage.COMPLETED and not self.completion_committed:
            raise ValueError("COMPLETED requires committed completion")
        if self.stage is OtaStage.FAILED and self.failure_reason is None:
            raise ValueError("FAILED requires a failure reason")
        if self.stage is not OtaStage.FAILED and self.failure_reason is not None:
            raise ValueError("a failure reason is only valid in FAILED")
        return self


def _coerce_observed_report(item: ObservedSnapshot | Mapping[str, Any]) -> ObservedSnapshot:
    """Admit a stored report row; columns outside the observation model are ignored."""

    if isinstance(item, ObservedSnapshot):
        return item
    if isinstance(item, Mapping):
        values = {name: item[name] for name in ObservedSnapshot.model_fields if name in item}
        return ObservedSnapshot.model_validate(values)
    raise TypeError("report rows must be ObservedSnapshot values or mappings")


def _coerce_stage_transition(item: StageTransition | Mapping[str, Any]) -> StageTransition:
    """Admit one ``private.state_transitions`` row in event order."""

    if isinstance(item, StageTransition):
        return item
    if not isinstance(item, Mapping):
        raise TypeError("transition rows must be StageTransition values or mappings")
    required = ("from_stage", "to_stage", "sim_ms", "reason")
    missing = [name for name in required if name not in item]
    if missing:
        raise ValueError(f"transition row is missing {', '.join(missing)}")
    from_stage = item["from_stage"]
    to_stage = item["to_stage"]
    if isinstance(from_stage, str):
        from_stage = OtaStage(from_stage)
    if isinstance(to_stage, str):
        to_stage = OtaStage(to_stage)
    if not isinstance(from_stage, OtaStage) or not isinstance(to_stage, OtaStage):
        raise TypeError("transition stages must be OtaStage values or stage names")
    sim_ms = item["sim_ms"]
    if isinstance(sim_ms, bool) or not isinstance(sim_ms, int) or sim_ms < 0:
        raise TypeError("transition sim_ms must be a non-negative integer")
    reason = item["reason"]
    if not isinstance(reason, str) or not reason:
        raise TypeError("transition reason must be a non-empty string")
    return StageTransition(from_stage, to_stage, sim_ms, reason)


def _initial_candidate_from_reports(
    reports: Iterable[ObservedSnapshot | Mapping[str, Any]],
) -> ObservationCandidate | None:
    """Rebuild the start-of-session candidate from the accepted t=0 report row."""

    ordered = sorted(
        (_coerce_observed_report(item) for item in reports),
        key=lambda obs: (obs.delivered_sim_ms, obs.source_sequence, obs.source_sim_ms),
    )
    initial = next(
        (
            obs
            for obs in ordered
            if obs.source_sequence == 1 and obs.source_sim_ms == 0 and obs.heartbeat
        ),
        None,
    )
    if initial is None:
        return None
    payload = ObservationPayload.model_validate(
        {name: getattr(initial, name) for name in ObservationPayload.model_fields}
    )
    return ObservationCandidate(payload=payload, sim_ms=0, heartbeat=True)


class SimulationEngine:
    """Advance exactly one 1000 ms virtual tick per call."""

    def __init__(self, config: SimulationConfig) -> None:
        self.config = config
        self.state = SimulationState(installed_version=config.initial_version)
        self.transitions: list[StageTransition] = []
        self._checkpoint_losses: tuple[CheckpointLoss, ...] = tuple(
            sorted(config.faults.checkpoint_losses, key=lambda loss: loss.at_retained_bytes)
        )
        self._network_outages: tuple[NetworkOutage, ...] = tuple(
            sorted(config.faults.network_outages, key=lambda outage: outage.at_download_ms)
        )
        self._started = False
        self._initial_candidate: ObservationCandidate | None = None

    def export_memory(self) -> SimulationMemory:
        """Return the simulator continuation state for a checkpoint.

        Every ``SimulationState`` field is present, with the fractional carry as
        decimal text. Transitions, reports and the initial candidate payload are
        not part of this value; they come from their own rows.
        """

        state = self.state
        return SimulationMemory(
            sim_ms=state.sim_ms,
            ticks=state.ticks,
            stage=state.stage,
            stage_elapsed_ms=state.stage_elapsed_ms,
            download_started_sim_ms=state.download_started_sim_ms,
            downloaded_bytes=state.downloaded_bytes,
            transferred_bytes=state.transferred_bytes,
            fractional_carry=str(state.fractional_carry),
            retries=state.retries,
            connected=state.connected,
            installed_version=state.installed_version,
            failure_reason=state.failure_reason,
            completion_committed=state.completion_committed,
            checkpoint_loss_index=state.checkpoint_loss_index,
            network_outage_index=state.network_outage_index,
            network_resume_sim_ms=state.network_resume_sim_ms,
            retry_resume_sim_ms=state.retry_resume_sim_ms,
            retrying=state.retrying,
            connecting_target_ms=state.connecting_target_ms,
            last_report_sim_ms=state.last_report_sim_ms,
            last_report_retained_bytes=state.last_report_retained_bytes,
            heartbeat_reports=state.heartbeat_reports,
            transition_reports=state.transition_reports,
            started=self._started,
            rng_state=RngState(seed=self.config.seed),
        )

    @classmethod
    def restore(
        cls,
        config: SimulationConfig,
        memory: SimulationMemory | Mapping[str, Any],
        transitions: Iterable[StageTransition | Mapping[str, Any]] = (),
        reports: Iterable[ObservedSnapshot | Mapping[str, Any]] = (),
    ) -> SimulationEngine:
        """Rebuild an engine from its memory, transition rows and report rows.

        ``transitions`` is the ``private.state_transitions`` history in event
        order. ``reports`` is the accepted report history; only the accepted
        t=0 report is used, to rebuild ``_initial_candidate``. The candidate
        payload is never stored in the checkpoint. ``_started`` comes from the
        memory: after a started checkpoint the restored engine continues at the
        next tick and ``initial_candidate()`` still refuses to run again.
        """

        if not isinstance(memory, SimulationMemory):
            memory = SimulationMemory.model_validate(memory)
        if memory.rng_state.seed != config.seed:
            raise ValueError("checkpoint rng_state seed does not match the config seed")
        if memory.downloaded_bytes > config.package_size_bytes:
            raise ValueError("retained bytes exceed the configured package size")
        if memory.installed_version not in {config.initial_version, config.target_version}:
            raise ValueError("installed version is neither the initial nor the target version")
        if memory.completion_committed and memory.installed_version != config.target_version:
            raise ValueError("committed completion requires the target version")
        if not memory.completion_committed and memory.installed_version != config.initial_version:
            raise ValueError("an unfinished installation must retain the initial version")
        if memory.checkpoint_loss_index > len(config.faults.checkpoint_losses):
            raise ValueError("checkpoint loss index exceeds the configured loss schedule")
        if memory.network_outage_index > len(config.faults.network_outages):
            raise ValueError("network outage index exceeds the configured outage schedule")

        engine = cls(config)
        engine.state = SimulationState(
            **{name: getattr(memory, name) for name in SimulationState.__dataclass_fields__}
        )
        engine.transitions = [_coerce_stage_transition(item) for item in transitions]
        engine._started = memory.started
        if memory.started:
            engine._initial_candidate = _initial_candidate_from_reports(reports)
        return engine

    def initial_candidate(self) -> ObservationCandidate:
        """Return the start-of-session full snapshot, once."""

        if self._started:
            raise RuntimeError("simulation has already started")
        if self._initial_candidate is None:
            payload = self._build_payload(throughput_mbps=Decimal(0))
            self._initial_candidate = ObservationCandidate(
                payload=payload, sim_ms=0, heartbeat=True
            )
            self._remember_report(0)
            self._started = True
        return self._initial_candidate

    def step(self, phase_callback: Callable[[str], None] | None = None) -> StepResult:
        if not self._started:
            self.initial_candidate()
        state = self.state
        config = self.config
        if state.terminal:
            raise SimulationTerminated("cannot step a terminal simulation")

        self._phase(phase_callback, "apply_scheduled_inputs")
        state.sim_ms += TICK_MS
        state.ticks += 1
        now = state.sim_ms
        previous_stage = state.stage
        state.stage_elapsed_ms += TICK_MS
        self._phase(phase_callback, "advance_work")
        before_count = len(self.transitions)

        if state.stage is OtaStage.DOWNLOADING:
            self._advance_downloading_tick()
        elif state.stage is OtaStage.TRANSFER_PAUSED:
            if state.network_resume_sim_ms is not None and now >= state.network_resume_sim_ms:
                self._begin_reconnect(TransitionReason.NETWORK_INTERRUPTED)
        elif state.stage is OtaStage.RETRY_WAIT:
            if state.retry_resume_sim_ms is not None and now >= state.retry_resume_sim_ms:
                self._begin_reconnect(TransitionReason.RETRY_READY)
        elif state.stage is OtaStage.CONNECTING:
            if state.stage_elapsed_ms >= state.connecting_target_ms:
                if state.retrying:
                    state.retries += 1
                    state.retrying = False
                state.connected = True
                self._transition(OtaStage.DOWNLOADING, TransitionReason.NORMAL.value, now=now)
                if state.download_started_sim_ms is None:
                    state.download_started_sim_ms = now
                # An outage can be scheduled on any re-entry to DOWNLOADING, not
                # only the first. Apply it before this interval's first byte.
                self._start_due_outage(download_elapsed_after=now - state.download_started_sim_ms)
        elif state.stage is OtaStage.IDLE:
            if state.stage_elapsed_ms >= config.idle_ms:
                self._transition(OtaStage.UPDATE_AVAILABLE, TransitionReason.NORMAL.value, now=now)
        elif state.stage is OtaStage.UPDATE_AVAILABLE:
            if state.stage_elapsed_ms >= config.update_available_ms:
                self._transition(OtaStage.PRECHECK, TransitionReason.NORMAL.value, now=now)
        elif state.stage is OtaStage.PRECHECK:
            if state.stage_elapsed_ms >= config.precheck_ms:
                if config.storage_available_bytes < config.package_size_bytes:
                    state.failure_reason = FailureReason.STORAGE_INSUFFICIENT
                    self._transition(
                        OtaStage.FAILED,
                        FailureReason.STORAGE_INSUFFICIENT.value,
                        now=now,
                    )
                else:
                    self._transition(OtaStage.CONNECTING, TransitionReason.NORMAL.value, now=now)
                    state.connecting_target_ms = config.connecting_ms
        elif state.stage is OtaStage.VERIFYING:
            if state.stage_elapsed_ms >= config.verification_ms:
                if config.faults.verification_failure:
                    state.failure_reason = FailureReason.VERIFICATION_FAILED
                    self._transition(
                        OtaStage.FAILED, FailureReason.VERIFICATION_FAILED.value, now=now
                    )
                else:
                    self._transition(
                        OtaStage.READY_TO_INSTALL, TransitionReason.NORMAL.value, now=now
                    )
        elif state.stage is OtaStage.READY_TO_INSTALL:
            if state.stage_elapsed_ms >= config.ready_hold_ms:
                self._transition(OtaStage.INSTALLING, TransitionReason.NORMAL.value, now=now)
        elif state.stage is OtaStage.INSTALLING:
            if state.stage_elapsed_ms >= config.installation_ms:
                self._transition(
                    OtaStage.POST_INSTALL_CHECK, TransitionReason.NORMAL.value, now=now
                )
        elif (
            state.stage is OtaStage.POST_INSTALL_CHECK
            and state.stage_elapsed_ms >= config.post_install_check_ms
        ):
            if config.faults.post_install_check_failure:
                state.failure_reason = FailureReason.POST_INSTALL_CHECK_FAILED
                self._transition(
                    OtaStage.FAILED, FailureReason.POST_INSTALL_CHECK_FAILED.value, now=now
                )
            else:
                self._transition(OtaStage.COMPLETED, TransitionReason.NORMAL.value, now=now)
                if not state.completion_committed:
                    state.installed_version = config.target_version
                    state.completion_committed = True

        # The watchdog runs only after valid progress/terminal work. A valid
        # completion in this tick therefore wins the same-tick timeout.
        watchdog_failed = False
        if not state.terminal and now >= config.watchdog_ms:
            state.failure_reason = FailureReason.SIM_TIMEOUT
            self._transition(OtaStage.FAILED, FailureReason.SIM_TIMEOUT.value, now=now)
            watchdog_failed = True

        self._phase(phase_callback, "commit_transitions")
        transitioned = state.stage is not previous_stage
        heartbeat = now % config.heartbeat_ms == 0
        due = (transitioned or state.terminal or heartbeat) and not watchdog_failed
        candidate: ObservationCandidate | None = None
        if due:
            throughput = self._measure_throughput(now)
            candidate = ObservationCandidate(
                payload=self._build_payload(throughput_mbps=throughput),
                sim_ms=now,
                heartbeat=heartbeat,
            )
            self._remember_report(now)
            if heartbeat:
                state.heartbeat_reports += 1
            if transitioned:
                state.transition_reports += 1
        return StepResult(
            sim_ms=now,
            stage=state.stage,
            transitioned=transitioned,
            terminal=state.terminal,
            candidate=candidate,
            transitions=tuple(self.transitions[before_count:]),
        )

    @staticmethod
    def _phase(
        callback: Callable[[str], None] | None,
        name: str,
    ) -> None:
        if callback is not None:
            callback(name)

    def _transition(self, to_stage: OtaStage, reason: str, *, now: int) -> None:
        state = self.state
        validate_transition(state.stage, to_stage, reason)
        if (
            state.stage is OtaStage.DOWNLOADING
            and to_stage is OtaStage.VERIFYING
            and state.downloaded_bytes != self.config.package_size_bytes
        ):
            raise InvalidTransition("VERIFYING requires retained bytes to equal the package size")
        record = StageTransition(state.stage, to_stage, now, reason)
        state.stage = to_stage
        state.stage_elapsed_ms = 0
        self.transitions.append(record)

    def _begin_reconnect(self, reason: TransitionReason) -> None:
        state = self.state
        self._transition(OtaStage.CONNECTING, reason.value, now=state.sim_ms)
        state.connected = False
        state.retrying = True
        state.connecting_target_ms = self.config.reconnect_ms

    def _advance_downloading_tick(self) -> None:
        state = self.state
        config = self.config
        now = state.sim_ms
        assert state.download_started_sim_ms is not None
        download_elapsed_before = now - TICK_MS - state.download_started_sim_ms

        freeze = config.faults.transfer_freeze
        freeze_active = freeze is not None and download_elapsed_before >= freeze.at_download_ms
        if freeze_active:
            self._remember_frozen_progress(now)
        else:
            self._advance_bytes()
            if state.stage is not OtaStage.DOWNLOADING:
                return

        download_elapsed_after = now - state.download_started_sim_ms
        if state.downloaded_bytes >= config.package_size_bytes:
            self._transition(OtaStage.VERIFYING, TransitionReason.NORMAL.value, now=now)
            return

        if freeze is not None and freeze_active:
            frozen_for = download_elapsed_after - freeze.at_download_ms
            if frozen_for >= freeze.timeout_ms:
                state.failure_reason = FailureReason.TRANSFER_TIMEOUT
                self._transition(OtaStage.FAILED, FailureReason.TRANSFER_TIMEOUT.value, now=now)
                return

        self._start_due_outage(download_elapsed_after=download_elapsed_after)

    def _start_due_outage(self, *, download_elapsed_after: int) -> bool:
        state = self.state
        outage = self._next_outage()
        # A scheduled outage whose whole window elapsed while another retry or
        # pause owned the transfer is missed, not replayed late.
        while (
            outage is not None
            and state.stage is OtaStage.DOWNLOADING
            and state.download_started_sim_ms is not None
            and download_elapsed_after >= outage.at_download_ms + outage.duration_ms
        ):
            state.network_outage_index += 1
            outage = self._next_outage()
        if (
            state.stage is not OtaStage.DOWNLOADING
            or state.download_started_sim_ms is None
            or outage is None
            or download_elapsed_after < outage.at_download_ms
        ):
            return False
        state.network_outage_index += 1
        state.connected = False
        state.network_resume_sim_ms = (
            state.download_started_sim_ms + outage.at_download_ms + outage.duration_ms
        )
        self._transition(
            OtaStage.TRANSFER_PAUSED,
            TransitionReason.NETWORK_INTERRUPTED.value,
            now=state.sim_ms,
        )
        return True

    def _remember_frozen_progress(self, now: int) -> None:
        # The freeze suppresses both useful and attempted transfer during this tick.
        # Fractional bytes already counted remain accounted for; no new capacity is added.
        _ = now

    def _next_outage(self) -> NetworkOutage | None:
        index = self.state.network_outage_index
        if index >= len(self._network_outages):
            return None
        return self._network_outages[index]

    def _advance_bytes(self) -> None:
        state = self.state
        config = self.config
        capacity = config.bandwidth_mbps * Decimal(125_000)  # decimal Mbps -> bytes per 1000 ms
        available = Decimal(state.downloaded_bytes) + state.fractional_carry + capacity
        whole = int(available)
        target = min(whole, config.package_size_bytes)
        if target <= state.downloaded_bytes:
            state.fractional_carry = available - Decimal(state.downloaded_bytes)
            return

        loss = self._next_checkpoint_loss()
        while loss is not None and loss.at_retained_bytes <= state.downloaded_bytes:
            state.checkpoint_loss_index += 1
            loss = self._next_checkpoint_loss()

        if loss is not None and state.downloaded_bytes < loss.at_retained_bytes <= target:
            advance = loss.at_retained_bytes - state.downloaded_bytes
            state.downloaded_bytes += advance
            state.transferred_bytes += advance
            state.fractional_carry = Decimal(0)
            state.downloaded_bytes -= min(loss.rollback_bytes, state.downloaded_bytes)
            state.checkpoint_loss_index += 1
            state.retry_resume_sim_ms = state.sim_ms + loss.wait_ms
            state.retrying = True
            self._transition(
                OtaStage.RETRY_WAIT, TransitionReason.CHECKPOINT_LOST.value, now=state.sim_ms
            )
            return

        advance = target - state.downloaded_bytes
        state.downloaded_bytes = target
        state.transferred_bytes += advance
        state.fractional_carry = (
            Decimal(0) if target == config.package_size_bytes else available - Decimal(whole)
        )
        if target == config.package_size_bytes:
            self._transition(OtaStage.VERIFYING, TransitionReason.NORMAL.value, now=state.sim_ms)

    def _next_checkpoint_loss(self) -> CheckpointLoss | None:
        index = self.state.checkpoint_loss_index
        if index >= len(self._checkpoint_losses):
            return None
        return self._checkpoint_losses[index]

    def _measure_throughput(self, now: int) -> Decimal:
        state = self.state
        elapsed_ms = now - state.last_report_sim_ms
        if elapsed_ms <= 0:
            return Decimal(0)
        delta = state.downloaded_bytes - state.last_report_retained_bytes
        if delta <= 0:
            return Decimal(0)
        mbps = Decimal(delta) * Decimal(8) * Decimal(1000) / (Decimal(elapsed_ms) * _MEGABIT)
        return mbps.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)

    def _remember_report(self, now: int) -> None:
        self.state.last_report_sim_ms = now
        self.state.last_report_retained_bytes = self.state.downloaded_bytes

    def _displayed_progress(self, download_elapsed: int | None) -> Decimal:
        state = self.state
        config = self.config
        actual = _as_percent(state.downloaded_bytes, config.package_size_bytes)
        freeze = config.faults.display_freeze
        if (
            freeze is not None
            and download_elapsed is not None
            and freeze.at_download_ms <= download_elapsed < freeze.until_download_ms
        ):
            actual = freeze.frozen_pct.quantize(_PERCENT_QUANTUM, rounding=ROUND_HALF_UP)
        return clamp_displayed_pct(actual)

    def _build_payload(self, *, throughput_mbps: Decimal) -> ObservationPayload:
        state = self.state
        config = self.config
        if state.download_started_sim_ms is None:
            download_elapsed = None
        else:
            download_elapsed = state.sim_ms - state.download_started_sim_ms
        failure_code: ReportableFailureCode | None = None
        if state.stage is OtaStage.FAILED and state.failure_reason is not None:
            try:
                failure_code = ReportableFailureCode(state.failure_reason.value)
            except ValueError:
                # Simulator controls such as SIM_TIMEOUT are not vehicle-reportable.
                failure_code = None
        payload = ObservationPayload(
            vehicle_id=config.vehicle_id,
            vehicle_profile=config.vehicle_profile,
            reported_stage=state.stage,
            retained_bytes=state.downloaded_bytes,
            package_size_bytes=config.package_size_bytes,
            displayed_progress_pct=self._displayed_progress(download_elapsed),
            throughput_mbps=throughput_mbps,
            connected=state.connected,
            retries=state.retries,
            storage_available_bytes=config.storage_available_bytes,
            latency_ms=config.latency_ms if state.connected else None,
            reported_version=state.installed_version,
            target_version=config.target_version,
            failure_code=failure_code,
        )
        return payload
