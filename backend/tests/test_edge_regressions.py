"""Named regressions for telemetry evidence, timing and validation edges.

These tests exercise the edge cases that the original M1 suite missed.
"""

from __future__ import annotations

import re
from decimal import Decimal
from pathlib import Path

import pytest
from pydantic import ValidationError

from ota_sim.composition.headless import PHASE_ORDER, HeadlessRunner
from ota_sim.diagnostics.contracts import EvidenceGrade, FindingStatus
from ota_sim.diagnostics.engine import evaluate, normalize_result
from ota_sim.diagnostics.policy import load_policy_v1
from ota_sim.observation.contracts import ObservedSnapshot, OtaStage
from ota_sim.simulation.config import (
    CheckpointLoss,
    DisplayFreeze,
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
ROOT = Path(__file__).resolve().parents[2]


def _shift_delivery(observations, latency_ms: int):
    return [
        observation.model_copy(update={"delivered_sim_ms": observation.source_sim_ms + latency_ms})
        for observation in observations
    ]


def _retry_history(*, until_ms: int, retry_times: list[int], grow_after_last: bool = True):
    observations = []
    retained = 0
    for index, sim_ms in enumerate(range(0, until_ms + 1, 5000)):
        if index and (grow_after_last or sim_ms <= max(retry_times)):
            retained += 6_250_000
        retries = sum(1 for retry_ms in retry_times if retry_ms <= sim_ms)
        throughput = "10" if grow_after_last or sim_ms <= max(retry_times) else "0"
        observations.append(
            snap(
                index + 1,
                sim_ms,
                retained=retained,
                package=10_000_000_000,
                displayed="0",
                throughput=throughput,
                retries=retries,
            )
        )
    return observations


# ------------------------------------------------------------------- Stale freshness


def test_stale_uses_last_heartbeat_not_a_transition_report():
    config = core_config("healthy").model_copy(
        update={
            "connecting_ms": 17_000,
            "faults": Faults(telemetry_suppression=TelemetrySuppression(after_download_ms=0)),
        }
    )
    result = HeadlessRunner(config).run()
    stale = result.diagnostics.finding("TELEMETRY_STALE")
    assert stale is not None
    assert stale.detected_sim_ms == 55_000
    assert stale.first_seen_sim_ms == 55_000
    assert result.observations[-1].source_sim_ms == 42_000
    assert result.observations[-1].heartbeat is False


def test_non_heartbeat_reports_never_refresh_freshness():
    observations = [snap(1, 0, retained=0, displayed=0, throughput=10)]
    for sequence, sim_ms in enumerate(range(7_000, 80_001, 7_000), start=2):
        observations.append(
            snap(
                sequence,
                sim_ms,
                retained=sequence * 1000,
                displayed="0.001",
                throughput=10,
                heartbeat=False,
            )
        )
    result = evaluate(observations, POLICY, 80_000)
    stale = result.finding("TELEMETRY_STALE")
    assert stale is not None
    assert stale.detected_sim_ms == 15_000
    assert stale.first_seen_sim_ms == 15_000
    assert result.summary.value == "INSUFFICIENT_EVIDENCE"


def test_resumed_heartbeats_clear_at_910000_after_62s_verification():
    config = core_config("healthy").model_copy(
        update={
            "verification_ms": 62_000,
            "faults": Faults(
                telemetry_suppression=TelemetrySuppression(
                    after_download_ms=400_000, resume_at_download_ms=862_000
                )
            ),
        }
    )
    result = HeadlessRunner(config).run()
    stale = result.diagnostics.finding("TELEMETRY_STALE")
    assert stale is not None
    assert stale.detected_sim_ms == 455_000
    assert stale.resolved_sim_ms == 910_000
    assert stale.resolution.value == "RECOVERED"


def test_extra_non_heartbeat_report_does_not_count_toward_recovery():
    observations = [
        snap(1, 0, retained=0, displayed=0, throughput=10),
        snap(2, 32_000, retained=100, displayed="0.00001", heartbeat=False),
        snap(3, 35_000, retained=200, displayed="0.00002"),
        snap(4, 40_000, retained=300, displayed="0.00003"),
        snap(5, 45_000, retained=400, displayed="0.00004"),
    ]
    before_second_heartbeat = evaluate(observations, POLICY, 39_000)
    assert before_second_heartbeat.finding("TELEMETRY_STALE").status is FindingStatus.OPEN
    at_second_heartbeat = evaluate(observations, POLICY, 40_000)
    stale = at_second_heartbeat.finding("TELEMETRY_STALE")
    assert stale.status is FindingStatus.RESOLVED
    assert stale.resolved_sim_ms == 40_000


def test_delivered_terminal_report_ends_staleness_without_heartbeat_flag():
    observations = [
        snap(1, 0, retained=0, displayed=0, throughput=10),
        snap(
            2,
            20_000,
            stage=OtaStage.COMPLETED,
            retained=1_000_000_000,
            displayed=100,
            throughput=0,
            terminal=True,
            reported_version="SYN-1.5.0",
            heartbeat=False,
        ),
    ]
    result = evaluate(observations, POLICY, 20_000)
    stale = result.finding("TELEMETRY_STALE")
    assert stale.status is FindingStatus.RESOLVED
    assert stale.resolved_sim_ms == 20_000
    assert stale.resolution.value == "RECOVERED"


# --------------------------------------------------------------- Terminal recovery


def test_unsynchronized_terminal_report_does_not_recover_mismatch():
    config = core_config("healthy").model_copy(
        update={
            "faults": Faults(
                display_freeze=DisplayFreeze(
                    at_download_ms=400_000,
                    until_download_ms=5_000_000,
                    frozen_pct=50,
                )
            )
        }
    )
    result = HeadlessRunner(config).run()
    mismatch = result.diagnostics.finding("PROGRESS_REPORTING_MISMATCH")
    assert mismatch.status is FindingStatus.OPEN
    assert mismatch.resolved_sim_ms is None
    assert result.diagnostics.summary.value == "ABNORMAL_OBSERVATION"
    assert result.observations[-1].reported_stage is OtaStage.COMPLETED
    assert result.observations[-1].displayed_progress_pct == Decimal("50")
    assert result.observations[-1].retained_bytes == 1_000_000_000


def test_mismatch_can_clear_during_verifying_at_865000():
    config = core_config("healthy").model_copy(
        update={
            "faults": Faults(
                display_freeze=DisplayFreeze(
                    at_download_ms=400_000,
                    until_download_ms=810_000,
                    frozen_pct=50,
                )
            )
        }
    )
    result = HeadlessRunner(config).run()
    mismatch = result.diagnostics.finding("PROGRESS_REPORTING_MISMATCH")
    assert mismatch.status is FindingStatus.RESOLVED
    assert mismatch.resolved_sim_ms == 865_000
    assert mismatch.resolution.value == "RECOVERED"


def test_incomplete_completed_report_does_not_recover_stall():
    observations = [
        *stall_series(125_000),
        snap(
            27,
            130_000,
            stage=OtaStage.COMPLETED,
            retained=500_000_000,
            displayed=50,
            throughput=0,
            terminal=True,
            reported_version="SYN-1.5.0",
        ),
    ]
    result = evaluate(observations, POLICY, 130_000)
    stall = result.finding("DOWNLOAD_STALLED")
    assert stall.status is FindingStatus.OPEN
    assert stall.resolved_sim_ms is None
    assert result.summary.value == "ABNORMAL_OBSERVATION"


def test_synchronized_successful_terminal_report_clears_mismatch():
    observations = [
        *mismatch_series(until_ms=35_000),
        snap(
            20,
            40_000,
            stage=OtaStage.COMPLETED,
            retained=1_000_000_000,
            displayed=100,
            throughput=0,
            terminal=True,
            reported_version="SYN-1.5.0",
        ),
    ]
    result = evaluate(observations, POLICY, 40_000)
    mismatch = result.finding("PROGRESS_REPORTING_MISMATCH")
    assert mismatch.status is FindingStatus.RESOLVED
    assert mismatch.resolved_sim_ms == 40_000
    assert result.summary.value == "NORMAL_OPERATION"


# ----------------------------------------------------------- Evidence while active


def test_stall_evidence_and_last_seen_refresh_at_t650():
    result = HeadlessRunner(core_config("actual_stall"), max_ticks=690).run()
    stall = result.diagnostics.finding("DOWNLOAD_STALLED")
    assert stall.status is FindingStatus.OPEN
    assert stall.last_seen_sim_ms == 690_000
    assert stall.compared_values["unchanged_elapsed_ms"] == 250_000


def test_mismatch_evidence_and_last_seen_refresh_at_t650():
    result = HeadlessRunner(core_config("stale_display"), max_ticks=690).run()
    mismatch = result.diagnostics.finding("PROGRESS_REPORTING_MISMATCH")
    assert mismatch.status is FindingStatus.OPEN
    assert mismatch.last_seen_sim_ms == 690_000
    assert mismatch.compared_values["gap_pp"] == "31.250"
    assert mismatch.compared_values["retained_progress_pct"] == "81.250"


def test_low_and_retry_evidence_refresh_while_active():
    low = evaluate(low_series("1", until_ms=120_000), POLICY, 100_000)
    low_finding = low.finding("NETWORK_THROUGHPUT_LOW")
    assert low_finding.status is FindingStatus.OPEN
    assert low_finding.last_seen_sim_ms == 100_000
    assert low_finding.compared_values["window_end_report_sim_ms"] == 100_000

    retry_times = [5_000, 10_000, 15_000, 20_000, 25_000, 30_000]
    retry_series = _retry_history(until_ms=35_000, retry_times=retry_times)
    retry = evaluate(retry_series, POLICY, 35_000)
    retry_finding = retry.finding("EXCESSIVE_RETRIES")
    assert retry_finding.status is FindingStatus.OPEN
    assert retry_finding.last_seen_sim_ms == 35_000


# --------------------------------------------- Closed failure codes and strict types


def _valid_failed_snapshot() -> ObservedSnapshot:
    return snap(
        1,
        0,
        stage=OtaStage.FAILED,
        retained=0,
        displayed=0,
        throughput=0,
        failure_code="TRANSFER_TIMEOUT",
        terminal=True,
    )


def test_failure_code_is_a_closed_reportable_set():
    valid = _valid_failed_snapshot().model_dump()
    with pytest.raises(ValidationError):
        ObservedSnapshot.model_validate(valid | {"failure_code": "scenario=04_A seed=42"})
    with pytest.raises(ValidationError):
        ObservedSnapshot.model_validate(valid | {"failure_code": "SIM_TIMEOUT"})
    result = evaluate([_valid_failed_snapshot()], POLICY, 0)
    assert result.summary.value == "CONFIRMED_FAILURE"
    assert result.findings == ()


def test_other_free_text_fields_reject_hidden_clues_and_coercion():
    valid = snap(1, 0, retained=0, displayed=0, throughput=10).model_dump()
    for field in ("vehicle_id", "vehicle_profile", "reported_version", "target_version"):
        with pytest.raises(ValidationError):
            ObservedSnapshot.model_validate(valid | {field: "scenario=04_A seed=42"})
    for field, value in (
        ("retries", True),
        ("connected", "yes"),
        ("retained_bytes", True),
        ("heartbeat", "true"),
        ("source_sequence", True),
    ):
        with pytest.raises(ValidationError):
            ObservedSnapshot.model_validate(valid | {field: value})


# ------------------------------------ Simulation gates, outages, watchdog and grading


def test_verification_failure_stops_before_install():
    result = HeadlessRunner(
        core_config("healthy").model_copy(update={"faults": Faults(verification_failure=True)})
    ).run()
    assert result.final_state.stage is OtaStage.FAILED
    assert result.final_state.sim_ms == 900_000
    assert result.final_state.failure_reason.value == "VERIFICATION_FAILED"
    assert result.final_state.installed_version == "SYN-1.4.0"
    assert result.observations[-1].failure_code == "VERIFICATION_FAILED"
    assert not any(t.to_stage is OtaStage.INSTALLING for t in result.transitions)
    assert not any(t.to_stage is OtaStage.COMPLETED for t in result.transitions)
    assert result.diagnostics.findings == ()


def test_post_install_check_failure_does_not_complete_or_commit_version():
    result = HeadlessRunner(
        core_config("healthy").model_copy(
            update={"faults": Faults(post_install_check_failure=True)}
        )
    ).run()
    assert result.final_state.stage is OtaStage.FAILED
    assert result.final_state.sim_ms == 1_095_000
    assert result.final_state.failure_reason.value == "POST_INSTALL_CHECK_FAILED"
    assert result.final_state.installed_version == "SYN-1.4.0"
    assert result.observations[-1].failure_code == "POST_INSTALL_CHECK_FAILED"
    assert not any(t.to_stage is OtaStage.COMPLETED for t in result.transitions)


def test_engine_guard_rejects_verifying_at_seven_percent():
    engine = SimulationEngine(SimulationConfig())
    engine.initial_candidate()
    for _ in range(1000):
        if engine.state.downloaded_bytes == 70_000_000:
            break
        engine.step()
    assert engine.state.downloaded_bytes == 70_000_000
    assert engine.state.stage is OtaStage.DOWNLOADING
    before = len(engine.transitions)
    with pytest.raises(InvalidTransition):
        engine._transition(OtaStage.VERIFYING, "NORMAL", now=engine.state.sim_ms)
    assert engine.state.stage is OtaStage.DOWNLOADING
    assert len(engine.transitions) == before


def test_outage_at_zero_pauses_before_bytes_for_20_seconds():
    config = SimulationConfig(
        faults=Faults(network_outages=(NetworkOutage(at_download_ms=0, duration_ms=20_000),))
    )
    result = HeadlessRunner(config, max_ticks=61).run()
    pause = next(
        t
        for t in result.transitions
        if t.from_stage is OtaStage.DOWNLOADING and t.to_stage is OtaStage.TRANSFER_PAUSED
    )
    resume = next(
        t
        for t in result.transitions
        if t.from_stage is OtaStage.TRANSFER_PAUSED and t.to_stage is OtaStage.CONNECTING
    )
    assert pause.sim_ms == 40_000
    assert resume.sim_ms == 60_000
    assert resume.sim_ms - pause.sim_ms == 20_000
    paused_ticks = [
        record for record in result.tick_records if pause.sim_ms <= record.sim_ms < resume.sim_ms
    ]
    assert sum(record.retained_bytes_delta for record in paused_ticks) == 0
    assert sum(record.transferred_bytes_delta for record in paused_ticks) == 0


def test_outage_at_100000_pauses_at_100_and_connects_at_120():
    config = SimulationConfig(
        faults=Faults(network_outages=(NetworkOutage(at_download_ms=100_000, duration_ms=20_000),))
    )
    result = HeadlessRunner(config, max_ticks=160).run()
    pause = next(
        t
        for t in result.transitions
        if t.from_stage is OtaStage.DOWNLOADING and t.to_stage is OtaStage.TRANSFER_PAUSED
    )
    resume = next(
        t
        for t in result.transitions
        if t.from_stage is OtaStage.TRANSFER_PAUSED and t.to_stage is OtaStage.CONNECTING
    )
    assert (pause.sim_ms, resume.sim_ms) == (140_000, 160_000)


def test_tick_work_fields_reflect_real_outage_work():
    config = SimulationConfig(
        faults=Faults(network_outages=(NetworkOutage(at_download_ms=0, duration_ms=20_000),))
    )
    result = HeadlessRunner(config, max_ticks=61).run()
    record = next(record for record in result.tick_records if record.sim_ms == 40_000)
    assert record.phases == PHASE_ORDER
    assert record.retained_bytes_delta == 0
    assert record.transferred_bytes_delta == 0
    assert [(t.from_stage, t.to_stage) for t in record.transitions] == [
        (OtaStage.CONNECTING, OtaStage.DOWNLOADING),
        (OtaStage.DOWNLOADING, OtaStage.TRANSFER_PAUSED),
    ]


def test_watchdog_is_private_and_observed_outcome_unconfirmed():
    config = core_config("healthy").model_copy(
        update={"bandwidth_mbps": Decimal(0), "watchdog_ms": 60_000}
    )
    result = HeadlessRunner(config).run()
    assert result.final_state.stage is OtaStage.FAILED
    assert result.final_state.failure_reason.value == "SIM_TIMEOUT"
    assert result.final_state.sim_ms == 60_000
    assert result.observed_outcome == "UNCONFIRMED"
    assert result.observations[-1].source_sim_ms == 55_000
    assert result.observations[-1].reported_stage is OtaStage.DOWNLOADING
    assert result.observations[-1].terminal_report is False
    assert all(obs.failure_code != "SIM_TIMEOUT" for obs in result.observations)


def test_insufficient_summary_exposes_insufficient_evidence_grade():
    result = evaluate([snap(1, 0, retained=0, displayed=0)], POLICY, 0)
    assert result.summary.value == "INSUFFICIENT_EVIDENCE"
    assert getattr(result, "summary_evidence_grade", None) is EvidenceGrade.INSUFFICIENT
    assert getattr(result, "evidence_grade", None) is EvidenceGrade.INSUFFICIENT
    normal = evaluate(
        [
            snap(1, 0, retained=0, displayed=0),
            snap(2, 1000, retained=1_250_000, displayed="0.125"),
        ],
        POLICY,
        1000,
    )
    assert normal.summary.value == "NORMAL_OPERATION"
    assert normal.summary_evidence_grade is EvidenceGrade.STRONG


# ------------------------------------------------ Delivery latency and rule timing


def test_six_second_delivery_latency_preserves_stall_within_latency():
    baseline = HeadlessRunner(core_config("actual_stall")).run()
    delayed = _shift_delivery(baseline.observations, 6000)
    too_early = evaluate(delayed, POLICY, 560_000)
    assert too_early.finding("DOWNLOAD_STALLED") is None
    result = evaluate(delayed, POLICY, 566_000)
    stall = result.finding("DOWNLOAD_STALLED")
    assert stall is not None
    assert stall.first_seen_sim_ms == 446_000
    assert stall.detected_sim_ms == 566_000
    assert result.summary.value == "ABNORMAL_OBSERVATION"


def test_two_second_delivery_latency_keeps_low_and_mismatch():
    low = _shift_delivery(low_series("1", until_ms=120_000), 2000)
    low_result = evaluate(low, POLICY, 92_000)
    low_finding = low_result.finding("NETWORK_THROUGHPUT_LOW")
    assert low_finding is not None
    assert low_finding.detected_sim_ms == 92_000
    mismatch = _shift_delivery(mismatch_series(open_until_ms=70_000, until_ms=60_000), 2000)
    mismatch_result = evaluate(mismatch, POLICY, 37_000)
    mismatch_finding = mismatch_result.finding("PROGRESS_REPORTING_MISMATCH")
    assert mismatch_finding is not None
    assert mismatch_finding.detected_sim_ms == 37_000


def test_extra_non_heartbeat_report_does_not_delay_low():
    observations = low_series("1", until_ms=150_000)
    extra = snap(
        16,
        73_000,
        retained=9_125_000,
        package=10_000_000_000,
        displayed="0",
        throughput="1",
        heartbeat=False,
    )
    shifted = [
        observation.model_copy(update={"source_sequence": observation.source_sequence + 1})
        if observation.source_sim_ms > 73_000
        else observation
        for observation in observations
    ]
    with_extra = sorted(
        [*shifted, extra],
        key=lambda observation: (
            observation.delivered_sim_ms,
            observation.source_sequence,
        ),
    )
    at_90 = evaluate(with_extra, POLICY, 90_000)
    finding = at_90.finding("NETWORK_THROUGHPUT_LOW")
    assert finding is not None
    assert finding.detected_sim_ms == 90_000


def test_retries_do_not_clear_without_actual_retained_increase():
    retry_times = [5_000, 10_000, 15_000, 20_000, 25_000, 30_000]
    history = _retry_history(
        until_ms=700_000,
        retry_times=retry_times,
        grow_after_last=False,
    )
    result = evaluate(history, POLICY, 630_000)
    finding = result.finding("EXCESSIVE_RETRIES")
    assert finding.status is FindingStatus.OPEN
    assert finding.resolved_sim_ms is None


def test_retry_clear_at_600s_requires_actual_progress_before_and_after():
    retry_times = [5_000, 10_000, 15_000, 20_000, 25_000, 30_000]
    history = _retry_history(
        until_ms=650_000,
        retry_times=retry_times,
        grow_after_last=True,
    )
    before = evaluate(history, POLICY, 629_000)
    assert before.finding("EXCESSIVE_RETRIES").status is FindingStatus.OPEN
    at = evaluate(history, POLICY, 630_000)
    assert at.finding("EXCESSIVE_RETRIES").status is FindingStatus.RESOLVED
    assert at.finding("EXCESSIVE_RETRIES").resolved_sim_ms == 630_000
    after = evaluate(history, POLICY, 631_000)
    assert after.finding("EXCESSIVE_RETRIES").resolved_sim_ms == 630_000


# ------------------------------------------------------ Boundary mutation guards


def test_sim_02_network_outage_resumes_and_retry_wait_is_honored():
    network_config = SimulationConfig(
        faults=Faults(network_outages=(NetworkOutage(at_download_ms=100_000, duration_ms=20_000),))
    )
    network = HeadlessRunner(network_config, max_ticks=160).run()
    assert network.final_state.stage is OtaStage.CONNECTING
    assert any(
        transition.from_stage is OtaStage.TRANSFER_PAUSED
        and transition.to_stage is OtaStage.CONNECTING
        and transition.sim_ms == 160_000
        for transition in network.transitions
    )

    retry_config = SimulationConfig(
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
                CheckpointLoss(at_retained_bytes=600, rollback_bytes=100, wait_ms=5000),
            )
        ),
    )
    engine = SimulationEngine(retry_config)
    engine.initial_candidate()
    for _ in range(20):
        step = engine.step()
        if step.stage is OtaStage.RETRY_WAIT:
            break
    assert step.stage is OtaStage.RETRY_WAIT
    retry_started_ms = step.sim_ms
    resume_ms = None
    for _ in range(20):
        step = engine.step()
        if step.stage is OtaStage.CONNECTING:
            resume_ms = step.sim_ms
            break
    assert resume_ms == retry_started_ms + 5000
    assert engine.state.stage is OtaStage.CONNECTING


