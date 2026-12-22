"""Private state machine, measurement model, tick order and watchdog tests."""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from ota_sim.composition.headless import PHASE_ORDER, HeadlessRunner
from ota_sim.observation.contracts import TERMINAL_STAGES, ObservedSnapshot, OtaStage
from ota_sim.simulation.config import (
    Faults,
    NetworkOutage,
    SimulationConfig,
    TelemetrySuppression,
    validate_playback_speed,
)
from ota_sim.simulation.edges import (
    ACTIVE_STAGES,
    ALLOWED_EDGES,
    InvalidTransition,
    OtaStateMachine,
    TransitionReason,
    validate_transition,
)
from ota_sim.simulation.engine import (
    SimulationEngine,
    clamp_displayed_pct,
)
from ota_sim.simulation.scenarios import core_config
from tests.helpers import snap

NORMAL_PATH = [
    (OtaStage.IDLE, OtaStage.UPDATE_AVAILABLE),
    (OtaStage.UPDATE_AVAILABLE, OtaStage.PRECHECK),
    (OtaStage.PRECHECK, OtaStage.CONNECTING),
    (OtaStage.CONNECTING, OtaStage.DOWNLOADING),
    (OtaStage.DOWNLOADING, OtaStage.VERIFYING),
    (OtaStage.VERIFYING, OtaStage.READY_TO_INSTALL),
    (OtaStage.READY_TO_INSTALL, OtaStage.INSTALLING),
    (OtaStage.INSTALLING, OtaStage.POST_INSTALL_CHECK),
    (OtaStage.POST_INSTALL_CHECK, OtaStage.COMPLETED),
]


def _valid_reason(from_stage: OtaStage, to_stage: OtaStage) -> str:
    if to_stage is OtaStage.FAILED:
        return "SIM_TIMEOUT"
    if to_stage is OtaStage.CANCELLED:
        return TransitionReason.EXPLICIT_CANCELLATION.value
    if to_stage is OtaStage.TRANSFER_PAUSED:
        return TransitionReason.NETWORK_INTERRUPTED.value
    if to_stage is OtaStage.RETRY_WAIT:
        return TransitionReason.CHECKPOINT_LOST.value
    if to_stage is OtaStage.CONNECTING and from_stage is OtaStage.TRANSFER_PAUSED:
        return TransitionReason.NETWORK_INTERRUPTED.value
    if to_stage is OtaStage.CONNECTING and from_stage is OtaStage.RETRY_WAIT:
        return TransitionReason.RETRY_READY.value
    return TransitionReason.NORMAL.value


def test_sim_01_every_allowed_edge_is_accepted_and_representative_forbidden_edges_have_no_effect():
    assert len(ALLOWED_EDGES) == 13 + (len(ACTIVE_STAGES) * 2)
    for from_stage, to_stage in sorted(
        ALLOWED_EDGES, key=lambda pair: (pair[0].value, pair[1].value)
    ):
        reason = _valid_reason(from_stage, to_stage)
        machine = OtaStateMachine(stage=from_stage, transitions=[])
        record = machine.apply(to_stage, sim_ms=1000, reason=reason)
        assert machine.stage is to_stage
        assert record.from_stage is from_stage
        assert record.to_stage is to_stage
        assert record.reason == reason

    forbidden = [
        (from_stage, to_stage)
        for from_stage in OtaStage
        for to_stage in OtaStage
        if (from_stage, to_stage) not in ALLOWED_EDGES
    ]
    assert forbidden
    for from_stage, to_stage in forbidden:
        machine = OtaStateMachine(stage=from_stage, transitions=[])
        with pytest.raises(InvalidTransition):
            machine.apply(
                to_stage,
                sim_ms=2000,
                reason=_valid_reason(from_stage, to_stage),
            )
        assert machine.stage is from_stage
        assert machine.transitions == []
    for terminal in TERMINAL_STAGES:
        for target in OtaStage:
            with pytest.raises(InvalidTransition):
                validate_transition(terminal, target, _valid_reason(terminal, target))


def test_sim_01_normal_private_path_contains_exact_sequence_in_order():
    result = HeadlessRunner(core_config("healthy")).run()
    observed_pairs = [
        (transition.from_stage, transition.to_stage) for transition in result.transitions
    ]
    assert observed_pairs == NORMAL_PATH


