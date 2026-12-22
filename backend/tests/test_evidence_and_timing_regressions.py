"""Behavioral regressions for transition evidence, delivery timing and guarded edges."""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from ota_sim.composition.headless import HeadlessRunner
from ota_sim.diagnostics.contracts import FindingStatus
from ota_sim.diagnostics.engine import evaluate
from ota_sim.diagnostics.policy import load_policy_v1
from ota_sim.observation.contracts import ObservedSnapshot, OtaStage
from ota_sim.simulation.config import (
    CheckpointLoss,
    Faults,
    NetworkOutage,
    SimulationConfig,
    TelemetrySuppression,
    TransferFreeze,
)
from ota_sim.simulation.edges import InvalidTransition
from ota_sim.simulation.engine import SimulationEngine
from ota_sim.simulation.scenarios import core_config
from tests.helpers import snap
from tests.test_diagnostics_rules import low_series, mismatch_series, stall_series

POLICY = load_policy_v1()


def _latency(observations, pattern_ms):
    return [
        observation.model_copy(
            update={
                "delivered_sim_ms": observation.source_sim_ms + pattern_ms[index % len(pattern_ms)]
            }
        )
        for index, observation in enumerate(observations)
    ]


def _with_faults(config: SimulationConfig, **faults) -> SimulationConfig:
    return config.model_copy(update={"faults": config.faults.model_copy(update=faults)})


# -------------------------------------------------------- G1: transitions are evidence


def test_transition_outage_report_suspends_an_open_stall():
    config = _with_faults(
        core_config("actual_stall"),
        network_outages=(NetworkOutage(at_download_ms=521_000, duration_ms=30_000),),
    )
    result = HeadlessRunner(config).run()
    at_523 = evaluate(result.observations, POLICY, config.download_start_sim_ms() + 523_000)
    stall = at_523.finding("DOWNLOAD_STALLED")
    assert stall is not None
    assert stall.status is FindingStatus.SUSPENDED
    assert stall.status_reason == "NETWORK_DISCONNECTED"
    assert stall.detected_sim_ms == 560_000


def test_outage_transition_resets_stall_window_and_reopens_at_624000():
    config = _with_faults(
        core_config("actual_stall"),
        network_outages=(NetworkOutage(at_download_ms=461_000, duration_ms=2_000),),
    )
    result = HeadlessRunner(config).run()
    before = evaluate(result.observations, POLICY, 623_000)
    assert before.finding("DOWNLOAD_STALLED") is None
    at_624 = evaluate(result.observations, POLICY, 624_000)
    stall = at_624.finding("DOWNLOAD_STALLED")
    assert stall is not None
    assert stall.status is FindingStatus.OPEN
    assert stall.detected_sim_ms == 624_000


def test_checkpoint_loss_transition_resets_stall_window_until_565000():
    config = core_config("actual_stall").model_copy(
        update={
            "faults": core_config("actual_stall").faults.model_copy(
                update={
                    "transfer_freeze": TransferFreeze(at_download_ms=402_000),
                    "checkpoint_losses": (
                        CheckpointLoss(
                            at_retained_bytes=501_250_000,
                            rollback_bytes=1_250_000,
                            wait_ms=3_000,
                        ),
                    ),
                }
            )
        }
    )
    result = HeadlessRunner(config).run()
    assert evaluate(result.observations, POLICY, 564_000).finding("DOWNLOAD_STALLED") is None
    at_565 = evaluate(result.observations, POLICY, 565_000)
    stall = at_565.finding("DOWNLOAD_STALLED")
    assert stall is not None
    assert stall.detected_sim_ms == 565_000


def test_frequent_outages_at_three_mbps_do_not_create_low_throughput_claim():
    outages = tuple(
        NetworkOutage(at_download_ms=1000 + 5000 * index, duration_ms=2000) for index in range(20)
    )
    config = core_config("healthy").model_copy(
        update={
            "bandwidth_mbps": Decimal("3"),
            "faults": core_config("healthy").faults.model_copy(update={"network_outages": outages}),
        }
    )
    result = HeadlessRunner(config).run()
    at_130 = evaluate(result.observations, POLICY, 130_000)
    assert at_130.finding("NETWORK_THROUGHPUT_LOW") is None
    assert result.diagnostics.finding("NETWORK_THROUGHPUT_LOW") is None


