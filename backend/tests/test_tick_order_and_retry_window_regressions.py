"""Regressions for tick ordering, retry evidence after stale, and duration boundaries."""

from __future__ import annotations

from decimal import Decimal

from ota_sim.composition.headless import HeadlessRunner
from ota_sim.diagnostics.contracts import DiagnosticEventType, FindingStatus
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
)
from tests.helpers import snap

POLICY = load_policy_v1()
PACKAGE = 1_000_000_000


def _pct(retained: int, package: int = PACKAGE) -> Decimal:
    return Decimal(retained) * Decimal(100) / Decimal(package)


def _source_ordered(observations: list) -> list:
    ordered = sorted(observations, key=lambda observation: observation.source_sim_ms)
    return [
        observation.model_copy(update={"source_sequence": index + 1})
        for index, observation in enumerate(ordered)
    ]


def _standard_history(
    *,
    end: int = 120,
    times: list[int] | None = None,
    synced: set[int] | None = None,
    gap: int = 30,
    retained_fn=None,
    delivered: dict[int, int] | None = None,
    retries_fn=None,
    package: int = PACKAGE,
    throughput: str = "1.6",
) -> list:
    source_times = list(range(0, end + 1, 5)) if times is None else times
    synced_times = set() if synced is None else synced
    delivered_map = {} if delivered is None else delivered
    if retained_fn is None:

        def retained_fn(seconds: int) -> int:
            return 500_000_000 + seconds * 200_000

    observations = []
    for seconds in source_times:
        retained = retained_fn(seconds)
        actual = _pct(retained, package)
        displayed = actual if seconds in synced_times else actual - Decimal(gap)
        observations.append(
            snap(
                seconds // 5 + 1,
                seconds * 1000,
                retained=retained,
                package=package,
                displayed=displayed,
                throughput=throughput,
                delivered_sim_ms=delivered_map.get(seconds, seconds * 1000),
                retries=0 if retries_fn is None else retries_fn(seconds),
            )
        )
    return _source_ordered(observations)


# ------------------------------------------- retry evidence before and after stale


def test_post_recovery_retry_increment_opens_excessive_retries_at_202():
    losses = tuple(
        CheckpointLoss(
            at_retained_bytes=1_250_000 * index,
            rollback_bytes=0,
            wait_ms=1000,
        )
        for index in (101, 110, 120, 130, 140, 150)
    )
    config = SimulationConfig(
        faults=Faults(
            checkpoint_losses=losses,
            telemetry_suppression=TelemetrySuppression(
                after_download_ms=50_000, resume_at_download_ms=100_000
            ),
        )
    )
    result = HeadlessRunner(config).run()
    finding = result.diagnostics.finding("EXCESSIVE_RETRIES")
    assert finding is not None
    assert finding.detected_sim_ms == 202_000
    assert finding.first_seen_sim_ms == 202_000
    assert evaluate(result.observations, POLICY, 201_000).finding("EXCESSIVE_RETRIES") is None
    assert finding.status is FindingStatus.RESOLVED


def test_retry_after_silence_resolves_at_805_with_intermediate_increment():
    retry_times = [11, 21, 31, 41, 51, 56, 203]
    observations = _standard_history(
        end=900,
        times=[seconds for seconds in range(0, 901, 5) if not 65 <= seconds <= 195],
        synced=set(range(0, 901, 5)) - set(range(5, 196, 5)),
        gap=30,
        retries_fn=lambda seconds: sum(1 for retry in retry_times if retry <= seconds),
    )
    at_804 = evaluate(observations, POLICY, 804_000).finding("EXCESSIVE_RETRIES")
    assert at_804.status is FindingStatus.SUSPENDED
    result = evaluate(observations, POLICY, 805_000)
    finding = result.finding("EXCESSIVE_RETRIES")
    assert finding.status is FindingStatus.RESOLVED
    assert finding.resolved_sim_ms == 805_000


def test_only_five_timed_retries_after_silence_do_not_open():
    retry_times = [150, 203, 211, 221, 231, 241]
    observations = _standard_history(
        end=900,
        times=[seconds for seconds in range(0, 901, 5) if not 65 <= seconds <= 195],
        synced=set(range(0, 901, 5)) - set(range(5, 196, 5)),
        gap=30,
        retries_fn=lambda seconds: sum(1 for retry in retry_times if retry <= seconds),
    )
    for now in (300_000, 500_000, 900_000):
        assert evaluate(observations, POLICY, now).finding("EXCESSIVE_RETRIES") is None


# ------------------------------------------- same-tick duration completion order


