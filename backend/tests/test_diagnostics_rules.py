"""DIA requirements: rule semantics, lifecycle, severity and evidence."""

from __future__ import annotations

from decimal import Decimal

import pytest

from ota_sim.composition.headless import HeadlessRunner
from ota_sim.diagnostics.contracts import FindingStatus
from ota_sim.diagnostics.engine import evaluate
from ota_sim.diagnostics.policy import load_policy_v1
from ota_sim.observation.contracts import OtaStage
from ota_sim.simulation.scenarios import core_config
from tests.helpers import snap

POLICY = load_policy_v1()


def low_series(
    mbps: str,
    *,
    until_ms: int,
    package: int = 10_000_000_000,
    package_step: bool = True,
) -> list:
    rate = Decimal(mbps)
    total = Decimal(0)
    observations = []
    step = 5000
    for index, t in enumerate(range(0, until_ms + 1, step)):
        if index:
            total += rate * Decimal(125_000) * Decimal(step // 1000)
        observations.append(
            snap(
                index + 1,
                t,
                retained=int(total),
                package=package,
                displayed="0" if package_step else None,
                throughput=mbps,
            )
        )
    return observations


def mixed_low_recovery_series() -> list:
    """1 Mbps through 115 s, then 10 Mbps from 120 s (hand-calculated boundary)."""

    observations = []
    total = Decimal(0)
    for index, t in enumerate(range(0, 165_001, 5000)):
        rate = Decimal("1") if t <= 115_000 else Decimal("10")
        if index:
            total += rate * Decimal(625_000)
        observations.append(
            snap(
                index + 1,
                t,
                retained=int(total),
                package=10_000_000_000,
                displayed="0",
                throughput=str(rate),
            )
        )
    return observations


def stall_series(end_ms: int = 130_000) -> list:
    return [
        snap(index + 1, t, retained=0, displayed=0, throughput=0)
        for index, t in enumerate(range(0, end_ms + 1, 5000))
    ]


def mismatch_series(
    *,
    gap: str = "10.1",
    open_until_ms: int = 40_000,
    clear_gap: str = "2",
    until_ms: int = 70_000,
) -> list:
    observations = []
    for index, t in enumerate(range(0, until_ms + 1, 5000)):
        retained = 500_000_000 + index * 1_000_000
        actual = Decimal(retained) * Decimal(100) / Decimal(1_000_000_000)
        if index == 0:
            displayed = actual
        elif t < open_until_ms:
            displayed = actual - Decimal(gap)
        else:
            displayed = actual - Decimal(clear_gap)
        observations.append(
            snap(
                index + 1,
                t,
                retained=retained,
                package=1_000_000_000,
                displayed=displayed,
                throughput="10",
            )
        )
    return observations


def test_dia_03_stale_opens_at_15_seconds_and_needs_two_fresh_reports_5s_apart():
    history = [snap(1, 0, retained=0, displayed=0)]
    before = evaluate(history, POLICY, 14_000)
    assert before.findings == ()
    at = evaluate(history, POLICY, 15_000)
    stale = at.finding("TELEMETRY_STALE")
    assert stale is not None
    assert stale.detected_sim_ms == 15_000
    assert stale.first_seen_sim_ms == 15_000
    assert stale.classification.value == "OBSERVABILITY_GAP"
    assert stale.status is FindingStatus.OPEN
    assert stale.severity.value == "MEDIUM"
    assert stale.evidence_grade.value == "STRONG"

    fresh = [
        snap(2, 20_000, retained=100, displayed="0.01", throughput="10"),
        snap(3, 25_000, retained=200, displayed="0.02", throughput="10"),
    ]
    one_report = evaluate(history + fresh[:1], POLICY, 24_999)
    assert one_report.finding("TELEMETRY_STALE").status is FindingStatus.OPEN
    recovered = evaluate(history + fresh, POLICY, 25_000)
    found = recovered.finding("TELEMETRY_STALE")
    assert found.status is FindingStatus.RESOLVED
    assert found.resolution.value == "RECOVERED"
    assert found.resolved_sim_ms == 25_000
    assert [event.event_type.value for event in recovered.events].count("FINDING_RECOVERED") == 1


def test_dia_03_expected_stream_start_and_independent_alternate_heartbeat_profile():
    empty = evaluate([], POLICY, 14_999)
    assert empty.findings == ()
    opened = evaluate([], POLICY, 15_000)
    stale = opened.finding("TELEMETRY_STALE")
    assert stale is not None
    assert stale.detected_sim_ms == 15_000

    alternate = POLICY.model_copy(
        update={"expected_heartbeat_ms": 1000, "profile": "heartbeat-1000"}
    )
    assert alternate.telemetry_stale_after_ms == 3000
    assert alternate.policy_hash != POLICY.policy_hash
    assert evaluate([], alternate, 2999).findings == ()
    alt_stale = evaluate([], alternate, 3000).finding("TELEMETRY_STALE")
    assert alt_stale is not None
    assert alt_stale.detected_sim_ms == 3000
    alternate_reports = [
        snap(1, 3500, retained=100, displayed="0.01", throughput="10"),
        snap(2, 4500, retained=200, displayed="0.02", throughput="10"),
    ]
    assert (
        evaluate(alternate_reports, alternate, 4499).finding("TELEMETRY_STALE").status
        is FindingStatus.OPEN
    )
    assert (
        evaluate(alternate_reports, alternate, 4500).finding("TELEMETRY_STALE").status
        is FindingStatus.RESOLVED
    )


def test_dia_04_stall_opens_after_120_seconds_unchanged_and_clears_after_two_increases():
    history = stall_series(130_000)
    before = evaluate(history, POLICY, 119_000)
    assert before.findings == ()
    at = evaluate(history, POLICY, 120_000)
    finding = at.finding("DOWNLOAD_STALLED")
    assert finding is not None
    assert finding.first_seen_sim_ms == 0
    assert finding.detected_sim_ms == 120_000
    assert finding.status is FindingStatus.OPEN
    assert finding.severity.value == "HIGH"
    after = evaluate(history, POLICY, 121_000)
    assert after.finding("DOWNLOAD_STALLED").detected_sim_ms == 120_000

    with_one_increase = [
        *history,
        snap(28, 135000, retained=100, displayed="0.00001", throughput="10"),
    ]
    still_open = evaluate(with_one_increase, POLICY, 135_000)
    assert still_open.finding("DOWNLOAD_STALLED").status is FindingStatus.OPEN
    with_two_increases = [
        *with_one_increase,
        snap(29, 140000, retained=200, displayed="0.00002", throughput="10"),
    ]
    recovered = evaluate(with_two_increases, POLICY, 140_000)
    resolved = recovered.finding("DOWNLOAD_STALLED")
    assert resolved.status is FindingStatus.RESOLVED
    assert resolved.resolution.value == "RECOVERED"
    assert resolved.resolved_sim_ms == 140_000
    assert len([e for e in recovered.events if e.event_type.value == "FINDING_RECOVERED"]) == 1


def test_dia_04_rollback_resets_pending_window_and_transfer_completion_clears():
    observations = []
    for index, t in enumerate(range(0, 101_000, 5000)):
        retained = 0 if t < 55_000 else 100
        if t >= 100_000:
            retained = 50
        observations.append(snap(index + 1, t, retained=retained, displayed=0, throughput=0))
    # A long unchanged run reaches only 40 s before a byte change; the rollback at 100 s
    # must reset the 120 s window rather than opening at 160 s.
    observations += [
        snap(index + 25, t, retained=50, displayed=0, throughput=0)
        for index, t in enumerate(range(105_000, 221_000, 5000))
    ]
    before = evaluate(observations, POLICY, 219_000)
    assert before.findings == ()
    at = evaluate(observations, POLICY, 220_000)
    finding = at.finding("DOWNLOAD_STALLED")
    assert finding is not None
    assert finding.first_seen_sim_ms == 100_000
    assert finding.detected_sim_ms == 220_000

    complete = [
        *observations,
        snap(
            90,
            225000,
            package=1000000000,
            stage=OtaStage.VERIFYING,
            retained=1000000000,
            displayed=100,
        ),
    ]
    transfer_done = evaluate(complete, POLICY, 225_000)
    done = transfer_done.finding("DOWNLOAD_STALLED")
    assert done.status is FindingStatus.RESOLVED
    assert done.resolution.value == "RECOVERED"


def test_dia_05_low_throughput_opens_after_window_and_60_second_sustain_and_clears():
    history = mixed_low_recovery_series()
    before = evaluate(history, POLICY, 89_000)
    assert not any(f.code == "NETWORK_THROUGHPUT_LOW" for f in before.findings)
    at = evaluate(history, POLICY, 90_000)
    finding = at.finding("NETWORK_THROUGHPUT_LOW")
    assert finding is not None
    assert finding.first_seen_sim_ms == 30_000
    assert finding.detected_sim_ms == 90_000
    assert finding.severity.value == "MEDIUM"
    after = evaluate(history, POLICY, 91_000)
    assert after.finding("NETWORK_THROUGHPUT_LOW").detected_sim_ms == 90_000
    still_open = evaluate(history, POLICY, 154_000)
    assert still_open.finding("NETWORK_THROUGHPUT_LOW").status is FindingStatus.OPEN
    recovered = evaluate(history, POLICY, 155_000)
    resolved = recovered.finding("NETWORK_THROUGHPUT_LOW")
    assert resolved.status is FindingStatus.RESOLVED
    assert resolved.resolved_sim_ms == 155_000
    assert resolved.resolution.value == "RECOVERED"


def test_dia_05_numeric_low_threshold_is_strict_and_zero_suppresses():
    at_89 = evaluate(low_series("1.999", until_ms=100_000), POLICY, 89_000)
    assert at_89.findings == ()
    opens = evaluate(low_series("1.999", until_ms=100_000), POLICY, 90_000)
    assert opens.finding("NETWORK_THROUGHPUT_LOW") is not None
    equality = evaluate(low_series("2.0", until_ms=100_000), POLICY, 90_000)
    above = evaluate(low_series("2.001", until_ms=100_000), POLICY, 90_000)
    assert not any(f.code == "NETWORK_THROUGHPUT_LOW" for f in equality.findings)
    assert not any(f.code == "NETWORK_THROUGHPUT_LOW" for f in above.findings)

    zero = [
        snap(index + 1, t, retained=0, displayed=0, throughput=0)
        for index, t in enumerate(range(0, 100_001, 5000))
    ]
    no_low_at_90 = evaluate(zero, POLICY, 90_000)
    assert not any(f.code == "NETWORK_THROUGHPUT_LOW" for f in no_low_at_90.findings)
    assert no_low_at_90.findings == ()
    assert (
        evaluate(
            [
                snap(1, 0, retained=0, displayed=0, throughput=10),
                snap(2, 5000, retained=625_000, displayed="0.0625", throughput=10),
            ],
            POLICY,
            5000,
        ).findings
        == ()
    )


def test_dia_05_low_throughput_requires_connected_reports():
    disconnected = []
    total = Decimal(0)
    for index, t in enumerate(range(0, 100_001, 5000)):
        if index:
            total += Decimal(625_000)
        disconnected.append(
            snap(
                index + 1,
                t,
                retained=int(total),
                package=10_000_000_000,
                displayed="0",
                throughput="1",
                connected=False,
            )
        )
    result = evaluate(disconnected, POLICY, 150_000)
    assert not any(f.code == "NETWORK_THROUGHPUT_LOW" for f in result.findings)
    assert not any(f.code == "DOWNLOAD_STALLED" for f in result.findings)


@pytest.mark.parametrize(
    "stage",
    [OtaStage.VERIFYING, OtaStage.INSTALLING, OtaStage.RETRY_WAIT, OtaStage.TRANSFER_PAUSED],
)
def test_dia_07_no_network_throughput_claim_in_inactive_transfer_stages(stage):
    observations = []
    for index, t in enumerate(range(0, 150_001, 5000)):
        observations.append(
            snap(
                index + 1,
                t,
                stage=stage,
                retained=index * 625_000,
                package=10_000_000_000,
                displayed="0",
                throughput="1",
                connected=stage not in {OtaStage.RETRY_WAIT, OtaStage.TRANSFER_PAUSED},
            )
        )
    result = evaluate(observations, POLICY, 150_000)
    assert not any(
        finding.code in {"NETWORK_THROUGHPUT_LOW", "DOWNLOAD_STALLED"}
        for finding in result.findings
    )


def test_dia_06_mismatch_opens_30_seconds_after_first_qualifying_sample_and_clears_at_15_seconds():
    history = mismatch_series(open_until_ms=40_000, clear_gap="2", until_ms=70_000)
    before = evaluate(history, POLICY, 34_000)
    assert not any(f.code == "PROGRESS_REPORTING_MISMATCH" for f in before.findings)
    at = evaluate(history, POLICY, 35_000)
    finding = at.finding("PROGRESS_REPORTING_MISMATCH")
    assert finding is not None
    assert finding.first_seen_sim_ms == 5000
    assert finding.detected_sim_ms == 35_000
    assert finding.severity.value == "MEDIUM"
    after = evaluate(history, POLICY, 36_000)
    assert after.finding("PROGRESS_REPORTING_MISMATCH").detected_sim_ms == 35_000
    assert (
        evaluate(history, POLICY, 54_000).finding("PROGRESS_REPORTING_MISMATCH").status
        is FindingStatus.OPEN
    )
    recovered = evaluate(history, POLICY, 55_000)
    resolved = recovered.finding("PROGRESS_REPORTING_MISMATCH")
    assert resolved.status is FindingStatus.RESOLVED
    assert resolved.resolved_sim_ms == 55_000
    assert resolved.resolution.value == "RECOVERED"


def test_dia_06_gap_threshold_is_strict_and_continuation_and_absolute_clear_are_required():
    for gap in ["9.9", "10.0", "10.1"]:
        history = mismatch_series(gap=gap, open_until_ms=40_000, until_ms=45_000)
        result = evaluate(history, POLICY, 40_000)
        found = result.finding("PROGRESS_REPORTING_MISMATCH")
        if gap == "10.1":
            assert found is not None and found.detected_sim_ms == 35_000
        else:
            assert found is None

    # A mismatch with no continuing progress must not open.
    stalled_display = [
        snap(index + 1, t, retained=500_000_000, displayed="39.9", throughput=0)
        for index, t in enumerate(range(0, 60_001, 5000))
    ]
    assert not any(
        f.code == "PROGRESS_REPORTING_MISMATCH"
        for f in evaluate(stalled_display, POLICY, 50_000).findings
    )

    unsynchronized_completion = [
        *mismatch_series(until_ms=40000),
        snap(
            20,
            40000,
            stage=OtaStage.COMPLETED,
            retained=1000000000,
            package=1000000000,
            displayed="50",
            throughput=0,
            terminal=True,
            reported_version="SYN-1.5.0",
        ),
    ]
    ended = evaluate(unsynchronized_completion, POLICY, 40_000)
    resolved = ended.finding("PROGRESS_REPORTING_MISMATCH")
    assert resolved.status is FindingStatus.OPEN
    assert resolved.resolved_sim_ms is None
    assert ended.summary.value == "ABNORMAL_OBSERVATION"


def test_dia_07_explicit_disconnection_suppresses_new_stall_until_connected_evidence_restarts():
    observations = []
    timestamps = list(range(0, 231_000, 5000))
    for index, t in enumerate(timestamps):
        connected = t != 105_000
        observations.append(
            snap(
                index + 1,
                t,
                retained=0,
                displayed=0,
                throughput=0,
                connected=connected,
            )
        )
    at_120 = evaluate(observations, POLICY, 120_000)
    assert not any(f.code == "DOWNLOAD_STALLED" for f in at_120.findings)
    at_225 = evaluate(observations, POLICY, 225_000)
    assert not any(f.code == "DOWNLOAD_STALLED" for f in at_225.findings)
    at_230 = evaluate(observations, POLICY, 230_000)
    opened = at_230.finding("DOWNLOAD_STALLED")
    assert opened is not None
    # Connected evidence restarted at 110 s after the explicit disconnection.
    assert opened.first_seen_sim_ms == 110_000
    assert opened.detected_sim_ms == 230_000


def test_dia_07_terminal_failure_ends_unresolved_never_recovered():
    result = HeadlessRunner(core_config("actual_stall")).run()
    stall = result.diagnostics.finding("DOWNLOAD_STALLED")
    assert stall.status is FindingStatus.ENDED_UNRESOLVED
    assert stall.resolution.value == "ENDED_UNRESOLVED"
    assert stall.resolved_sim_ms == 740_000
    assert all(event.event_type.value != "FINDING_RECOVERED" for event in result.diagnostics.events)


def test_dia_09_stale_suspends_and_fresh_progress_recovers_only_from_new_evidence():
    base = stall_series(120_000)
    history = [
        *base,
        snap(26, 150000, retained=100, displayed="0.00001", throughput="10"),
        snap(27, 155000, retained=200, displayed="0.00002", throughput="10"),
        snap(28, 160000, retained=300, displayed="0.00003", throughput="10"),
    ]
    opened = evaluate(base, POLICY, 120_000)
    assert opened.finding("DOWNLOAD_STALLED").status is FindingStatus.OPEN
    stale = evaluate(history, POLICY, 135_000)
    stall = stale.finding("DOWNLOAD_STALLED")
    assert stall.status is FindingStatus.SUSPENDED
    assert stall.status_reason == "TELEMETRY_STALE"
    telemetry = stale.finding("TELEMETRY_STALE")
    assert telemetry is not None and telemetry.status is FindingStatus.OPEN
    assert [e.event_type.value for e in stale.events].count("FINDING_SUSPENDED") == 1
    assert stall.occurrence_id == opened.finding("DOWNLOAD_STALLED").occurrence_id

    before_second = evaluate(history, POLICY, 154_999)
    assert before_second.finding("DOWNLOAD_STALLED").status is FindingStatus.SUSPENDED
    at_155 = evaluate(history, POLICY, 155_000)
    assert at_155.finding("TELEMETRY_STALE").status is FindingStatus.RESOLVED
    assert at_155.finding("DOWNLOAD_STALLED").status is FindingStatus.SUSPENDED
    at_160 = evaluate(history, POLICY, 160_000)
    recovered = at_160.finding("DOWNLOAD_STALLED")
    assert recovered.status is FindingStatus.RESOLVED
    assert recovered.resolved_sim_ms == 160_000
    assert recovered.resolution.value == "RECOVERED"
    phases = [evidence.phase.value for evidence in recovered.evidence_history]
    assert phases == ["FINDING_OPENED", "FINDING_SUSPENDED", "FINDING_RECOVERED"]
    assert recovered.occurrence_id == stall.occurrence_id
    assert any(
        event.event_type.value == "FINDING_SUSPENDED" and event.occurrence_id == stall.occurrence_id
        for event in at_160.events
    )


def test_dia_09_insufficient_follow_up_stays_suspended_then_resumes_same_occurrence():
    base = stall_series(120_000)
    fresh = [
        snap(index + 26, 150_000 + index * 5000, retained=0, displayed=0, throughput=0)
        for index in range(26)
    ]
    history = base + fresh
    at_200 = evaluate(history, POLICY, 200_000)
    stall = at_200.finding("DOWNLOAD_STALLED")
    assert stall.status is FindingStatus.SUSPENDED
    assert at_200.finding("TELEMETRY_STALE").status is FindingStatus.RESOLVED
    at_269 = evaluate(history, POLICY, 269_000)
    assert at_269.finding("DOWNLOAD_STALLED").status is FindingStatus.SUSPENDED
    at_270 = evaluate(history, POLICY, 270_000)
    resumed = at_270.finding("DOWNLOAD_STALLED")
    assert resumed.status is FindingStatus.OPEN
    assert resumed.occurrence_id == stall.occurrence_id
    assert resumed.detected_sim_ms == 120_000
    assert [event.event_type.value for event in at_270.events].count("FINDING_RESUMED") == 1


def test_dia_09_terminal_unresolved_preserves_evidence_and_never_calls_absence_recovery():
    base = stall_series(120_000)
    terminal = snap(
        26,
        160_000,
        stage=OtaStage.FAILED,
        retained=0,
        displayed=0,
        throughput=0,
        failure_code="TRANSFER_TIMEOUT",
        terminal=True,
    )
    result = evaluate([*base, terminal], POLICY, 160_000)
    stall = result.finding("DOWNLOAD_STALLED")
    telemetry = result.finding("TELEMETRY_STALE")
    assert stall.status is FindingStatus.ENDED_UNRESOLVED
    assert stall.resolution.value == "ENDED_UNRESOLVED"
    assert telemetry.status is FindingStatus.ENDED_UNRESOLVED
    assert telemetry.resolved_sim_ms == 160_000
    assert len(stall.evidence_history) >= 2
    assert result.summary.value == "CONFIRMED_FAILURE"
    assert all(e.event_type.value != "FINDING_RECOVERED" for e in result.events)


def test_dia_10_summary_priority_and_two_sample_normal_rule():
    one = evaluate([snap(1, 0, retained=0, displayed=0)], POLICY, 0)
    assert one.summary.value == "INSUFFICIENT_EVIDENCE"
    two = evaluate(
        [
            snap(1, 0, retained=0, displayed=0),
            snap(2, 1000, retained=1_250_000, displayed="0.125"),
        ],
        POLICY,
        1000,
    )
    assert two.summary.value == "NORMAL_OPERATION"
    stale = evaluate([snap(1, 0, retained=0, displayed=0)], POLICY, 15_000)
    assert stale.summary.value == "INSUFFICIENT_EVIDENCE"
    assert all(f.code not in {"NORMAL_OPERATION", "INSUFFICIENT_EVIDENCE"} for f in stale.findings)

    stall = evaluate(stall_series(125_000), POLICY, 120_000)
    assert stall.summary.value == "ABNORMAL_OBSERVATION"
    assert all(f.code not in {"NORMAL_OPERATION", "INSUFFICIENT_EVIDENCE"} for f in stall.findings)
    completed = snap(
        1,
        15_000,
        stage=OtaStage.COMPLETED,
        retained=1000,
        package=1000,
        displayed=100,
        throughput=0,
        terminal=True,
        reported_version="SYN-1.5.0",
    )
    assert evaluate([completed], POLICY, 20_000).summary.value == "NORMAL_OPERATION"
    failed = snap(
        1,
        15_000,
        stage=OtaStage.FAILED,
        retained=0,
        package=1000,
        displayed=0,
        throughput=0,
        terminal=True,
        failure_code="TRANSFER_TIMEOUT",
    )
    assert evaluate([failed], POLICY, 20_000).summary.value == "CONFIRMED_FAILURE"


def test_dia_10_recovery_is_a_lifecycle_event_not_a_finding_code():
    result = HeadlessRunner(core_config("stale_display")).run()
    assert {finding.code for finding in result.diagnostics.findings} == {
        "PROGRESS_REPORTING_MISMATCH"
    }
    assert any(event.event_type.value == "FINDING_RECOVERED" for event in result.diagnostics.events)
    assert all("RECOVERED" not in finding.code for finding in result.diagnostics.findings)


def test_dia_11_evidence_grades_match_observations_and_never_use_percentages():
    stall = evaluate(stall_series(125_000), POLICY, 120_000).finding("DOWNLOAD_STALLED")
    assert stall.evidence_grade.value == "STRONG"
    assert stall.classification.value == "OBSERVED_SYMPTOM"
    mismatch = evaluate(mismatch_series(until_ms=40_000), POLICY, 35_000).finding(
        "PROGRESS_REPORTING_MISMATCH"
    )
    assert mismatch.evidence_grade.value == "STRONG"
    assert mismatch.classification.value == "OBSERVED_SYMPTOM"
    low = evaluate(mixed_low_recovery_series(), POLICY, 90_000).finding("NETWORK_THROUGHPUT_LOW")
    assert low.evidence_grade.value == "STRONG"
    assert low.classification.value == "OBSERVED_SYMPTOM"
    stale = evaluate([snap(1, 0, retained=0, displayed=0)], POLICY, 15_000).finding(
        "TELEMETRY_STALE"
    )
    assert stale.evidence_grade.value == "STRONG"
    assert stale.classification.value == "OBSERVABILITY_GAP"
    for finding in (stall, mismatch, low, stale):
        blob = finding.model_dump_json()
        assert "confidence" not in blob
        assert finding.suggested_next_check
        assert finding.uncertainty
        assert finding.threshold
        assert finding.sample_refs
        assert finding.compared_values
        assert finding.policy_version == POLICY.version
        assert finding.policy_hash == POLICY.policy_hash