def test_verifying_transition_report_clears_low_at_843000_not_next_heartbeat():
    config = SimulationConfig(bandwidth_mbps=Decimal("1"), package_size_bytes=100_375_000)
    result = HeadlessRunner(config).run()
    before = evaluate(result.observations, POLICY, 842_000)
    assert before.finding("NETWORK_THROUGHPUT_LOW").status is FindingStatus.OPEN
    at_843 = evaluate(result.observations, POLICY, 843_000)
    finding = at_843.finding("NETWORK_THROUGHPUT_LOW")
    assert finding.status is FindingStatus.RESOLVED
    assert finding.resolved_sim_ms == 843_000
    assert finding.resolution.value == "RECOVERED"


def test_suppressed_terminal_transfer_but_delivered_verifying_report_clears_low_at_243000():
    config = SimulationConfig(
        bandwidth_mbps=Decimal("1"),
        package_size_bytes=25_375_000,
        faults=Faults(telemetry_suppression=TelemetrySuppression(after_download_ms=203_000)),
    )
    result = HeadlessRunner(config).run()
    at_242 = evaluate(result.observations, POLICY, 242_000)
    assert at_242.finding("NETWORK_THROUGHPUT_LOW").status is FindingStatus.OPEN
    at_243 = evaluate(result.observations, POLICY, 243_000)
    finding = at_243.finding("NETWORK_THROUGHPUT_LOW")
    assert finding.status is FindingStatus.RESOLVED
    assert finding.resolved_sim_ms == 243_000
    assert result.observed_outcome == "UNCONFIRMED"


def test_first_downloading_transition_report_starts_stall_clock_at_42000_opens_162000():
    config = SimulationConfig(bandwidth_mbps=Decimal("0"), connecting_ms=17_000)
    result = HeadlessRunner(config).run()
    assert evaluate(result.observations, POLICY, 161_000).finding("DOWNLOAD_STALLED") is None
    at_162 = evaluate(result.observations, POLICY, 162_000)
    stall = at_162.finding("DOWNLOAD_STALLED")
    assert stall is not None
    assert stall.status is FindingStatus.OPEN
    assert stall.detected_sim_ms == 162_000


def test_disconnect_transition_report_suspends_low_without_refresh():
    config = SimulationConfig(
        bandwidth_mbps=Decimal("1"),
        faults=Faults(network_outages=(NetworkOutage(at_download_ms=101_000, duration_ms=30_000),)),
    )
    result = HeadlessRunner(config).run()
    at_144 = evaluate(result.observations, POLICY, 144_000)
    finding = at_144.finding("NETWORK_THROUGHPUT_LOW")
    assert finding.status is FindingStatus.SUSPENDED
    assert finding.status_reason == "NETWORK_DISCONNECTED"
    assert finding.last_seen_sim_ms == 140_000


# -------------------------------------------------------- G2: source-time contiguity


@pytest.mark.parametrize(
    "latency_pattern_ms",
    [[0, 1000], [1000, 0, 2000]],
    ids=["zero_one", "one_zero_two"],
)
def test_uneven_delivery_latency_preserves_stall_low_and_mismatch(latency_pattern_ms):
    stall = evaluate(_latency(stall_series(150_000), latency_pattern_ms), POLICY, 130_000)
    stall_finding = stall.finding("DOWNLOAD_STALLED")
    assert stall_finding is not None
    assert 120_000 <= stall_finding.detected_sim_ms <= 122_000
    assert stall.summary.value == "ABNORMAL_OBSERVATION"

    low = evaluate(
        _latency(low_series("1", until_ms=120_000), latency_pattern_ms),
        POLICY,
        100_000,
    )
    low_finding = low.finding("NETWORK_THROUGHPUT_LOW")
    assert low_finding is not None
    assert 90_000 <= low_finding.detected_sim_ms <= 92_000

    mismatch = evaluate(
        _latency(mismatch_series(until_ms=60_000), latency_pattern_ms),
        POLICY,
        45_000,
    )
    mismatch_finding = mismatch.finding("PROGRESS_REPORTING_MISMATCH")
    assert mismatch_finding is not None
    assert 35_000 <= mismatch_finding.detected_sim_ms <= 37_000


