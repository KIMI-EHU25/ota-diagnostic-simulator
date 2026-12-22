"""Behavioral regressions for missed-heartbeat holds, retries, same-tick evidence and rates."""

from __future__ import annotations

from decimal import Decimal

from ota_sim.composition.headless import HeadlessRunner
from ota_sim.diagnostics.contracts import FindingStatus
from ota_sim.diagnostics.engine import evaluate
from ota_sim.diagnostics.policy import load_policy_v1
from ota_sim.observation.contracts import OtaStage
from ota_sim.simulation.config import (
    CheckpointLoss,
    DisplayFreeze,
    Faults,
    NetworkOutage,
    SimulationConfig,
    TelemetrySuppression,
    TransferFreeze,
)
from ota_sim.simulation.engine import SimulationEngine
from ota_sim.simulation.scenarios import core_config
from tests.helpers import snap
from tests.test_diagnostics_rules import mismatch_series

POLICY = load_policy_v1()


def _retry_transition_history(
    event_times: list[int], dropped_times: set[int], *, end_seconds: int
) -> list:
    """Heartbeats every 5 s plus transition reports that raise the retry counter."""

    times = sorted((set(range(0, end_seconds + 1, 5)) | set(event_times)) - dropped_times)
    observations = []
    for index, seconds in enumerate(times):
        retries = sum(1 for event in event_times if event <= seconds)
        observations.append(
            snap(
                index + 1,
                seconds * 1000,
                retained=500_000_000 + seconds * 100_000,
                package=1_000_000_000,
                displayed=None,
                throughput="10",
                retries=retries,
                heartbeat=seconds % 5 == 0,
            )
        )
    return observations


def _source_ordered(observations: list) -> list:
    """Renumber source sequence to source-time order for hand-built multi-report ticks."""

    ordered = sorted(observations, key=lambda observation: observation.source_sim_ms)
    return [
        observation.model_copy(update={"source_sequence": index + 1})
        for index, observation in enumerate(ordered)
    ]


# ----------------------------------------------------------- heartbeat-silence holds


def test_two_lost_heartbeats_do_not_open_stall():
    observations = []
    for seconds in range(0, 201, 5):
        if seconds in (115, 120):
            continue
        retained = 0 if seconds <= 110 else (seconds - 120) * 100_000
        observations.append(
            snap(
                len(observations) + 1,
                seconds * 1000,
                retained=retained,
                package=1_000_000_000,
                displayed=None,
                throughput=10 if seconds >= 125 else 0,
            )
        )
    for now in (120_000, 130_000, 200_000):
        assert evaluate(observations, POLICY, now).finding("DOWNLOAD_STALLED") is None


def test_one_lost_heartbeat_does_not_open_stall():
    observations = []
    for seconds in range(0, 201, 5):
        if seconds == 120:
            continue
        retained = 0 if seconds <= 115 else (seconds - 120) * 100_000
        observations.append(
            snap(
                len(observations) + 1,
                seconds * 1000,
                retained=retained,
                package=1_000_000_000,
                displayed=None,
                throughput=10 if seconds >= 125 else 0,
            )
        )
    for now in (120_000, 130_000, 200_000):
        assert evaluate(observations, POLICY, now).finding("DOWNLOAD_STALLED") is None


def test_lost_heartbeats_do_not_clear_an_open_mismatch():
    observations = []
    for index, seconds in enumerate(range(0, 101, 5)):
        if seconds in (70, 75):
            continue
        retained = 500_000_000 + index * 1_000_000
        actual = Decimal(retained) * Decimal(100) / Decimal(1_000_000_000)
        displayed = actual if seconds in (0, 60, 65) else actual - 30
        observations.append(
            snap(
                index + 1,
                seconds * 1000,
                retained=retained,
                package=1_000_000_000,
                displayed=displayed,
                throughput=10,
            )
        )
    for now in (75_000, 85_000, 100_000):
        result = evaluate(observations, POLICY, now)
        finding = result.finding("PROGRESS_REPORTING_MISMATCH")
        assert finding.status is FindingStatus.OPEN
        assert finding.resolved_sim_ms is None
        assert result.summary.value == "ABNORMAL_OBSERVATION"