def test_sim_10_fractional_carry_survives_whole_byte_advance():
    config = SimulationConfig(
        package_size_bytes=3,
        bandwidth_mbps=Decimal("0.000006"),
        idle_ms=1000,
        update_available_ms=1000,
        precheck_ms=1000,
        connecting_ms=1000,
        verification_ms=1000,
        ready_hold_ms=1000,
        installation_ms=1000,
        post_install_check_ms=1000,
    )
    engine = SimulationEngine(config)
    engine.initial_candidate()
    for _ in range(4):
        engine.step()
    assert engine.state.stage is OtaStage.DOWNLOADING
    engine.step()
    assert (engine.state.downloaded_bytes, engine.state.fractional_carry) == (
        0,
        Decimal("0.75"),
    )
    engine.step()
    assert engine.state.downloaded_bytes == 1
    assert engine.state.fractional_carry == Decimal("0.5")
    engine.step()
    assert engine.state.downloaded_bytes == 2
    assert engine.state.fractional_carry == Decimal("0.25")
    engine.step()
    assert engine.state.downloaded_bytes == 3
    assert engine.state.stage is OtaStage.VERIFYING


def test_sim_11_outage_preserves_retained_and_transferred_counters():
    config = SimulationConfig(
        faults=Faults(network_outages=(NetworkOutage(at_download_ms=6000, duration_ms=5000),))
    )
    engine = SimulationEngine(config)
    engine.initial_candidate()
    for _ in range(120):
        step = engine.step()
        if step.stage is OtaStage.TRANSFER_PAUSED:
            break
    assert step.stage is OtaStage.TRANSFER_PAUSED
    before = (engine.state.downloaded_bytes, engine.state.transferred_bytes)
    assert before == (7_500_000, 7_500_000)
    while engine.state.stage is OtaStage.TRANSFER_PAUSED:
        engine.step()
        assert (engine.state.downloaded_bytes, engine.state.transferred_bytes) == before
    assert engine.state.stage is OtaStage.CONNECTING
    assert engine.state.redundant_bytes == 0