@pytest.mark.parametrize("latency_ms", [2_000, 6_000, 10_000], ids=["2s", "6s", "10s"])
def test_constant_delivery_latency_still_finds_stall_low_and_mismatch(latency_ms):
    stall = evaluate(
        _latency(stall_series(150_000), [latency_ms]), POLICY, 120_000 + latency_ms
    ).finding("DOWNLOAD_STALLED")
    assert stall is not None
    assert stall.detected_sim_ms == 120_000 + latency_ms
    low = evaluate(
        _latency(low_series("1", until_ms=120_000), [latency_ms]),
        POLICY,
        90_000 + latency_ms,
    ).finding("NETWORK_THROUGHPUT_LOW")
    assert low is not None
    assert low.detected_sim_ms == 90_000 + latency_ms
    mismatch = evaluate(
        _latency(mismatch_series(until_ms=60_000), [latency_ms]),
        POLICY,
        35_000 + latency_ms,
    ).finding("PROGRESS_REPORTING_MISMATCH")
    assert mismatch is not None
    assert mismatch.detected_sim_ms == 35_000 + latency_ms


def test_missing_source_heartbeat_resets_windows_even_with_uneven_delivery():
    observations = _latency(
        [
            observation
            for observation in low_series("1", until_ms=160_000)
            if observation.source_sim_ms != 50_000
        ],
        [0, 1000],
    )
    assert evaluate(observations, POLICY, 90_000).finding("NETWORK_THROUGHPUT_LOW") is None
    result = evaluate(observations, POLICY, 145_000)
    finding = result.finding("NETWORK_THROUGHPUT_LOW")
    assert finding is not None
    assert finding.detected_sim_ms == 145_000


def test_four_second_profile_low_opens_with_complete_at_least_30s_window():
    policy = POLICY.model_copy(update={"expected_heartbeat_ms": 4000, "profile": "heartbeat-4000"})
    observations = []
    for index, sim_ms in enumerate(range(0, 470_001, 4000)):
        observations.append(
            snap(
                index + 1,
                sim_ms,
                retained=index * 500_000,
                package=10_000_000_000,
                displayed="0",
                throughput="1",
            )
        )
    result = evaluate(observations, policy, 470_000)
    finding = result.finding("NETWORK_THROUGHPUT_LOW")
    assert finding is not None
    assert finding.status is FindingStatus.OPEN
    assert finding.detected_sim_ms == 92_000
    assert finding.compared_values["mean_mbps"] == "1.000"


# ---------------------------------------------------------- G3: retry history integrity


def test_first_report_retry_count_is_baseline_not_excessive_retries():
    observations = [
        snap(index + 1, sim_ms, retained=0, displayed=0, throughput=0, retries=7)
        for index, sim_ms in enumerate(range(0, 101_000, 5000))
    ]
    for now in (0, 30_000, 60_000, 100_000):
        assert evaluate(observations, POLICY, now).finding("EXCESSIVE_RETRIES") is None


def test_retry_jump_across_telemetry_gap_is_not_attributed_six_retries_at_resume():
    losses = tuple(
        CheckpointLoss(
            at_retained_bytes=200_000_000 + index * 50_000_000,
            rollback_bytes=0,
            wait_ms=210_000,
        )
        for index in range(6)
    )
    config = SimulationConfig(
        faults=Faults(
            checkpoint_losses=losses,
            telemetry_suppression=TelemetrySuppression(
                after_download_ms=150_000, resume_at_download_ms=1_700_000
            ),
        )
    )
    result = HeadlessRunner(config).run()
    assert result.final_state.retries == 6
    assert result.diagnostics.finding("EXCESSIVE_RETRIES") is None
    at_resume = evaluate(result.observations, POLICY, 1_745_000)
    assert at_resume.finding("EXCESSIVE_RETRIES") is None


