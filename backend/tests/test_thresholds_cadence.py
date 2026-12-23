"""DIA-02 and DIA-13 boundary, replay and gap-reset checks."""

from __future__ import annotations

from decimal import Decimal

from ota_sim.diagnostics.contracts import FindingStatus
from ota_sim.diagnostics.engine import DiagnosticEngine, evaluate
from ota_sim.diagnostics.policy import load_policy_v1
from ota_sim.observation.contracts import OtaStage
from tests.helpers import snap
from tests.test_diagnostics_rules import (
    mismatch_series,
    mixed_low_recovery_series,
)

POLICY = load_policy_v1()


def test_dia_02_stall_gap_resets_pending_window():
    times = [*range(0, 55_000, 5000), *range(60_000, 185_000, 5000)]
    observations = [
        snap(index + 1, t, retained=0, displayed=0, throughput=0) for index, t in enumerate(times)
    ]
    # Without a gap the unchanged window would reach 120 s at 120000. A missing
    # heartbeat between 50 s and 60 s must reset it: new evidence starts at 60 s.
    at_120 = evaluate(observations, POLICY, 120_000)
    assert not any(f.code == "DOWNLOAD_STALLED" for f in at_120.findings)
    at_180 = evaluate(observations, POLICY, 180_000)
    found = at_180.finding("DOWNLOAD_STALLED")
    assert found is not None
    assert found.first_seen_sim_ms == 60_000
    assert found.detected_sim_ms == 180_000


def test_dia_02_gap_under_stale_threshold_clears_pending_but_stale_starts_at_15s():
    observations = [snap(1, 0, retained=0, displayed=0)]
    at_5000 = evaluate(observations, POLICY, 5_000)
    assert not at_5000.findings
    at_15000 = evaluate(observations, POLICY, 15_000)
    assert at_15000.finding("TELEMETRY_STALE").detected_sim_ms == 15_000
    # No claim of a stalled transfer may be derived while counts are frozen.
    assert not any(f.code == "DOWNLOAD_STALLED" for f in at_15000.findings)


def test_dia_02_duplicate_and_reordered_inputs_do_not_change_results():
    history = mixed_low_recovery_series()
    baseline = evaluate(history, POLICY, 155_000)
    duplicated = history + history[:5] + [history[-1]]
    duplicate_result = evaluate(duplicated, POLICY, 155_000)
    assert duplicate_result.model_dump_json() == baseline.model_dump_json()
    shuffled = list(reversed(history))
    shuffled_result = evaluate(shuffled, POLICY, 155_000)
    assert shuffled_result.model_dump_json() == baseline.model_dump_json()
    assert len(duplicate_result.events) == len(baseline.events)
    assert [event.event_index for event in duplicate_result.events] == list(
        range(len(duplicate_result.events))
    )


def test_dia_02_late_report_with_older_source_timestamp_cannot_reset_freshness():
    history = [
        snap(1, 0, retained=0, displayed=0, throughput=0),
        snap(2, 10_000, retained=100, displayed="0.00001", throughput=10),
        # Delivered at 20 s with a higher sequence but an older source time.
        snap(3, 5_000, delivered_sim_ms=20_000, retained=50, displayed=0, throughput=0),
    ]
    before = evaluate(history, POLICY, 24_999)
    assert not before.findings
    opened = evaluate(history, POLICY, 25_000)
    stale = opened.finding("TELEMETRY_STALE")
    assert stale is not None
    assert stale.detected_sim_ms == 25_000
    assert stale.compared_values["last_report_sim_ms"] == 10_000
    assert stale.sample_refs == (2,)
    assert stale.compared_values["last_reported_stage"] == "DOWNLOADING"


def test_dia_02_paused_clock_replay_is_idempotent_and_requires_advancing_time():
    engine = DiagnosticEngine(POLICY)
    history = [
        snap(index + 1, t, retained=0, displayed=0, throughput=0)
        for index, t in enumerate(range(0, 125_001, 5000))
    ]
    first = engine.evaluate(history, 120_000)
    repeated = engine.evaluate(history, 120_000)
    assert repeated == first
    assert len(repeated.events) == 1
    later = engine.evaluate(history, 121_000)
    assert len(later.events) == 1
    assert later.finding("DOWNLOAD_STALLED").detected_sim_ms == 120_000
    try:
        engine.evaluate(history, 119_000)
    except ValueError as error:
        assert "backwards" in str(error)
    else:
        raise AssertionError("evaluation time must not move backwards")