def test_sim_02_transfer_paused_is_reserved_for_network_interruption_and_clock_keeps_running():
    config = SimulationConfig(
        faults=Faults(network_outages=(NetworkOutage(at_download_ms=6000, duration_ms=2000),))
    )
    engine = SimulationEngine(config)
    engine.initial_candidate()
    paused = None
    paused_at = None
    for _ in range(100):
        step = engine.step()
        if paused is None and step.stage is OtaStage.TRANSFER_PAUSED:
            paused = step
            paused_at = step.sim_ms
        if paused is not None and step.sim_ms == paused_at + 1000:
            assert step.stage is OtaStage.TRANSFER_PAUSED
            assert step.sim_ms == paused_at + 1000
            break
    assert paused is not None
    assert paused.transitions[0].reason == "NETWORK_INTERRUPTED"
    assert engine.state.connected is False
    assert paused.sim_ms == 46000

    bad = OtaStateMachine(stage=OtaStage.DOWNLOADING)
    with pytest.raises(InvalidTransition):
        bad.apply(OtaStage.TRANSFER_PAUSED, sim_ms=1, reason="OPERATOR_PAUSED")
    with pytest.raises(InvalidTransition):
        OtaStateMachine(stage=OtaStage.DOWNLOADING).apply(
            OtaStage.RETRY_WAIT, sim_ms=1, reason="OPERATOR_PAUSED"
        )


def test_sim_02_checkpoint_loss_uses_retry_wait_then_connecting_and_failure_has_a_reason():
    from decimal import Decimal as D

    from ota_sim.simulation.config import CheckpointLoss

    config = SimulationConfig(
        package_size_bytes=1000,
        bandwidth_mbps=D("0.0048"),
        idle_ms=1000,
        update_available_ms=1000,
        precheck_ms=1000,
        connecting_ms=1000,
        verification_ms=1000,
        ready_hold_ms=1000,
        installation_ms=1000,
        post_install_check_ms=1000,
        faults=Faults(
            checkpoint_losses=(
                CheckpointLoss(at_retained_bytes=600, rollback_bytes=100, wait_ms=1000),
            )
        ),
    )
    engine = SimulationEngine(config)
    engine.initial_candidate()
    stages = []
    for _ in range(50):
        step = engine.step()
        stages.append(step.stage)
        if step.stage is OtaStage.VERIFYING:
            break
    assert OtaStage.RETRY_WAIT in stages
    assert OtaStage.CONNECTING in stages
    assert engine.state.downloaded_bytes == 1000
    assert engine.state.transferred_bytes == 1100
    assert engine.state.redundant_bytes == 100
    assert engine.state.retries == 1

    machine = OtaStateMachine(stage=OtaStage.DOWNLOADING)
    with pytest.raises(InvalidTransition):
        machine.apply(OtaStage.FAILED, sim_ms=1, reason="because")
    assert machine.stage is OtaStage.DOWNLOADING


def test_sim_03_gates_hold_and_precheck_failure_cannot_transfer_or_verify():
    result = HeadlessRunner(core_config("healthy")).run()
    by_dest = {transition.to_stage: transition for transition in result.transitions}
    assert by_dest[OtaStage.CONNECTING].sim_ms == 25000
    assert by_dest[OtaStage.DOWNLOADING].sim_ms == 40000
    downloading = [
        transition
        for transition in result.transitions
        if transition.from_stage is OtaStage.DOWNLOADING
        and transition.to_stage is OtaStage.VERIFYING
    ]
    assert len(downloading) == 1
    assert downloading[0].sim_ms == 840000
    verification = by_dest[OtaStage.VERIFYING]
    assert verification.sim_ms == 840000
    assert by_dest[OtaStage.INSTALLING].sim_ms == 905000
    assert by_dest[OtaStage.COMPLETED].sim_ms == 1095000
    assert by_dest[OtaStage.VERIFYING].sim_ms < by_dest[OtaStage.INSTALLING].sim_ms
    assert by_dest[OtaStage.INSTALLING].sim_ms < by_dest[OtaStage.POST_INSTALL_CHECK].sim_ms
    assert by_dest[OtaStage.POST_INSTALL_CHECK].sim_ms < by_dest[OtaStage.COMPLETED].sim_ms

    low_storage = core_config("healthy").model_copy(update={"storage_available_bytes": 500_000_000})
    stopped = HeadlessRunner(low_storage).run()
    assert stopped.final_state.stage is OtaStage.FAILED
    assert stopped.final_state.failure_reason.value == "STORAGE_INSUFFICIENT"
    assert stopped.final_state.transferred_bytes == 0
    assert stopped.final_state.downloaded_bytes == 0
    assert not any(transition.to_stage is OtaStage.VERIFYING for transition in stopped.transitions)