def test_suspended_retry_finding_resolves_after_fresh_quiet_progress_about_770_to_775():
    losses = tuple(
        CheckpointLoss(
            at_retained_bytes=10_000_000 * (index + 1),
            rollback_bytes=0,
            wait_ms=1_000,
        )
        for index in range(7)
    )
    config = SimulationConfig(
        package_size_bytes=2_000_000_000,
        bandwidth_mbps=Decimal("10"),
        faults=Faults(
            checkpoint_losses=losses,
            telemetry_suppression=TelemetrySuppression(
                after_download_ms=100_000, resume_at_download_ms=130_000
            ),
        ),
    )
    result = HeadlessRunner(config).run()
    assert result.final_state.stage is OtaStage.COMPLETED
    mid = evaluate(result.observations, POLICY, 200_000)
    assert mid.finding("EXCESSIVE_RETRIES").status is FindingStatus.SUSPENDED
    finding = result.diagnostics.finding("EXCESSIVE_RETRIES")
    assert finding is not None
    assert finding.status is FindingStatus.RESOLVED
    assert finding.resolved_sim_ms is not None
    assert 770_000 <= finding.resolved_sim_ms <= 775_000


# ------------------------------------------------------ G4: outage re-entry scheduling


def test_second_scheduled_outage_pauses_at_121000_on_reentry_before_any_bytes():
    config = SimulationConfig(
        faults=Faults(
            network_outages=(
                NetworkOutage(at_download_ms=100_000, duration_ms=20_000),
                NetworkOutage(at_download_ms=121_000, duration_ms=20_000),
            )
        )
    )
    result = HeadlessRunner(config).run()
    start = config.download_start_sim_ms()
    paused = [
        transition
        for transition in result.transitions
        if transition.from_stage is OtaStage.DOWNLOADING
        and transition.to_stage is OtaStage.TRANSFER_PAUSED
    ]
    assert [transition.sim_ms - start for transition in paused] == [100_000, 121_000]
    tick = next(record for record in result.tick_records if record.sim_ms == start + 121_000)
    assert tick.retained_bytes_delta == 0
    assert tick.transferred_bytes_delta == 0
    assert [(item.from_stage, item.to_stage) for item in tick.transitions] == [
        (OtaStage.CONNECTING, OtaStage.DOWNLOADING),
        (OtaStage.DOWNLOADING, OtaStage.TRANSFER_PAUSED),
    ]


def test_expired_outage_is_not_replayed_after_checkpoint_loss_reentry():
    config = SimulationConfig(
        faults=Faults(
            checkpoint_losses=(
                CheckpointLoss(
                    at_retained_bytes=125_000_000,
                    rollback_bytes=0,
                    wait_ms=20_000,
                ),
            ),
            network_outages=(NetworkOutage(at_download_ms=102_000, duration_ms=10_000),),
        )
    )
    result = HeadlessRunner(config).run()
    assert result.final_state.stage is OtaStage.COMPLETED
    assert any(t.to_stage is OtaStage.RETRY_WAIT for t in result.transitions)
    assert all(t.to_stage is not OtaStage.TRANSFER_PAUSED for t in result.transitions)


# ------------------------------------------------------- G5: numeric and config bounds


def test_observation_numeric_fields_are_bound_before_evaluation():
    valid = snap(1, 0, retained=0, displayed=0).model_dump()
    invalid_values = {
        "throughput_mbps": "1e30",
        "retained_bytes": 1_000_000_000_000_001,
        "package_size_bytes": 1_000_000_000_000_001,
        "storage_available_bytes": 1_000_000_000_000_001,
        "retries": 1_000_001,
        "latency_ms": 86_400_001,
        "source_sequence": 2_147_483_648,
        "source_sim_ms": 2_147_483_648,
        "delivered_sim_ms": 2_147_483_648,
    }
    for field, value in invalid_values.items():
        with pytest.raises(ValidationError):
            ObservedSnapshot.model_validate(valid | {field: value})
    with pytest.raises(ValidationError):
        SimulationConfig(bandwidth_mbps=Decimal("1e30"))
    with pytest.raises(ValidationError):
        SimulationConfig(package_size_bytes=1_000_000_000_000_001)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("vehicle_id", "Synthetic Sedan LR"),
        ("vehicle_profile", "Synthetic Sedan LR"),
        ("initial_version", "version with space"),
        ("target_version", "target version"),
    ],
)
def test_simulation_config_strings_follow_the_identifier_rule(field, value):
    with pytest.raises(ValidationError):
        SimulationConfig(**{field: value})
    valid = SimulationConfig(**{field: value.replace(" ", "-")})
    assert getattr(valid, field) == value.replace(" ", "-")


# ----------------------------------------------------- G6: deliberate-break guard tests


