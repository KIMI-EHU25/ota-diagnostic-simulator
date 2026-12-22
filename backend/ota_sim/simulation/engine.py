"""Pure deterministic simulation engine.

The engine owns private state and emits only allowlisted observation payloads at
heartbeat/transition boundaries. It has no clock derived from wall time and no
diagnostic knowledge.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal

from ota_sim.observation.contracts import (
    TERMINAL_STAGES,
    ObservationPayload,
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