def test_lost_heartbeats_do_not_open_low_throughput():
    observations = []
    retained = 0
    for seconds in range(0, 151, 5):
        if seconds in (85, 90):
            continue
        if seconds:
            retained += 800_000 if seconds <= 80 else 4_800_000
        observations.append(
            snap(
                len(observations) + 1,
                seconds * 1000,
                retained=retained,
                package=10_000_000_000,
                displayed=None,
                throughput="1.6" if seconds <= 80 else "9.6",
            )
        )
    for now in (90_000, 100_000, 150_000):
        assert evaluate(observations, POLICY, now).finding("NETWORK_THROUGHPUT_LOW") is None


def test_display_freeze_and_suppression_do_not_open_mismatch():
    config = core_config("healthy").model_copy(
        update={
            "faults": Faults(
                display_freeze=DisplayFreeze(
                    at_download_ms=400_000, until_download_ms=510_000, frozen_pct=50
                ),
                telemetry_suppression=TelemetrySuppression(
                    after_download_ms=505_000, resume_at_download_ms=520_000
                ),
            )
        }
    )
    result = HeadlessRunner(config).run()
    for now in (555_000, 580_000, 700_000):
        assert (
            evaluate(result.observations, POLICY, now).finding("PROGRESS_REPORTING_MISMATCH")
            is None
        )
    assert result.diagnostics.finding("PROGRESS_REPORTING_MISMATCH") is None


# ------------------------------------------------------ retries after non-stale gaps


def test_retry_increment_after_short_gap_counts_at_arrival():
    observations = _retry_transition_history([11, 21, 31, 41, 51, 61], {60, 61}, end_seconds=100)
    assert evaluate(observations, POLICY, 65_000).finding("EXCESSIVE_RETRIES") is not None
    finding = evaluate(observations, POLICY, 70_000).finding("EXCESSIVE_RETRIES")
    assert finding is not None
    assert finding.status is FindingStatus.OPEN
    assert finding.detected_sim_ms == 65_000


def test_retry_clear_after_short_gap_uses_fresh_quiet_progress():
    observations = _retry_transition_history(
        [11, 21, 31, 41, 51, 61, 641], {640, 641}, end_seconds=1300
    )
    assert (
        evaluate(observations, POLICY, 661_000).finding("EXCESSIVE_RETRIES").status
        is FindingStatus.OPEN
    )
    result = evaluate(observations, POLICY, 1_245_000)
    finding = result.finding("EXCESSIVE_RETRIES")
    assert finding.status is FindingStatus.RESOLVED
    assert finding.resolved_sim_ms == 1_245_000


def test_excess_retries_simulator_gap_resolves_at_1255():
    losses = [
        CheckpointLoss(
            at_retained_bytes=10_000_000 * (index + 1),
            rollback_bytes=0,
            wait_ms=1000,
        )
        for index in range(6)
    ]
    losses.append(CheckpointLoss(at_retained_bytes=750_000_000, rollback_bytes=0, wait_ms=1000))
    config = SimulationConfig(
        package_size_bytes=2_000_000_000,
        bandwidth_mbps=Decimal("10"),
        faults=Faults(
            checkpoint_losses=losses,
            telemetry_suppression=TelemetrySuppression(
                after_download_ms=609_000, resume_at_download_ms=615_000
            ),
        ),
    )
    result = HeadlessRunner(config).run()
    finding = result.diagnostics.finding("EXCESSIVE_RETRIES")
    assert finding is not None
    assert finding.status is FindingStatus.RESOLVED
    assert finding.resolved_sim_ms == 1_255_000


def test_retry_clear_requires_bytes_rising_within_fresh_epoch():
    losses = tuple(
        CheckpointLoss(
            at_retained_bytes=10_000_000 * (index + 1),
            rollback_bytes=0,
            wait_ms=1000,
        )
        for index in range(6)
    )
    config = SimulationConfig(
        package_size_bytes=2_000_000_000,
        bandwidth_mbps=Decimal("10"),
        faults=Faults(
            checkpoint_losses=losses,
            transfer_freeze=TransferFreeze(at_download_ms=110_000, timeout_ms=1_200_000),
            telemetry_suppression=TelemetrySuppression(
                after_download_ms=100_000, resume_at_download_ms=130_000
            ),
        ),
    )
    result = HeadlessRunner(config).run()
    assert result.final_state.sim_ms == 1_350_000
    finding = result.diagnostics.finding("EXCESSIVE_RETRIES")
    assert finding is not None
    assert finding.status is FindingStatus.ENDED_UNRESOLVED
    assert finding.resolved_sim_ms == 1_350_000