def test_dia_13_stall_duration_119_120_121_seconds():
    observations = [
        snap(index + 1, t, retained=0, displayed=0, throughput=0)
        for index, t in enumerate(range(0, 130_001, 5000))
    ]
    assert not evaluate(observations, POLICY, 119_000).findings
    at = evaluate(observations, POLICY, 120_000).finding("DOWNLOAD_STALLED")
    after = evaluate(observations, POLICY, 121_000).finding("DOWNLOAD_STALLED")
    assert at.detected_sim_ms == 120_000
    assert after.detected_sim_ms == 120_000


def test_dia_13_mismatch_duration_34_35_36_seconds_and_clear_54_55_56():
    history = mismatch_series(open_until_ms=40_000, clear_gap="2", until_ms=60_000)
    assert not any(
        f.code == "PROGRESS_REPORTING_MISMATCH" for f in evaluate(history, POLICY, 34_000).findings
    )
    at = evaluate(history, POLICY, 35_000).finding("PROGRESS_REPORTING_MISMATCH")
    after = evaluate(history, POLICY, 36_000).finding("PROGRESS_REPORTING_MISMATCH")
    assert at.detected_sim_ms == 35_000
    assert after.detected_sim_ms == 35_000
    assert (
        evaluate(history, POLICY, 54_000).finding("PROGRESS_REPORTING_MISMATCH").status
        is FindingStatus.OPEN
    )
    resolved = evaluate(history, POLICY, 55_000).finding("PROGRESS_REPORTING_MISMATCH")
    still = evaluate(history, POLICY, 56_000).finding("PROGRESS_REPORTING_MISMATCH")
    assert resolved.status is FindingStatus.RESOLVED
    assert resolved.resolved_sim_ms == 55_000
    assert still.resolved_sim_ms == 55_000


def test_dia_13_low_duration_89_90_91_seconds_and_clear_154_155_156():
    history = mixed_low_recovery_series()
    assert not any(
        f.code == "NETWORK_THROUGHPUT_LOW" for f in evaluate(history, POLICY, 89_000).findings
    )
    at = evaluate(history, POLICY, 90_000).finding("NETWORK_THROUGHPUT_LOW")
    after = evaluate(history, POLICY, 91_000).finding("NETWORK_THROUGHPUT_LOW")
    assert at.detected_sim_ms == 90_000
    assert after.detected_sim_ms == 90_000
    assert (
        evaluate(history, POLICY, 154_000).finding("NETWORK_THROUGHPUT_LOW").status
        is FindingStatus.OPEN
    )
    assert (
        evaluate(history, POLICY, 155_000).finding("NETWORK_THROUGHPUT_LOW").status
        is FindingStatus.RESOLVED
    )
    assert (
        evaluate(history, POLICY, 156_000).finding("NETWORK_THROUGHPUT_LOW").resolved_sim_ms
        == 155_000
    )


def test_dia_13_telemetry_stale_duration_14_15_16_seconds():
    history = [snap(1, 0, retained=0, displayed=0)]
    assert not evaluate(history, POLICY, 14_000).findings
    at = evaluate(history, POLICY, 15_000).finding("TELEMETRY_STALE")
    after = evaluate(history, POLICY, 16_000).finding("TELEMETRY_STALE")
    assert at.detected_sim_ms == 15_000
    assert after.detected_sim_ms == 15_000
    assert not evaluate(history, POLICY, 14_999).findings


def _recovery_at(rate: str, until_ms: int = 191_000) -> list:
    observations = []
    total = Decimal(0)
    for index, t in enumerate(range(0, until_ms + 1, 5000)):
        current = Decimal("1") if t <= 115_000 else Decimal(rate)
        if index:
            total += current * Decimal(625_000)
        observations.append(
            snap(
                index + 1,
                t,
                retained=int(total),
                package=10_000_000_000,
                displayed="0",
                throughput=str(current),
            )
        )
    return observations