def test_same_tick_synced_65_and_70_do_not_clear_mismatch_at_75():
    observations = _standard_history(
        end=120,
        synced={0, 60, 65},
        delivered={65: 75_000, 70: 75_000},
    )
    assert evaluate(observations, POLICY, 34_999).finding("PROGRESS_REPORTING_MISMATCH") is None
    at_35 = evaluate(observations, POLICY, 35_000).finding("PROGRESS_REPORTING_MISMATCH")
    assert at_35.status is FindingStatus.OPEN
    assert at_35.detected_sim_ms == 35_000
    at_75 = evaluate(observations, POLICY, 75_000).finding("PROGRESS_REPORTING_MISMATCH")
    assert at_75.status is FindingStatus.OPEN
    assert at_75.resolved_sim_ms is None
    assert (
        evaluate(observations, POLICY, 120_000).finding("PROGRESS_REPORTING_MISMATCH").status
        is FindingStatus.OPEN
    )


def test_same_tick_synced_70_delayed_to_75_does_not_clear_mismatch():
    observations = _standard_history(
        end=120,
        synced={0, 60, 65, 70},
        delivered={70: 75_000},
    )
    assert (
        evaluate(observations, POLICY, 35_000)
        .finding("PROGRESS_REPORTING_MISMATCH")
        .detected_sim_ms
        == 35_000
    )
    at_75 = evaluate(observations, POLICY, 75_000).finding("PROGRESS_REPORTING_MISMATCH")
    assert at_75.status is FindingStatus.OPEN
    assert at_75.resolved_sim_ms is None
    assert (
        evaluate(observations, POLICY, 120_000).finding("PROGRESS_REPORTING_MISMATCH").status
        is FindingStatus.OPEN
    )


def test_same_tick_synced_30_resets_mismatch_pending_at_35():
    observations = _standard_history(
        end=120,
        synced=set(range(0, 121, 5)) - set(range(5, 26, 5)),
        gap=18,
        delivered={25: 35_000, 30: 35_000},
    )
    for now in (30_000, 34_000, 35_000, 40_000, 60_000):
        assert evaluate(observations, POLICY, now).finding("PROGRESS_REPORTING_MISMATCH") is None


def test_same_tick_rising_120_does_not_complete_stall_at_120():
    observations = _standard_history(
        end=150,
        synced=set(range(0, 151, 5)),
        gap=0,
        retained_fn=lambda seconds: 1000 if seconds <= 115 else 1000 + (seconds - 115) * 1_000_000,
        delivered={115: 120_000},
    )
    for now in (119_000, 120_000, 121_000, 130_000, 150_000):
        assert evaluate(observations, POLICY, now).finding("DOWNLOAD_STALLED") is None


def test_same_tick_high_90_does_not_complete_low_at_90():
    def retained(seconds: int) -> int:
        if seconds == 0:
            return 0
        total = 0
        for step in range(5, seconds + 1, 5):
            total += 1_000_000 if step <= 80 else 6_000_000
        return total

    observations = _standard_history(
        end=150,
        synced=set(range(0, 151, 5)),
        gap=0,
        retained_fn=retained,
        delivered={80: 90_000, 85: 90_000},
        package=10_000_000_000,
    )
    for now in (80_000, 89_000, 90_000, 95_000, 120_000):
        assert evaluate(observations, POLICY, now).finding("NETWORK_THROUGHPUT_LOW") is None


def test_same_tick_retry_660_restarts_quiet_window_and_resolves_1260():
    observations = _standard_history(
        end=1300,
        synced=set(range(0, 1301, 5)),
        gap=0,
        delivered={655: 660_000},
        retries_fn=lambda seconds: sum(
            1 for retry in (10, 20, 30, 40, 50, 60, 660) if retry <= seconds
        ),
    )
    assert (
        evaluate(observations, POLICY, 660_000).finding("EXCESSIVE_RETRIES").status
        is FindingStatus.OPEN
    )
    assert (
        evaluate(observations, POLICY, 1_259_000).finding("EXCESSIVE_RETRIES").status
        is FindingStatus.OPEN
    )
    result = evaluate(observations, POLICY, 1_260_000)
    finding = result.finding("EXCESSIVE_RETRIES")
    assert finding.status is FindingStatus.RESOLVED
    assert finding.resolved_sim_ms == 1_260_000


def test_retry_quiet_progress_must_start_at_source_order_retry_carrier():
    observations = _standard_history(
        end=1300,
        synced=set(range(0, 1301, 5)),
        gap=0,
        retained_fn=lambda seconds: seconds * 1_000_000 if seconds <= 60 else 60_000_000,
        delivered={55: 60_000},
        retries_fn=lambda seconds: sum(1 for retry in (10, 20, 30, 40, 50, 60) if retry <= seconds),
    )
    for now in (660_000, 800_000, 1_300_000):
        finding = evaluate(observations, POLICY, now).finding("EXCESSIVE_RETRIES")
        assert finding.status is FindingStatus.OPEN
        assert finding.resolved_sim_ms is None