def test_sim_12_checkpoint_loss_counters_at_each_phase():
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
    for _ in range(4):
        engine.step()
    step = engine.step()
    assert step.stage is OtaStage.RETRY_WAIT
    assert (engine.state.downloaded_bytes, engine.state.transferred_bytes) == (500, 600)
    assert engine.state.redundant_bytes == 100
    step = engine.step()
    assert step.stage is OtaStage.CONNECTING
    assert (engine.state.downloaded_bytes, engine.state.transferred_bytes) == (500, 600)
    step = engine.step()
    assert step.stage is OtaStage.DOWNLOADING
    assert engine.state.retries == 1
    step = engine.step()
    assert step.stage is OtaStage.VERIFYING
    assert (engine.state.downloaded_bytes, engine.state.transferred_bytes) == (
        1000,
        1100,
    )
    assert engine.state.redundant_bytes == 100


def test_dia_03_recovery_spacing_is_exact_and_resets():
    reset_history = [
        snap(1, 0, retained=0, displayed=0),
        snap(2, 30_000, retained=100, displayed="0.00001"),
        snap(3, 38_000, retained=200, displayed="0.00002"),
        snap(4, 43_000, retained=300, displayed="0.00003"),
    ]
    at_38 = evaluate(reset_history, POLICY, 38_000)
    assert at_38.finding("TELEMETRY_STALE").status is FindingStatus.OPEN
    at_43 = evaluate(reset_history, POLICY, 43_000)
    assert at_43.finding("TELEMETRY_STALE").status is FindingStatus.RESOLVED
    assert at_43.finding("TELEMETRY_STALE").resolved_sim_ms == 43_000

    too_close = [
        snap(1, 0, retained=0, displayed=0),
        snap(2, 30_000, retained=100, displayed="0.00001"),
        snap(3, 34_000, retained=200, displayed="0.00002"),
        snap(4, 40_000, retained=300, displayed="0.00003"),
        snap(5, 45_000, retained=400, displayed="0.00004"),
    ]
    assert (
        evaluate(too_close, POLICY, 34_000).finding("TELEMETRY_STALE").status is FindingStatus.OPEN
    )
    assert (
        evaluate(too_close, POLICY, 40_000).finding("TELEMETRY_STALE").status is FindingStatus.OPEN
    )
    assert (
        evaluate(too_close, POLICY, 45_000).finding("TELEMETRY_STALE").status
        is FindingStatus.RESOLVED
    )