def test_sim_06_integer_ticks_fixed_heartbeat_and_separate_utc_audit():
    from datetime import UTC, datetime

    audit_time = datetime(2031, 4, 5, 6, 7, 8, tzinfo=UTC)
    result = HeadlessRunner(
        core_config("healthy"), max_ticks=2, audit_clock=lambda: audit_time
    ).run()
    assert [record.sim_ms for record in result.tick_records] == [1000, 2000]
    assert all(
        b.sim_ms - a.sim_ms == 1000
        for a, b in zip(result.tick_records, result.tick_records[1:], strict=False)
    )
    assert core_config("healthy").heartbeat_ms == 5000
    assert result.initial_observation is not None
    assert result.initial_observation.source_sim_ms == 0
    assert result.initial_observation.heartbeat is True
    assert result.initial_observation.source_sim_ms % 5000 == 0
    beats = [obs for obs in result.observations if obs.heartbeat]
    assert all(obs.source_sim_ms % 5000 == 0 for obs in beats)
    assert all(record.recorded_at_utc.tzinfo is not None for record in result.audit_records)
    assert [record.session_sequence for record in result.audit_records] == list(
        range(1, len(result.audit_records) + 1)
    )
    # A shared sim_ms appears on multiple simultaneous records, distinguished by sequence.
    by_sim: dict[int, list[int]] = {}
    for record in result.audit_records:
        by_sim.setdefault(record.sim_ms, []).append(record.session_sequence)
    assert all(seqs == sorted(seqs) for seqs in by_sim.values())
    assert result.audit_records[0].recorded_at_utc.year == 2031


def test_sim_06_wall_clock_does_not_change_simulation_or_diagnostic_output():
    from datetime import UTC, datetime

    past = datetime(1999, 1, 1, tzinfo=UTC)
    future = datetime(2099, 12, 31, tzinfo=UTC)
    first = HeadlessRunner(core_config("healthy"), max_ticks=120, audit_clock=lambda: past).run()
    second = HeadlessRunner(core_config("healthy"), max_ticks=120, audit_clock=lambda: future).run()
    assert first.final_state == second.final_state
    assert first.transitions == second.transitions
    assert first.observations == second.observations
    assert first.diagnostics == second.diagnostics
    assert first.tick_records == second.tick_records
    assert first.audit_records[0].recorded_at_utc != second.audit_records[0].recorded_at_utc


def test_sim_07_phase_order_and_same_tick_final_byte_boundary():
    result = HeadlessRunner(core_config("healthy"), max_ticks=2).run()
    assert all(record.phases == PHASE_ORDER for record in result.tick_records)
    assert result.tick_records[0].phases.index("evaluate_rules") < result.tick_records[
        0
    ].phases.index("persist_results")
    assert result.tick_records[0].phases.index("persist_results") < result.tick_records[
        0
    ].phases.index("emit")

    engine = SimulationEngine(core_config("healthy"))
    engine.initial_candidate()
    for _ in range(839):
        engine.step()
    assert engine.state.sim_ms == 839000
    assert engine.state.stage is OtaStage.DOWNLOADING
    assert engine.state.downloaded_bytes == 998_750_000
    final_step = engine.step()
    assert final_step.sim_ms == 840000
    assert engine.state.downloaded_bytes == 1_000_000_000
    assert engine.state.stage is OtaStage.VERIFYING
    assert final_step.candidate is not None
    assert final_step.candidate.heartbeat is True
    assert final_step.candidate.payload.retained_bytes == 1_000_000_000


def test_sim_07_valid_completion_wins_same_tick_watchdog_but_just_before_still_times_out():
    healthy = core_config("healthy")
    exact = healthy.model_copy(update={"watchdog_ms": 1_095_000})
    result = HeadlessRunner(exact).run()
    assert result.final_state.stage is OtaStage.COMPLETED
    assert result.final_state.failure_reason is None
    early = healthy.model_copy(update={"watchdog_ms": 1_094_000})
    timed_out = HeadlessRunner(early).run()
    assert timed_out.final_state.stage is OtaStage.FAILED
    assert timed_out.final_state.failure_reason.value == "SIM_TIMEOUT"
    assert timed_out.final_state.sim_ms == 1_094_000
    assert timed_out.observed_outcome == "UNCONFIRMED"
    assert timed_out.observations[-1].terminal_report is False
    assert timed_out.observations[-1].failure_code is None