def test_dia_13_low_recovery_threshold_below_equal_above_three_mbps():
    below = evaluate(_recovery_at("2.999"), POLICY, 180_000).finding("NETWORK_THROUGHPUT_LOW")
    equal = evaluate(_recovery_at("3.0"), POLICY, 175_000).finding("NETWORK_THROUGHPUT_LOW")
    above = evaluate(_recovery_at("3.001"), POLICY, 175_000).finding("NETWORK_THROUGHPUT_LOW")
    assert below is not None and below.status is FindingStatus.OPEN
    assert equal.status is FindingStatus.RESOLVED and equal.resolved_sim_ms == 175_000
    assert above.status is FindingStatus.RESOLVED and above.resolved_sim_ms == 175_000
    assert (
        evaluate(_recovery_at("3.0"), POLICY, 174_000).finding("NETWORK_THROUGHPUT_LOW").status
        is FindingStatus.OPEN
    )
    assert (
        evaluate(_recovery_at("3.0"), POLICY, 176_000).finding("NETWORK_THROUGHPUT_LOW").status
        is FindingStatus.RESOLVED
    )


def test_dia_13_mismatch_clear_threshold_below_equal_above_two_points():
    for clear_gap, expected in [("1.9", "RESOLVED"), ("2.0", "RESOLVED"), ("2.1", "OPEN")]:
        history = mismatch_series(clear_gap=clear_gap, until_ms=70_000)
        finding = evaluate(history, POLICY, 70_000).finding("PROGRESS_REPORTING_MISMATCH")
        assert finding.status.value == expected
        if expected == "RESOLVED":
            assert finding.resolved_sim_ms == 55_000


def test_dia_13_excessive_retries_threshold_five_six_and_retry_windows_span_stages():
    stages = [
        OtaStage.DOWNLOADING,
        OtaStage.TRANSFER_PAUSED,
        OtaStage.CONNECTING,
        OtaStage.DOWNLOADING,
        OtaStage.RETRY_WAIT,
        OtaStage.CONNECTING,
        OtaStage.DOWNLOADING,
    ]
    observations = [
        snap(
            index + 1,
            t,
            stage=stages[index % len(stages)],
            retained=(index + 1) * 6_250_000,
            package=1_000_000_000,
            displayed="0",
            throughput="10",
            retries=index,
            connected=stages[index % len(stages)]
            not in {OtaStage.TRANSFER_PAUSED, OtaStage.RETRY_WAIT},
        )
        for index, t in enumerate(range(0, 65_001, 5000))
    ]
    at_five = evaluate(observations, POLICY, 29_000)
    assert not any(f.code == "EXCESSIVE_RETRIES" for f in at_five.findings)
    at_six = evaluate(observations, POLICY, 30_000)
    found = at_six.finding("EXCESSIVE_RETRIES")
    assert found is not None
    assert found.detected_sim_ms == 30_000
    assert found.evidence_grade.value == "STRONG"
    assert found.severity.value == "MEDIUM"


def test_dia_13_recovered_mismatch_reopens_at_cooldown_end_with_evidence_since_recovery():
    observations = []
    for index, t in enumerate(range(0, 120_001, 5000)):
        retained = 500_000_000 + index * 1_000_000
        actual = Decimal(retained) * Decimal(100) / Decimal(1_000_000_000)
        if index == 0:
            gap = Decimal(0)
        elif t < 40_000:
            gap = Decimal("10.1")
        elif t < 60_000:
            gap = Decimal(2)
        else:
            gap = Decimal("10.1")
        observations.append(
            snap(
                index + 1,
                t,
                retained=retained,
                displayed=actual - gap,
                throughput="10",
            )
        )
    before = evaluate(observations, POLICY, 89_000)
    resolved = before.finding("PROGRESS_REPORTING_MISMATCH")
    assert resolved.status is FindingStatus.RESOLVED
    assert resolved.resolved_sim_ms == 55_000
    at_89 = [
        finding for finding in before.findings if finding.code == "PROGRESS_REPORTING_MISMATCH"
    ]
    assert len(at_89) == 1
    at_90 = evaluate(observations, POLICY, 90_000)
    reopened = [
        finding for finding in at_90.findings if finding.code == "PROGRESS_REPORTING_MISMATCH"
    ]
    assert len(reopened) == 2
    new = reopened[-1]
    assert new.occurrence_id != resolved.occurrence_id
    assert new.first_seen_sim_ms == 60_000
    assert new.detected_sim_ms == 90_000
    assert new.status is FindingStatus.OPEN