def test_dia_02_heartbeat_gap_resets_stall_low_and_mismatch_windows():
    stall = [
        snap(index + 1, t, retained=0, displayed=0, throughput=0)
        for index, t in enumerate([*range(0, 55_000, 5000), *range(60_000, 185_000, 5000)])
    ]
    assert not any(
        finding.code == "DOWNLOAD_STALLED" for finding in evaluate(stall, POLICY, 120_000).findings
    )
    stall_result = evaluate(stall, POLICY, 180_000)
    assert stall_result.finding("DOWNLOAD_STALLED").detected_sim_ms == 180_000

    low = [
        observation
        for observation in low_series("1", until_ms=160_000)
        if observation.source_sim_ms != 50_000
    ]
    assert not any(
        finding.code == "NETWORK_THROUGHPUT_LOW"
        for finding in evaluate(low, POLICY, 90_000).findings
    )
    low_result = evaluate(low, POLICY, 145_000)
    assert low_result.finding("NETWORK_THROUGHPUT_LOW").detected_sim_ms == 145_000

    mismatch = [
        observation
        for observation in mismatch_series(open_until_ms=70_000, until_ms=90_000)
        if observation.source_sim_ms != 20_000
    ]
    assert not any(
        finding.code == "PROGRESS_REPORTING_MISMATCH"
        for finding in evaluate(mismatch, POLICY, 35_000).findings
    )
    mismatch_result = evaluate(mismatch, POLICY, 60_000)
    assert mismatch_result.finding("PROGRESS_REPORTING_MISMATCH").detected_sim_ms == 60_000