def test_sim_10_decimal_mbps_800_seconds_and_fractional_carry():
    engine = SimulationEngine(core_config("healthy"))
    engine.initial_candidate()
    download_start = core_config("healthy").download_start_sim_ms()
    for _ in range(840):
        engine.step()
    assert engine.state.sim_ms - download_start == 800_000
    assert engine.state.downloaded_bytes == 1_000_000_000
    assert engine.state.transferred_bytes == 1_000_000_000
    assert engine.state.stage is OtaStage.VERIFYING
    assert engine.state.fractional_carry == Decimal(0)

    tiny = SimulationConfig(
        package_size_bytes=3,
        bandwidth_mbps=Decimal("0.000004"),
        idle_ms=1000,
        update_available_ms=1000,
        precheck_ms=1000,
        connecting_ms=1000,
        verification_ms=1000,
        ready_hold_ms=1000,
        installation_ms=1000,
        post_install_check_ms=1000,
    )
    tiny_engine = SimulationEngine(tiny)
    tiny_engine.initial_candidate()
    for _ in range(4):
        tiny_engine.step()
    assert tiny_engine.state.stage is OtaStage.DOWNLOADING
    assert tiny_engine.state.downloaded_bytes == 0
    assert tiny_engine.state.fractional_carry == Decimal(0)
    tiny_engine.step()
    assert tiny_engine.state.downloaded_bytes == 0
    assert tiny_engine.state.fractional_carry == Decimal("0.5")
    tiny_engine.step()
    assert tiny_engine.state.downloaded_bytes == 1
    assert tiny_engine.state.fractional_carry == Decimal(0)
    tiny_engine.step()
    assert tiny_engine.state.downloaded_bytes == 1
    assert tiny_engine.state.fractional_carry == Decimal("0.5")
    tiny_engine.step()
    assert tiny_engine.state.downloaded_bytes == 2
    tiny_engine.step()
    assert tiny_engine.state.downloaded_bytes == 2
    assert tiny_engine.state.fractional_carry == Decimal("0.5")
    tiny_engine.step()
    assert tiny_engine.state.downloaded_bytes == 3
    assert tiny_engine.state.transferred_bytes == 3
    assert tiny_engine.state.stage is OtaStage.VERIFYING


def test_sim_11_counters_are_monotonic_and_final_partial_tick_is_capped():
    engine = SimulationEngine(core_config("healthy"))
    engine.initial_candidate()
    previous = (0, 0)
    for _ in range(799):
        engine.step()
        current = (engine.state.downloaded_bytes, engine.state.transferred_bytes)
        assert previous[0] <= current[0] <= 1_000_000_000
        assert previous[1] <= current[1]
        assert current[1] >= current[0]
        assert engine.state.redundant_bytes == current[1] - current[0]
        previous = current
    final = SimulationEngine(
        SimulationConfig(
            package_size_bytes=1000,
            bandwidth_mbps=Decimal("0.0048"),
            idle_ms=1000,
            update_available_ms=1000,
            precheck_ms=1000,
            connecting_ms=1000,
            verification_ms=1000,
            ready_hold_ms=1000,
            installation_ms=1000,
            post_install_check_ms=1000,
        )
    )
    final.initial_candidate()
    for _ in range(4):
        final.step()
    assert final.state.stage is OtaStage.DOWNLOADING
    assert final.state.downloaded_bytes == 0
    final.step()
    assert final.state.stage is OtaStage.DOWNLOADING
    assert final.state.downloaded_bytes == 600
    final.step()
    assert final.state.stage is OtaStage.VERIFYING
    assert final.state.downloaded_bytes == 1000
    assert final.state.transferred_bytes == 1000
    assert final.state.fractional_carry == Decimal(0)
    assert final.state.redundant_bytes == 0