def test_suspended_retry_resolves_after_fresh_progress_at_800():
    observations = []
    for seconds in range(0, 801, 5):
        if 65 <= seconds <= 195:
            continue
        retained = (
            seconds * 15_000_000 if seconds <= 60 else 100_000_000 + (seconds - 200) * 500_000
        )
        observations.append(
            snap(
                len(observations) + 1,
                seconds * 1000,
                retained=retained,
                package=1_000_000_000,
                displayed=None,
                throughput="10",
                retries=min(seconds // 10, 6),
            )
        )
    assert (
        evaluate(observations, POLICY, 799_000).finding("EXCESSIVE_RETRIES").status
        is FindingStatus.SUSPENDED
    )
    result = evaluate(observations, POLICY, 800_000)
    finding = result.finding("EXCESSIVE_RETRIES")
    assert finding.status is FindingStatus.RESOLVED
    assert finding.resolved_sim_ms == 800_000


# ----------------------------------------------------------- several reports per tick


def test_same_tick_disqualifying_report_resets_mismatch_clear_to_85():
    observations = []
    for index, seconds in enumerate(range(0, 111, 5)):
        retained = 500_000_000 + index * 1_000_000
        actual = Decimal(retained) * Decimal(100) / Decimal(1_000_000_000)
        gap = Decimal(0) if seconds in (0, 60) or seconds >= 70 else Decimal(30)
        delivered = 70_000 if seconds == 65 else seconds * 1000
        observations.append(
            snap(
                index + 1,
                seconds * 1000,
                retained=retained,
                package=1_000_000_000,
                displayed=actual - gap,
                throughput=10,
                delivered_sim_ms=delivered,
            )
        )
    at_80 = evaluate(observations, POLICY, 80_000).finding("PROGRESS_REPORTING_MISMATCH")
    assert at_80.status is FindingStatus.OPEN
    result = evaluate(observations, POLICY, 85_000)
    finding = result.finding("PROGRESS_REPORTING_MISMATCH")
    assert finding.status is FindingStatus.RESOLVED
    assert finding.resolved_sim_ms == 85_000


def _large_gap_history(*, synced_twenty: bool, paused_after_twenty: bool) -> list:
    observations = []
    for index, seconds in enumerate(range(0, 91, 5)):
        retained = 500_000_000 + index * 1_000_000
        actual = Decimal(retained) * Decimal(100) / Decimal(1_000_000_000)
        gap = Decimal(0) if seconds == 0 else Decimal(18)
        if seconds == 20 and synced_twenty:
            gap = Decimal(0)
        delivered = 25_000 if seconds == 20 and synced_twenty else seconds * 1000
        observations.append(
            snap(
                index + 1,
                seconds * 1000,
                retained=retained,
                package=1_000_000_000,
                displayed=actual - gap,
                throughput=10,
                delivered_sim_ms=delivered,
            )
        )
    if paused_after_twenty:
        for seconds, stage, connected in (
            (21, OtaStage.TRANSFER_PAUSED, False),
            (22, OtaStage.CONNECTING, False),
            (23, OtaStage.DOWNLOADING, True),
        ):
            observations.append(
                snap(
                    len(observations) + 1,
                    seconds * 1000,
                    stage=stage,
                    retained=504_000_000,
                    package=1_000_000_000,
                    displayed=Decimal("32.4"),
                    throughput=0,
                    connected=connected,
                    heartbeat=False,
                    delivered_sim_ms=25_000,
                )
            )
    return _source_ordered(observations)


def test_same_tick_synced_report_clears_gap_sustain_until_55():
    observations = _large_gap_history(synced_twenty=True, paused_after_twenty=False)
    assert evaluate(observations, POLICY, 54_000).finding("PROGRESS_REPORTING_MISMATCH") is None
    result = evaluate(observations, POLICY, 55_000)
    finding = result.finding("PROGRESS_REPORTING_MISMATCH")
    assert finding.status is FindingStatus.OPEN
    assert finding.detected_sim_ms == 55_000


def test_same_tick_transition_reports_do_not_open_until_55():
    observations = _large_gap_history(synced_twenty=False, paused_after_twenty=True)
    assert evaluate(observations, POLICY, 54_000).finding("PROGRESS_REPORTING_MISMATCH") is None
    result = evaluate(observations, POLICY, 55_000)
    finding = result.finding("PROGRESS_REPORTING_MISMATCH")
    assert finding.status is FindingStatus.OPEN
    assert finding.detected_sim_ms == 55_000


def test_same_tick_rising_reports_clear_stall_at_160():
    observations = []
    for seconds in range(0, 201, 5):
        if seconds < 150:
            retained = 0
        elif seconds == 150:
            retained = 100_000_000
        else:
            retained = 200_000_000
        delivered = 160_000 if seconds in (150, 155, 160) else seconds * 1000
        observations.append(
            snap(
                len(observations) + 1,
                seconds * 1000,
                retained=retained,
                package=1_000_000_000,
                displayed=None,
                throughput="0" if seconds < 150 else "10",
                delivered_sim_ms=delivered,
            )
        )
    before = evaluate(observations, POLICY, 159_000)
    assert before.finding("DOWNLOAD_STALLED").status is FindingStatus.OPEN
    result = evaluate(observations, POLICY, 160_000)
    finding = result.finding("DOWNLOAD_STALLED")
    assert finding.status is FindingStatus.RESOLVED
    assert finding.resolved_sim_ms == 160_000


# --------------------------------------------------------------- source-timed rates


def _steady_rate(rate: str, until_seconds: int, delivered_for: callable) -> list:
    observations = []
    total = Decimal(0)
    for index, seconds in enumerate(range(0, until_seconds + 1, 5)):
        if index:
            total += Decimal(rate) * Decimal(125_000) * Decimal(5)
        observations.append(
            snap(
                index + 1,
                seconds * 1000,
                retained=int(total),
                package=10_000_000_000,
                displayed="0",
                throughput=rate,
                delivered_sim_ms=delivered_for(index, seconds),
            )
        )
    return observations


def test_source_timed_low_window_with_jitter_opens_at_91():
    observations = _steady_rate(
        "1.9", 150, lambda index, seconds: seconds * 1000 + [0, 3000, 1000, 2000][index % 4]
    )
    assert evaluate(observations, POLICY, 90_000).finding("NETWORK_THROUGHPUT_LOW") is None
    result = evaluate(observations, POLICY, 91_000)
    finding = result.finding("NETWORK_THROUGHPUT_LOW")
    assert finding is not None
    assert finding.status is FindingStatus.OPEN
    assert finding.detected_sim_ms == 91_000


def test_source_timed_low_window_avoids_false_low_at_2_1_mbps():
    observations = _steady_rate(
        "2.1", 200, lambda index, seconds: seconds * 1000 + min(index // 3, 14) * 1000
    )
    for now in (92_000, 100_000, 150_000, 200_000):
        assert evaluate(observations, POLICY, now).finding("NETWORK_THROUGHPUT_LOW") is None


# ------------------------------------------------------------- stale text and format


def test_stale_finding_names_last_accepted_report_and_no_heartbeat():
    config = SimulationConfig(
        package_size_bytes=503_750_000,
        faults=Faults(telemetry_suppression=TelemetrySuppression(after_download_ms=403_000)),
    )
    result = HeadlessRunner(config).run()
    last_report = result.observations[-1]
    assert last_report.reported_stage is OtaStage.VERIFYING
    assert last_report.source_sim_ms == 443_000
    stale_result = evaluate(result.observations, POLICY, 455_000)
    stale = stale_result.finding("TELEMETRY_STALE")
    assert stale is not None
    assert stale.detected_sim_ms == 455_000
    assert stale.first_seen_sim_ms == 455_000
    assert stale.compared_values["age_ms"] == 15_000
    assert stale.compared_values["last_reported_stage"] == "VERIFYING"
    assert stale.compared_values["last_report_sim_ms"] == 443_000
    assert stale.sample_refs == (last_report.source_sequence,)
    assert stale.threshold is not None
    assert "no heartbeat" in stale.threshold
    assert "no accepted report" not in stale.threshold


def test_terminal_displayed_percentage_format_is_stable():
    base = mismatch_series(until_ms=35_000)
    findings = []
    for displayed in (Decimal("100"), Decimal("100.000")):
        terminal = snap(
            20,
            40_000,
            stage=OtaStage.COMPLETED,
            retained=1_000_000_000,
            package=1_000_000_000,
            displayed=displayed,
            throughput=0,
            reported_version="SYN-1.5.0",
            terminal=True,
        )
        result = evaluate([*base, terminal], POLICY, 40_000)
        finding = result.finding("PROGRESS_REPORTING_MISMATCH")
        assert finding.status is FindingStatus.RESOLVED
        findings.append(finding)
    assert findings[0].compared_values == findings[1].compared_values
    assert findings[0].compared_values["displayed_progress_pct"] == "100.000"


# --------------------------------------------------------------- boundary guards


def test_lost_heartbeat_before_transition_reports_does_not_open_stall_at_120():
    times = sorted((set(range(0, 181_000, 5000)) | {48_000, 52_000}) - {50_000})
    observations = [
        snap(
            index + 1,
            source_ms,
            retained=0,
            displayed=0,
            throughput=0,
            heartbeat=source_ms % 5000 == 0,
        )
        for index, source_ms in enumerate(times)
    ]
    assert evaluate(observations, POLICY, 120_000).finding("DOWNLOAD_STALLED") is None


def test_outage_expiring_exactly_on_reentry_is_not_started():
    config = SimulationConfig(
        faults=Faults(
            checkpoint_losses=(
                CheckpointLoss(at_retained_bytes=125_000_000, rollback_bytes=0, wait_ms=20_000),
            ),
            network_outages=(NetworkOutage(at_download_ms=111_000, duration_ms=10_000),),
        )
    )
    result = HeadlessRunner(config).run()
    assert result.final_state.stage is OtaStage.COMPLETED
    assert all(
        transition.to_stage is not OtaStage.TRANSFER_PAUSED for transition in result.transitions
    )


def test_expired_outage_skip_preserves_retained_and_transferred_bytes():
    config = SimulationConfig(
        faults=Faults(
            checkpoint_losses=(
                CheckpointLoss(at_retained_bytes=125_000_000, rollback_bytes=0, wait_ms=20_000),
            ),
            network_outages=(NetworkOutage(at_download_ms=102_000, duration_ms=10_000),),
        )
    )
    engine = SimulationEngine(config)
    engine.initial_candidate()
    for _ in range(200):
        engine.step()
        if engine.state.sim_ms == 161_000:
            break
    assert engine.state.sim_ms == 161_000
    assert engine.state.stage is OtaStage.DOWNLOADING
    assert engine.state.downloaded_bytes == 125_000_000
    assert engine.state.transferred_bytes == 125_000_000
    assert engine.state.redundant_bytes == 0


def test_mismatch_uses_transition_report_sync_at_203_and_clears_218():
    times = sorted(set(range(0, 261_000, 5000)) | {203_000})
    observations = []
    for index, source_ms in enumerate(times):
        retained = source_ms * 1000
        actual = Decimal(retained) * Decimal(100) / Decimal(1_000_000_000)
        displayed = actual if source_ms == 0 or source_ms >= 203_000 else Decimal(0)
        observations.append(
            snap(
                index + 1,
                source_ms,
                retained=retained,
                package=1_000_000_000,
                displayed=displayed,
                throughput=10,
                heartbeat=source_ms % 5000 == 0,
            )
        )
    at_217 = evaluate(observations, POLICY, 217_000).finding("PROGRESS_REPORTING_MISMATCH")
    assert at_217.status is FindingStatus.OPEN
    result = evaluate(observations, POLICY, 218_000)
    finding = result.finding("PROGRESS_REPORTING_MISMATCH")
    assert finding.status is FindingStatus.RESOLVED
    assert finding.resolved_sim_ms == 218_000