def test_dia_05_low_rejects_window_with_nonpositive_delta():
    observations = []
    retained = 0
    for index, sim_ms in enumerate(range(0, 140_001, 5000)):
        if index and sim_ms != 25_000:
            retained += 625_000
        observations.append(
            snap(
                index + 1,
                sim_ms,
                retained=retained,
                package=10_000_000_000,
                displayed="0",
                throughput="1",
            )
        )
    assert not any(
        finding.code == "NETWORK_THROUGHPUT_LOW"
        for finding in evaluate(observations, POLICY, 90_000).findings
    )
    result = evaluate(observations, POLICY, 115_000)
    assert result.finding("NETWORK_THROUGHPUT_LOW").detected_sim_ms == 115_000


def test_dia_06_mismatch_requires_byte_progress_and_absolute_clear_gap():
    stalled_display = [
        snap(index + 1, t, retained=500_000_000, displayed="35", throughput="10")
        for index, t in enumerate(range(0, 60_001, 5000))
    ]
    assert not any(
        finding.code == "PROGRESS_REPORTING_MISMATCH"
        for finding in evaluate(stalled_display, POLICY, 50_000).findings
    )

    observations = []
    for index, sim_ms in enumerate(range(0, 70_001, 5000)):
        retained = 500_000_000 + index * 1_000_000
        actual = Decimal(retained) * Decimal(100) / Decimal(1_000_000_000)
        if index == 0:
            displayed = actual
        elif sim_ms < 40_000:
            displayed = actual - Decimal("10.1")
        else:
            displayed = actual + 5
        observations.append(
            snap(
                index + 1,
                sim_ms,
                retained=retained,
                displayed=displayed,
                throughput="10",
            )
        )
    at_55 = evaluate(observations, POLICY, 55_000)
    mismatch = at_55.finding("PROGRESS_REPORTING_MISMATCH")
    assert mismatch.status is FindingStatus.OPEN
    assert mismatch.resolved_sim_ms is None