def test_sim_12_checkpoint_loss_example_is_exact():
    from ota_sim.simulation.config import CheckpointLoss

    config = SimulationConfig(
        package_size_bytes=1000,
        bandwidth_mbps=Decimal("0.0048"),
        idle_ms=1000,
        update_available_ms=1000,
        precheck_ms=1000,
        connecting_ms=1000,
        verification_ms=1000,
        ready_hold_ms=1000,
        installation_ms=1000,
        post_install_check_ms=1000,
        faults=Faults(
            checkpoint_losses=(
                CheckpointLoss(at_retained_bytes=600, rollback_bytes=100, wait_ms=1000),
            )
        ),
    )
    engine = SimulationEngine(config)
    engine.initial_candidate()
    seen_downloaded = []
    for _ in range(50):
        step = engine.step()
        seen_downloaded.append(engine.state.downloaded_bytes)
        if step.stage in {OtaStage.VERIFYING, OtaStage.FAILED, OtaStage.COMPLETED}:
            break
    assert engine.state.stage is OtaStage.VERIFYING
    assert engine.state.downloaded_bytes == 1000
    assert engine.state.transferred_bytes == 1100
    assert engine.state.redundant_bytes == 100
    assert engine.state.retries == 1
    assert min(seen_downloaded) >= 0
    assert max(seen_downloaded) <= 1000


def test_sim_13_invalid_numeric_inputs_and_speed_are_rejected_while_zero_is_valid():
    for invalid in [0, -1]:
        with pytest.raises(ValidationError):
            SimulationConfig(package_size_bytes=invalid)
    for invalid in [Decimal("-0.1"), Decimal("NaN"), Decimal("Infinity")]:
        with pytest.raises(ValidationError):
            SimulationConfig(bandwidth_mbps=invalid)
    assert SimulationConfig(bandwidth_mbps=Decimal(0)).bandwidth_mbps == 0
    assert snap(1, 0, throughput=0).throughput_mbps == 0
    assert snap(1, 0, displayed=0).displayed_progress_pct == 0
    assert clamp_displayed_pct(Decimal("-4")) == Decimal(0)
    assert clamp_displayed_pct(Decimal("140")) == Decimal(100)
    assert "eta" not in ObservedSnapshot.model_fields

    valid = {1, 5, 10, 30, 60, 120, "instant"}
    for speed in valid:
        assert validate_playback_speed(speed) == speed
    for bad_speed in (2, 0, -1, 1.5, True, "fast", None, "60"):
        with pytest.raises(ValueError):
            validate_playback_speed(bad_speed)

    zero_bandwidth = core_config("healthy").model_copy(
        update={"bandwidth_mbps": Decimal(0), "watchdog_ms": 60_000}
    )
    result = HeadlessRunner(zero_bandwidth).run()
    assert result.final_state.stage is OtaStage.FAILED
    assert result.final_state.failure_reason.value == "SIM_TIMEOUT"
    assert "eta" not in result.observations[-1].model_dump()


def test_sim_14_watchdog_and_independent_batch_tick_limit_and_hidden_failure():
    assert core_config("healthy").watchdog_ms == 14_400_000
    limited = HeadlessRunner(core_config("healthy"), max_ticks=3).run()
    assert limited.stopped_by_tick_limit is True
    assert limited.ticks == 3
    assert limited.final_state.sim_ms == 3000
    assert limited.final_state.stage is not OtaStage.FAILED
    assert limited.observed_outcome == "PENDING"
    assert limited.final_state.failure_reason is None

    hidden = core_config("healthy").model_copy(
        update={
            "bandwidth_mbps": Decimal(0),
            "watchdog_ms": 60_000,
            "faults": Faults(telemetry_suppression=TelemetrySuppression(after_download_ms=10_000)),
        }
    )
    result = HeadlessRunner(hidden).run()
    assert result.final_state.stage is OtaStage.FAILED
    assert result.final_state.failure_reason.value == "SIM_TIMEOUT"
    assert result.final_state.sim_ms == 60_000
    assert result.observed_outcome == "UNCONFIRMED"
    assert result.observations[-1].terminal_report is False
    assert result.observations[-1].reported_stage is not OtaStage.FAILED


def test_sim_07_phase_order_includes_delivery_and_evaluation():
    result = HeadlessRunner(core_config("healthy"), max_ticks=2).run()
    first = result.tick_records[0]
    assert first.phases == PHASE_ORDER
    assert first.phases.index("commit_transitions") < first.phases.index("deliver_due_observations")
    assert first.phases.index("deliver_due_observations") < first.phases.index("evaluate_rules")