def test_retry_quiet_window_restarts_after_a_missing_heartbeat():
    observations = []
    for seconds in range(0, 911, 5):
        if seconds == 300:
            continue
        retained = 500_000_000 + seconds * 500_000
        observations.append(
            snap(
                len(observations) + 1,
                seconds * 1000,
                retained=retained,
                displayed=_pct(retained),
                throughput="10",
                retries=sum(1 for retry in (10, 20, 30, 40, 50, 60) if retry <= seconds),
            )
        )
    at_660 = evaluate(observations, POLICY, 660_000).finding("EXCESSIVE_RETRIES")
    assert at_660.status is FindingStatus.OPEN
    at_904 = evaluate(observations, POLICY, 904_000).finding("EXCESSIVE_RETRIES")
    assert at_904.status is FindingStatus.OPEN
    result = evaluate(observations, POLICY, 905_000)
    finding = result.finding("EXCESSIVE_RETRIES")
    assert finding.status is FindingStatus.RESOLVED
    assert finding.resolved_sim_ms == 905_000


# ----------------------------------------- suspended mismatch resume timers


def test_suspended_mismatch_clearable_report_resets_resume_timer_to_165():
    synced = {0, 120, 125, 130}
    observations = _standard_history(
        end=200,
        times=[seconds for seconds in range(0, 201, 5) if not 65 <= seconds <= 95],
        synced=synced,
    )
    at_164 = evaluate(observations, POLICY, 164_000)
    before = at_164.finding("PROGRESS_REPORTING_MISMATCH")
    assert before.status is FindingStatus.SUSPENDED
    result = evaluate(observations, POLICY, 165_000)
    finding = result.finding("PROGRESS_REPORTING_MISMATCH")
    assert finding.status is FindingStatus.OPEN
    assert finding.last_seen_sim_ms == 165_000
    assert any(
        event.code == "PROGRESS_REPORTING_MISMATCH"
        and event.event_type is DiagnosticEventType.FINDING_RESUMED
        and event.sim_ms == 165_000
        for event in result.events
    )


def test_simulator_suspended_mismatch_resumes_at_155_after_freeze_recovery():
    config = SimulationConfig(
        package_size_bytes=1_000_000_000,
        bandwidth_mbps=Decimal("200"),
        faults=Faults(
            display_freeze=DisplayFreeze(
                at_download_ms=0,
                until_download_ms=400_000,
                frozen_pct=0,
            ),
            checkpoint_losses=(
                CheckpointLoss(
                    at_retained_bytes=900_000_000,
                    rollback_bytes=700_000_000,
                    wait_ms=1000,
                ),
                CheckpointLoss(
                    at_retained_bytes=920_000_000,
                    rollback_bytes=920_000_000,
                    wait_ms=1000,
                ),
            ),
            network_outages=(NetworkOutage(at_download_ms=40_000, duration_ms=10_000),),
            telemetry_suppression=TelemetrySuppression(
                after_download_ms=36_000, resume_at_download_ms=55_000
            ),
        ),
    )
    result = HeadlessRunner(config).run()
    resumes = [
        event.sim_ms
        for event in result.diagnostics.events
        if event.code == "PROGRESS_REPORTING_MISMATCH"
        and event.event_type is DiagnosticEventType.FINDING_RESUMED
    ]
    assert resumes == [155_000]


def test_transition_report_source_gap_resets_mismatch_clear_timer():
    observations = _standard_history(
        end=120,
        times=[seconds for seconds in range(0, 121, 5) if seconds not in (70, 75)],
        synced={0, 60, 65, 78},
    )
    observations.append(
        snap(
            999,
            78_000,
            retained=500_000_000 + 78 * 200_000,
            displayed=_pct(500_000_000 + 78 * 200_000),
            throughput="1.6",
            heartbeat=False,
        )
    )
    observations = _source_ordered(observations)
    assert (
        evaluate(observations, POLICY, 35_000).finding("PROGRESS_REPORTING_MISMATCH").status
        is FindingStatus.OPEN
    )
    assert (
        evaluate(observations, POLICY, 78_000).finding("PROGRESS_REPORTING_MISMATCH").status
        is FindingStatus.OPEN
    )
    assert (
        evaluate(observations, POLICY, 120_000).finding("PROGRESS_REPORTING_MISMATCH").status
        is FindingStatus.OPEN
    )


# ----------------------------------------- earlier reports with a terminal report