@pytest.mark.parametrize(
    ("code", "make_observation", "evaluation_ms", "reason"),
    [
        (
            "DOWNLOAD_STALLED",
            lambda index, sim_ms, stage, connected: snap(
                index,
                sim_ms,
                stage=stage,
                retained=0,
                displayed=0,
                throughput=0,
                connected=connected,
            ),
            125_000,
            "NETWORK_DISCONNECTED",
        ),
        (
            "DOWNLOAD_STALLED",
            lambda index, sim_ms, stage, connected: snap(
                index,
                sim_ms,
                stage=stage,
                retained=0,
                displayed=0,
                throughput=0,
                connected=connected,
            ),
            125_000,
            "STAGE_VERIFYING",
        ),
        (
            "NETWORK_THROUGHPUT_LOW",
            lambda index, sim_ms, stage, connected: snap(
                index,
                sim_ms,
                stage=stage,
                retained=11_875_000,
                package=10_000_000_000,
                displayed=0,
                throughput=1,
                connected=connected,
            ),
            95_000,
            "NETWORK_DISCONNECTED",
        ),
        (
            "NETWORK_THROUGHPUT_LOW",
            lambda index, sim_ms, stage, connected: snap(
                index,
                sim_ms,
                stage=stage,
                retained=11_875_000,
                package=10_000_000_000,
                displayed=0,
                throughput=1,
                connected=connected,
            ),
            95_000,
            "STAGE_VERIFYING",
        ),
    ],
)
def test_open_low_or_stall_suspends_on_disconnect_or_stage_change(
    code, make_observation, evaluation_ms, reason
):
    if code == "DOWNLOAD_STALLED":
        observations = stall_series(120_000)
        next_sim_ms = 125_000
        stage = OtaStage.VERIFYING if reason.startswith("STAGE_") else OtaStage.DOWNLOADING
        connected = reason == "STAGE_VERIFYING"
        observations.append(make_observation(len(observations) + 1, next_sim_ms, stage, connected))
    else:
        observations = low_series("1", until_ms=90_000)
        next_sim_ms = 95_000
        stage = OtaStage.VERIFYING if reason.startswith("STAGE_") else OtaStage.DOWNLOADING
        connected = reason == "STAGE_VERIFYING"
        observations.append(make_observation(len(observations) + 1, next_sim_ms, stage, connected))
    result = evaluate(observations, POLICY, evaluation_ms)
    finding = result.finding(code)
    assert finding.status is FindingStatus.SUSPENDED
    assert finding.status_reason == reason