def test_real_engine_transition_rejects_forbidden_edge_without_side_effects():
    engine = SimulationEngine(SimulationConfig())
    engine.initial_candidate()
    before_stage = engine.state.stage
    before_transitions = list(engine.transitions)
    with pytest.raises(InvalidTransition):
        engine._transition(OtaStage.COMPLETED, "NORMAL", now=0)
    assert engine.state.stage is before_stage
    assert engine.transitions == before_transitions


def test_missing_source_heartbeat_clears_mismatch_clear_timer_at_60_but_clears_at_75():
    observations = [
        observation
        for observation in mismatch_series(open_until_ms=45_000, clear_gap="2", until_ms=90_000)
        if observation.source_sim_ms != 55_000
    ]
    at_60 = evaluate(observations, POLICY, 60_000).finding("PROGRESS_REPORTING_MISMATCH")
    assert at_60.status is FindingStatus.OPEN
    assert at_60.resolved_sim_ms is None
    at_75 = evaluate(observations, POLICY, 75_000).finding("PROGRESS_REPORTING_MISMATCH")
    assert at_75.status is FindingStatus.RESOLVED
    assert at_75.resolved_sim_ms == 75_000


def _retry_window_boundary_history() -> list[ObservedSnapshot]:
    boundary_now = 700_000
    event_times = [100_000, 695_000, 696_000, 697_000, 698_000, 699_000]
    times = sorted(set(range(0, boundary_now + 1, 5000)) | set(event_times))
    observations = []
    for index, sim_ms in enumerate(times):
        retries = sum(1 for event_ms in event_times if event_ms <= sim_ms)
        observations.append(
            snap(
                index + 1,
                sim_ms,
                retained=sim_ms * 1000,
                package=10_000_000_000,
                displayed="0",
                throughput="10",
                retries=retries,
            )
        )
    return observations


def test_excessive_retry_window_boundary_is_strict_and_not_1000ms_wider():
    observations = _retry_window_boundary_history()
    inside = evaluate(observations, POLICY, 699_000).finding("EXCESSIVE_RETRIES")
    assert inside is not None
    assert inside.status is FindingStatus.OPEN
    assert inside.detected_sim_ms == 699_000
    at_boundary = evaluate(observations, POLICY, 700_000).finding("EXCESSIVE_RETRIES")
    assert at_boundary.status is FindingStatus.OPEN
    assert at_boundary.last_seen_sim_ms == 699_000
    outside = evaluate(observations, POLICY, 701_000).finding("EXCESSIVE_RETRIES")
    assert outside.status is FindingStatus.OPEN
    assert outside.last_seen_sim_ms == 699_000


def test_stale_last_seen_and_age_advance_without_a_new_report():
    observations = [snap(1, 0, retained=0, displayed=0)]
    at_15 = evaluate(observations, POLICY, 15_000).finding("TELEMETRY_STALE")
    assert at_15.last_seen_sim_ms == 15_000
    assert at_15.compared_values["age_ms"] == 15_000
    at_20 = evaluate(observations, POLICY, 20_000).finding("TELEMETRY_STALE")
    assert at_20.last_seen_sim_ms == 20_000
    assert at_20.compared_values["age_ms"] == 20_000


def test_failed_report_without_failure_code_is_rejected_at_observation_boundary():
    valid = snap(
        1,
        15_000,
        stage=OtaStage.FAILED,
        retained=0,
        displayed=0,
        throughput=0,
        failure_code="TRANSFER_TIMEOUT",
    ).model_dump()
    with pytest.raises(ValidationError):
        ObservedSnapshot.model_validate(valid | {"failure_code": None})


def test_terminal_report_flag_must_match_reported_stage():
    downloading = snap(1, 0, stage=OtaStage.DOWNLOADING, retained=0, displayed=0).model_dump()
    with pytest.raises(ValidationError):
        ObservedSnapshot.model_validate(downloading | {"terminal_report": True})
    completed = snap(
        2,
        1000,
        stage=OtaStage.COMPLETED,
        retained=1000,
        package=1000,
        displayed=100,
        throughput=0,
        reported_version="SYN-1.5.0",
    ).model_dump()
    with pytest.raises(ValidationError):
        ObservedSnapshot.model_validate(completed | {"terminal_report": False})