def test_terminal_tick_earlier_rising_reports_recover_stall_at_160():
    observations = _standard_history(
        end=145,
        synced=set(range(0, 146, 5)),
        gap=0,
        retained_fn=lambda seconds: 0,
        throughput="10",
    )
    for seconds, retained in ((150, 100_000_000), (155, 200_000_000)):
        observations.append(
            snap(
                999,
                seconds * 1000,
                retained=retained,
                displayed=_pct(retained),
                throughput="10",
                delivered_sim_ms=160_000,
            )
        )
    observations.append(
        snap(
            999,
            158_000,
            stage=OtaStage.FAILED,
            retained=200_000_000,
            displayed=_pct(200_000_000),
            throughput="10",
            delivered_sim_ms=160_000,
            heartbeat=False,
            failure_code="RETRY_EXHAUSTED",
        )
    )
    observations = _source_ordered(observations)
    assert (
        evaluate(observations, POLICY, 120_000).finding("DOWNLOAD_STALLED").detected_sim_ms
        == 120_000
    )
    result = evaluate(observations, POLICY, 160_000)
    finding = result.finding("DOWNLOAD_STALLED")
    assert finding.status is FindingStatus.RESOLVED
    assert finding.resolved_sim_ms == 160_000
    assert result.summary.value == "CONFIRMED_FAILURE"


def test_terminal_tick_earlier_retry_report_opens_and_ends_at_62():
    observations = []
    for seconds in range(0, 61, 5):
        retained = 500_000_000 + seconds * 200_000
        observations.append(
            snap(
                len(observations) + 1,
                seconds * 1000,
                retained=retained,
                displayed=_pct(retained),
                throughput="1.6",
                retries=sum(1 for retry in (10, 20, 30, 40, 50, 60) if retry <= seconds),
                delivered_sim_ms=62_000 if seconds == 60 else seconds * 1000,
            )
        )
    observations.append(
        snap(
            len(observations) + 1,
            62_000,
            stage=OtaStage.FAILED,
            retained=512_000_000,
            displayed=_pct(512_000_000),
            throughput="1.6",
            retries=6,
            delivered_sim_ms=62_000,
            heartbeat=False,
            failure_code="RETRY_EXHAUSTED",
        )
    )
    result = evaluate(observations, POLICY, 62_000)
    finding = result.finding("EXCESSIVE_RETRIES")
    assert finding.status is FindingStatus.ENDED_UNRESOLVED
    assert finding.first_seen_sim_ms == 62_000
    assert finding.detected_sim_ms == 62_000
    assert finding.resolved_sim_ms == 62_000
    assert any(
        event.code == "EXCESSIVE_RETRIES"
        and event.event_type is DiagnosticEventType.FINDING_OPENED
        and event.sim_ms == 62_000
        for event in result.events
    )
    assert any(
        event.code == "EXCESSIVE_RETRIES"
        and event.event_type is DiagnosticEventType.FINDING_ENDED_UNRESOLVED
        and event.sim_ms == 62_000
        for event in result.events
    )


# ------------------------------------------- overdue-hold boundary guards


def test_overdue_heartbeat_does_not_block_transition_suspend_at_152():
    observations = []
    for seconds in range(0, 146, 5):
        observations.append(
            snap(
                len(observations) + 1,
                seconds * 1000,
                retained=0,
                displayed=0,
                throughput=0,
            )
        )
    observations.append(
        snap(
            999,
            152_000,
            stage=OtaStage.TRANSFER_PAUSED,
            retained=0,
            displayed=0,
            throughput=0,
            connected=False,
            heartbeat=False,
        )
    )
    observations = _source_ordered(observations)
    assert (
        evaluate(observations, POLICY, 120_000).finding("DOWNLOAD_STALLED").status
        is FindingStatus.OPEN
    )
    result = evaluate(observations, POLICY, 152_000)
    finding = result.finding("DOWNLOAD_STALLED")
    assert finding.status is FindingStatus.SUSPENDED
    assert finding.detected_sim_ms == 120_000


def test_overdue_hold_is_measured_from_last_heartbeat_at_79():
    observations = _standard_history(
        end=65,
        synced={0, 60, 65},
        delivered={},
    )
    observations.append(
        snap(
            999,
            57_000,
            retained=500_000_000 + 57 * 200_000,
            displayed=_pct(500_000_000 + 57 * 200_000),
            throughput="1.6",
            heartbeat=False,
        )
    )
    observations.append(
        snap(
            999,
            69_000,
            retained=500_000_000 + 69 * 200_000,
            displayed=_pct(500_000_000 + 69 * 200_000),
            throughput="1.6",
            heartbeat=False,
        )
    )
    observations = _source_ordered(observations)
    result = evaluate(observations, POLICY, 79_000)
    finding = result.finding("PROGRESS_REPORTING_MISMATCH")
    assert finding.status is FindingStatus.OPEN
    assert finding.resolved_sim_ms is None