def test_suspended_low_and_mismatch_do_not_resume_immediately():
    low = [
        observation
        for observation in low_series("1", until_ms=250_000)
        if not 100_000 <= observation.source_sim_ms <= 125_000
    ]
    low_at_135 = evaluate(low, POLICY, 135_000)
    assert low_at_135.finding("TELEMETRY_STALE").status is FindingStatus.RESOLVED
    assert low_at_135.finding("NETWORK_THROUGHPUT_LOW").status is FindingStatus.SUSPENDED
    low_at_200 = evaluate(low, POLICY, 200_000)
    assert low_at_200.finding("NETWORK_THROUGHPUT_LOW").status is FindingStatus.SUSPENDED
    low_at_220 = evaluate(low, POLICY, 220_000)
    assert low_at_220.finding("NETWORK_THROUGHPUT_LOW").status is FindingStatus.OPEN

    mismatch = [
        observation
        for observation in mismatch_series(open_until_ms=300_000, until_ms=300_000)
        if not 50_000 <= observation.source_sim_ms <= 75_000
    ]
    mismatch_at_85 = evaluate(mismatch, POLICY, 85_000)
    assert mismatch_at_85.finding("PROGRESS_REPORTING_MISMATCH").status is FindingStatus.SUSPENDED
    mismatch_at_100 = evaluate(mismatch, POLICY, 100_000)
    assert mismatch_at_100.finding("PROGRESS_REPORTING_MISMATCH").status is FindingStatus.SUSPENDED
    mismatch_at_115 = evaluate(mismatch, POLICY, 115_000)
    assert mismatch_at_115.finding("PROGRESS_REPORTING_MISMATCH").status is FindingStatus.OPEN


def test_suspended_findings_make_summary_insufficient():
    low = [
        observation
        for observation in low_series("1", until_ms=200_000)
        if not 100_000 <= observation.source_sim_ms <= 125_000
    ]
    result = evaluate(low, POLICY, 150_000)
    assert result.summary.value == "INSUFFICIENT_EVIDENCE"
    assert result.finding("NETWORK_THROUGHPUT_LOW").status is FindingStatus.SUSPENDED
    assert result.finding("NETWORK_THROUGHPUT_LOW").evidence_history


def test_dia_13_retry_window_uses_trailing_600s():
    retry_times = [10_000, 110_000, 210_000, 310_000, 410_000, 620_000]
    history = _retry_history(until_ms=620_000, retry_times=retry_times)
    result = evaluate(history, POLICY, 620_000)
    assert result.finding("EXCESSIVE_RETRIES") is None
    at_410 = evaluate(history, POLICY, 410_000)
    assert at_410.finding("EXCESSIVE_RETRIES") is None


def test_iso03_real_runs_different_faults_outcomes_with_transfer_finding():
    base = core_config("healthy").model_copy(
        update={
            "package_size_bytes": 100_000_000,
            "bandwidth_mbps": Decimal("1"),
            "faults": Faults(telemetry_suppression=TelemetrySuppression(after_download_ms=120_000)),
        }
    )
    hidden_failure = base.model_copy(
        update={
            "seed": 7,
            "faults": Faults(
                telemetry_suppression=TelemetrySuppression(after_download_ms=120_000),
                transfer_freeze=TransferFreeze(at_download_ms=150_000, timeout_ms=300_000),
            ),
        }
    )
    control = HeadlessRunner(base).run()
    failing = HeadlessRunner(hidden_failure).run()
    assert control.final_state.stage is OtaStage.COMPLETED
    assert failing.final_state.stage is OtaStage.FAILED
    assert control.observations == failing.observations
    assert control.observed_outcome == failing.observed_outcome == "UNCONFIRMED"
    assert control.diagnostics.finding("NETWORK_THROUGHPUT_LOW") is not None
    assert failing.diagnostics.finding("NETWORK_THROUGHPUT_LOW") is not None
    control_replay = evaluate(control.observations, POLICY, 1_100_000)
    failing_replay = evaluate(failing.observations, POLICY, 1_100_000)
    assert normalize_result(control_replay) == normalize_result(failing_replay)

    stalled = HeadlessRunner(core_config("actual_stall")).run()
    assert stalled.diagnostics.finding("DOWNLOAD_STALLED") is not None
    assert stalled.diagnostics.finding("DOWNLOAD_STALLED").detected_sim_ms == 560_000


# ------------------------------------------------- Repository wording and checked claims


def test_public_files_have_no_internal_process_vocabulary():
    files = [
        "README.md",
        "docs/test-matrix.md",
        "docs/toolchain.md",
        "backend/ota_sim/composition/headless.py",
        "backend/tests/test_environment.py",
    ]
    # Public documentation and tests describe behavior, not an internal process, a
    # round name, a task note or an evidence directory.  Async task objects in the
    # code are ordinary program vocabulary and are not what this scan is about.
    process_words = re.compile(
        r"\b(Worker|Manager|R1[0-9]|ledger)\b|\.handoff|to_worker|from_worker"
    )
    task_notes = re.compile(r"task's clarification|this task|the assignment|clarification")
    files += [
        str(path.relative_to(ROOT))
        for path in sorted((ROOT / "backend" / "tests").rglob("*.py"))
        if path.name != "test_edge_regressions.py"
    ]
    files += [str(path.relative_to(ROOT)) for path in sorted((ROOT / "docs").glob("*.md"))]
    for relative in files:
        text = (ROOT / relative).read_text(encoding="utf-8")
        for forbidden in (process_words, task_notes):
            match = forbidden.search(text)
            assert match is None, (relative, match.group(0) if match else "")


def test_document_claims_match_what_is_actually_checked():
    architecture = (ROOT / "docs" / "architecture.md").read_text(encoding="utf-8")
    assert "does not\nclaim to enforce import direction for the other packages" in architecture
    assert "enforces the dependency direction with an AST import test" not in architecture

    policy = (ROOT / "docs" / "diagnostic-policy.md").read_text(encoding="utf-8")
    assert "Tests cover the independence" not in policy
    clock = (ROOT / "docs" / "clock-and-tick.md").read_text(encoding="utf-8")
    assert "two fresh processes" not in clock
    toolchain = (ROOT / "docs" / "toolchain.md").read_text(encoding="utf-8")
    assert "/opt/homebrew/bin/python3.12" not in toolchain
    for text in (architecture, policy, clock, toolchain):
        assert ".handoff" not in text


def test_matrix_has_no_status_column_and_lists_requirement_tests():
    matrix = (ROOT / "docs" / "test-matrix.md").read_text(encoding="utf-8")
    assert "Worker status" not in matrix
    assert "| ID | Worker status |" not in matrix
    assert "| Requirement | Tests |" in matrix
    for requirement_id in (
        "ENV-01",
        "ENV-02",
        "ISO-02",
        "ISO-03",
        "ISO-07",
        "ISO-10",
        "SIM-01",
        "SIM-02",
        "SIM-03",
        "SIM-06",
        "SIM-07",
        "SIM-10",
        "SIM-11",
        "SIM-12",
        "SIM-13",
        "SIM-14",
        "DEM-01",
        "DIA-02",
        "DIA-03",
        "DIA-04",
        "DIA-05",
        "DIA-06",
        "DIA-07",
        "DIA-09",
        "DIA-10",
        "DIA-11",
        "DIA-13",
    ):
        assert f"| {requirement_id} |" in matrix
