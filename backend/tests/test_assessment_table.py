"""expected-value table: hand work first, then the assessment answer.

Times are seconds from the start of the download, one report every 5 s;
bytes advance at 10 Mbps (1.25 MB/s) unless the row says otherwise.  Every
expected value below was derived from that arithmetic and the policy, not
copied from an engine run.
"""

from __future__ import annotations

from ota_sim.diagnostics.contracts import (
    DOWNLOAD_RULES,
    Assessment,
    aggregate,
)
from ota_sim.diagnostics.engine import DiagnosticEngine
from ota_sim.diagnostics.policy import load_policy_v1_1
from ota_sim.observation.contracts import OtaStage
from tests.helpers import snap

POLICY = load_policy_v1_1()
NORMAL = "NORMAL_OPERATION"
ABNORMAL = "ABNORMAL_OBSERVATION"
INSUFFICIENT = "INSUFFICIENT_EVIDENCE"
CONFIRMED = "CONFIRMED_FAILURE"


def _run(observations, times):
    """Advance one engine, handing it only reports delivered by each time."""

    engine = DiagnosticEngine(POLICY)
    results = []
    for now in times:
        delivered = [obs for obs in observations if obs.delivered_sim_ms <= now]
        results.append(engine.evaluate(delivered, now))
    return results


def _non_passed(result):
    """Every non-PASSED, non-NOT_APPLICABLE check as (result, reason, observed, required)."""

    return {
        check.code: (
            check.result,
            check.reason_code,
            None
            if check.window_start_sim_ms is None
            else result.evaluation_sim_ms - check.window_start_sim_ms,
            check.required_ms,
        )
        for check in result.checks
        if check.result not in ("PASSED", "NOT_APPLICABLE")
    }


def _assert_row(result, *, summary, assessment, non_passed):
    assert result.summary.value == summary
    assert result.assessment.value == assessment
    assert _non_passed(result) == non_passed
    # The published checks alone must give the same assessment (rule: one table).
    assert aggregate(result.checks, bool(result.suspended)) is result.assessment
    # Rule 5: a value other than NORMAL_SUPPORTED always names a reason; and
    # NORMAL_SUPPORTED needs a positive result, never an empty list or missing data
    # (rule 1: all three download checks passed, or a passed final report).
    if result.assessment is not Assessment.NORMAL_SUPPORTED:
        assert _non_passed(result) or result.suspended
    else:
        by_code = {check.code: check for check in result.checks}
        assert by_code.get("FINAL_REPORT") is None or (by_code["FINAL_REPORT"].result == "PASSED")
        assert by_code.get("FINAL_REPORT") is not None or all(
            by_code[code].result == "PASSED" for code in DOWNLOAD_RULES
        )


def _ten_mbps(t, *, package=10_000_000_000, **kwargs):
    return snap(1, t, retained=int(t * 1250), package=package, throughput="10", **kwargs)


def test_assessment_table_bytes_rise_25_and_30():
    observations = [
        snap(
            index + 1,
            t,
            retained=int(t * 1250),
            package=1_000_000_000,
            throughput="10",
        )
        for index, t in enumerate(range(0, 30_001, 5_000))
    ]
    at_25, at_30 = _run(observations, [25_000, 30_000])
    _assert_row(
        at_25,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={"NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "WINDOW_FILLING", 25_000, 30_000)},
    )
    _assert_row(at_30, summary=NORMAL, assessment="NORMAL_SUPPORTED", non_passed={})


def test_assessment_table_last_increase_at_100():
    observations = []
    for index, t in enumerate(range(0, 226_000, 5_000)):
        retained = int(min(t, 100_000) * 1250)
        observations.append(
            snap(
                index + 1,
                t,
                retained=retained,
                package=10_000_000_000,
                throughput="10" if t <= 100_000 else "0",
            )
        )
    at_105, at_219, at_220 = _run(observations, [105_000, 219_000, 220_000])
    _assert_row(
        at_105,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={"DOWNLOAD_STALLED": ("PENDING", "CONDITION_HOLDS", 5_000, 120_000)},
    )
    _assert_row(
        at_219,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={
            "DOWNLOAD_STALLED": ("PENDING", "CONDITION_HOLDS", 119_000, 120_000),
            "NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "NO_TRANSFER", None, None),
        },
    )
    _assert_row(
        at_220,
        summary=ABNORMAL,
        assessment="ABNORMAL",
        non_passed={
            "DOWNLOAD_STALLED": ("FAILED", "FINDING_OPEN", None, None),
            "NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "NO_TRANSFER", None, None),
        },
    )


def test_assessment_table_reports_end_after_300():
    observations = []
    for index, t in enumerate(range(0, 301_000, 5_000)):
        retained = int(min(t, 100_000) * 1250)
        observations.append(
            snap(
                index + 1,
                t,
                retained=retained,
                package=10_000_000_000,
                throughput="10" if t <= 100_000 else "0",
            )
        )
    at_314, at_315 = _run(observations, [314_000, 315_000])
    _assert_row(
        at_314,
        summary=ABNORMAL,
        assessment="ABNORMAL",
        non_passed={
            "DOWNLOAD_STALLED": ("FAILED", "FINDING_OPEN", None, None),
            "NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "NO_TRANSFER", None, None),
        },
    )
    stale = ("UNAVAILABLE", "REPORTS_STALE", None, None)
    _assert_row(
        at_315,
        summary=INSUFFICIENT,
        assessment="UNKNOWN",
        non_passed={
            "TELEMETRY_STALE": ("FAILED", "FINDING_OPEN", None, None),
            "EXCESSIVE_RETRIES": stale,
            "DOWNLOAD_STALLED": stale,
            "NETWORK_THROUGHPUT_LOW": stale,
            "PROGRESS_REPORTING_MISMATCH": stale,
        },
    )
    assert [f.code for f in at_315.findings if f.status.value == "SUSPENDED"] == [
        "DOWNLOAD_STALLED"
    ]
    assert len(at_315.suspended) == 1


def _back_at_365(*, rising):
    observations = []
    sequence = 0
    for t in range(0, 501_000, 5_000):
        if 305_000 <= t < 365_000:
            continue
        sequence += 1
        retained = int(min(t, 100_000) * 1250)
        if rising and t >= 365_000:
            retained = (100_000 * 1250) + (t - 365_000) * 1250
        observations.append(
            snap(
                sequence,
                t,
                retained=retained,
                package=10_000_000_000,
                throughput="10" if t <= 100_000 or (rising and t >= 365_000) else "0",
            )
        )
    return observations


def test_assessment_table_reports_back_at_365_with_equal_bytes():
    observations = _back_at_365(rising=False)
    at_365, at_370, at_484, at_485 = _run(observations, [365_000, 370_000, 484_000, 485_000])
    stale = ("UNAVAILABLE", "REPORTS_STALE", None, None)
    _assert_row(
        at_365,
        summary=INSUFFICIENT,
        assessment="UNKNOWN",
        non_passed={
            "TELEMETRY_STALE": ("FAILED", "FINDING_OPEN", None, None),
            "EXCESSIVE_RETRIES": stale,
            "DOWNLOAD_STALLED": stale,
            "NETWORK_THROUGHPUT_LOW": stale,
            "PROGRESS_REPORTING_MISMATCH": stale,
        },
    )
    _assert_row(
        at_370,
        summary=INSUFFICIENT,
        assessment="OBSERVING",
        non_passed={
            "DOWNLOAD_STALLED": ("PENDING", "CONDITION_HOLDS", 5_000, 120_000),
            "NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "WINDOW_FILLING", 5_000, 30_000),
        },
    )
    _assert_row(
        at_484,
        summary=INSUFFICIENT,
        assessment="OBSERVING",
        non_passed={
            "DOWNLOAD_STALLED": ("PENDING", "CONDITION_HOLDS", 119_000, 120_000),
            "NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "NO_TRANSFER", None, None),
        },
    )
    _assert_row(
        at_485,
        summary=ABNORMAL,
        assessment="ABNORMAL",
        non_passed={
            "DOWNLOAD_STALLED": ("FAILED", "FINDING_OPEN", None, None),
            "NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "NO_TRANSFER", None, None),
        },
    )
    assert [f.code for f in at_370.findings if f.status.value == "SUSPENDED"] == [
        "DOWNLOAD_STALLED"
    ]
    assert at_485.suspended == ()


def test_assessment_table_reports_back_at_365_with_rising_bytes():
    observations = _back_at_365(rising=True)
    at_370, at_375, at_390, at_395 = _run(observations, [370_000, 375_000, 390_000, 395_000])
    _assert_row(
        at_370,
        summary=INSUFFICIENT,
        assessment="OBSERVING",
        non_passed={"NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "WINDOW_FILLING", 5_000, 30_000)},
    )
    _assert_row(
        at_375,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={"NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "WINDOW_FILLING", 10_000, 30_000)},
    )
    _assert_row(
        at_390,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={"NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "WINDOW_FILLING", 25_000, 30_000)},
    )
    _assert_row(at_395, summary=NORMAL, assessment="NORMAL_SUPPORTED", non_passed={})
    assert at_370.suspended


def _display_history():
    """Display 10 points behind until 200 s, then stuck at its 200 s value (15 %)."""

    observations = []
    for index, t in enumerate(range(0, 331_000, 5_000)):
        retained = int(min(t, 300_000) * 1250)
        received_pct = retained * 100 / 1_000_000_000
        displayed = max(0, received_pct - 10) if t <= 200_000 else 15
        observations.append(
            snap(
                index + 1,
                t,
                retained=retained,
                package=1_000_000_000,
                displayed=str(displayed),
                throughput="10" if t <= 300_000 else "0",
            )
        )
    return observations


def test_assessment_table_display_gap_and_bytes_stop():
    observations = _display_history()
    at_200, at_205, at_234, at_235, at_330 = _run(
        observations, [200_000, 205_000, 234_000, 235_000, 330_000]
    )
    _assert_row(at_200, summary=NORMAL, assessment="NORMAL_SUPPORTED", non_passed={})
    pending = ("PENDING", "CONDITION_HOLDS", 0, 30_000)
    _assert_row(
        at_205,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={"PROGRESS_REPORTING_MISMATCH": pending},
    )
    _assert_row(
        at_234,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={"PROGRESS_REPORTING_MISMATCH": ("PENDING", "CONDITION_HOLDS", 29_000, 30_000)},
    )
    _assert_row(
        at_235,
        summary=ABNORMAL,
        assessment="ABNORMAL",
        non_passed={"PROGRESS_REPORTING_MISMATCH": ("FAILED", "FINDING_OPEN", None, None)},
    )
    _assert_row(
        at_330,
        summary=ABNORMAL,
        assessment="ABNORMAL",
        non_passed={
            "DOWNLOAD_STALLED": ("PENDING", "CONDITION_HOLDS", 30_000, 120_000),
            "NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "NO_TRANSFER", None, None),
            "PROGRESS_REPORTING_MISMATCH": ("FAILED", "FINDING_OPEN", None, None),
        },
    )


def test_assessment_table_verifying_for_an_hour():
    observations = []
    for index, t in enumerate(range(0, 3_001_000, 5_000)):
        stage = OtaStage.DOWNLOADING if t < 100_000 else OtaStage.VERIFYING
        retained = int(min(t, 100_000) * 1250)
        observations.append(
            snap(
                index + 1,
                t,
                retained=retained,
                package=10_000_000_000,
                stage=stage,
                throughput="10" if t <= 100_000 else "0",
            )
        )
    at_100, at_3000 = _run(observations, [100_000, 3_000_000])
    coverage = {"COVERAGE": ("NO_MONITOR", "STAGE_WITHOUT_RULE", None, None)}
    _assert_row(at_100, summary=NORMAL, assessment="UNKNOWN", non_passed=coverage)
    _assert_row(at_3000, summary=NORMAL, assessment="UNKNOWN", non_passed=coverage)


def test_assessment_table_retry_wait_interrupts_the_download():
    observations = []
    for index, t in enumerate(range(0, 346_000, 5_000)):
        retained = int(min(t, 100_000) * 1250)
        stage = OtaStage.RETRY_WAIT if 165_000 <= t <= 220_000 else OtaStage.DOWNLOADING
        observations.append(
            snap(
                index + 1,
                t,
                retained=retained,
                package=10_000_000_000,
                stage=stage,
                throughput="10" if t <= 100_000 else "0",
            )
        )
    at_160, at_165, at_225, at_344, at_345 = _run(
        observations, [160_000, 165_000, 225_000, 344_000, 345_000]
    )
    _assert_row(
        at_160,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={
            "DOWNLOAD_STALLED": ("PENDING", "CONDITION_HOLDS", 60_000, 120_000),
            "NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "NO_TRANSFER", None, None),
        },
    )
    _assert_row(
        at_165,
        summary=NORMAL,
        assessment="UNKNOWN",
        non_passed={"COVERAGE": ("NO_MONITOR", "STAGE_WITHOUT_RULE", None, None)},
    )
    _assert_row(
        at_225,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={
            "DOWNLOAD_STALLED": ("NOT_COMPLETED", "FIRST_REPORT_AFTER_GAP", None, None),
            "NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "WINDOW_FILLING", 0, 30_000),
        },
    )
    _assert_row(
        at_344,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={
            "DOWNLOAD_STALLED": ("PENDING", "CONDITION_HOLDS", 119_000, 120_000),
            "NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "NO_TRANSFER", None, None),
        },
    )
    _assert_row(
        at_345,
        summary=ABNORMAL,
        assessment="ABNORMAL",
        non_passed={
            "DOWNLOAD_STALLED": ("FAILED", "FINDING_OPEN", None, None),
            "NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "NO_TRANSFER", None, None),
        },
    )


def test_assessment_table_final_failed_at_165():
    observations = [
        snap(
            index + 1,
            t,
            retained=int(min(t, 100_000) * 1250),
            package=10_000_000_000,
            throughput="10" if t <= 100_000 else "0",
        )
        for index, t in enumerate(range(0, 161_000, 5_000))
    ]
    observations.append(
        snap(
            99,
            165_000,
            stage=OtaStage.FAILED,
            retained=125_000_000,
            package=10_000_000_000,
            displayed="0",
            throughput="0",
            failure_code="TRANSFER_TIMEOUT",
        )
    )
    at_160, at_165 = _run(observations, [160_000, 165_000])
    _assert_row(
        at_160,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={
            "DOWNLOAD_STALLED": ("PENDING", "CONDITION_HOLDS", 60_000, 120_000),
            "NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "NO_TRANSFER", None, None),
        },
    )
    _assert_row(
        at_165,
        summary=CONFIRMED,
        assessment="ABNORMAL",
        non_passed={"FINAL_REPORT": ("FAILED", "REPORTED_FAILED", None, None)},
    )
    assert [c.result for c in at_165.checks[:5]] == ["NOT_APPLICABLE"] * 5


def test_assessment_table_completed_at_20():
    observations = [
        snap(index + 1, t, retained=int(t * 1250), package=1_000_000_000, throughput="10")
        for index, t in enumerate(range(0, 15_001, 5_000))
    ]
    observations.append(
        snap(
            5,
            20_000,
            stage=OtaStage.COMPLETED,
            retained=1_000_000_000,
            package=1_000_000_000,
            displayed="100",
            throughput="10",
            reported_version="SYN-1.5.0",
        )
    )
    at_15, at_20 = _run(observations, [15_000, 20_000])
    _assert_row(
        at_15,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={"NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "WINDOW_FILLING", 15_000, 30_000)},
    )
    _assert_row(at_20, summary=NORMAL, assessment="NORMAL_SUPPORTED", non_passed={})


def test_assessment_table_one_report_lost_at_200():
    observations = [
        snap(
            index + 1,
            t,
            retained=int(t * 1250),
            package=10_000_000_000,
            throughput="10",
        )
        for index, t in enumerate(range(0, 241_000, 5_000))
        if t != 200_000
    ]
    at_205, at_230, at_235 = _run(observations, [205_000, 230_000, 235_000])
    _assert_row(
        at_205,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={
            "DOWNLOAD_STALLED": ("NOT_COMPLETED", "FIRST_REPORT_AFTER_GAP", None, None),
            "NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "WINDOW_FILLING", 0, 30_000),
        },
    )
    _assert_row(
        at_230,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={"NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "WINDOW_FILLING", 25_000, 30_000)},
    )
    _assert_row(at_235, summary=NORMAL, assessment="NORMAL_SUPPORTED", non_passed={})


def test_assessment_table_quiet_115_seconds_then_going_on_at_220():
    observations = []
    for index, t in enumerate(range(0, 226_000, 5_000)):
        if t <= 100_000:
            retained = int(t * 1250)
        elif t == 220_000:
            retained = 125_000_000 + 6_250_000
        elif t == 225_000:
            retained = 125_000_000 + 12_500_000
        else:
            retained = 125_000_000
        observations.append(
            snap(
                index + 1,
                t,
                retained=retained,
                package=10_000_000_000,
                throughput="10" if t <= 100_000 or t >= 220_000 else "0",
            )
        )
    at_215, at_220, at_225 = _run(observations, [215_000, 220_000, 225_000])
    _assert_row(
        at_215,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={
            "DOWNLOAD_STALLED": ("PENDING", "CONDITION_HOLDS", 115_000, 120_000),
            "NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "NO_TRANSFER", None, None),
        },
    )
    _assert_row(
        at_220,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={
            "NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "INTERVAL_WITHOUT_BYTES", None, None)
        },
    )
    _assert_row(at_225, summary=NORMAL, assessment="NORMAL_SUPPORTED", non_passed={})


def test_assessment_table_all_bytes_at_800_while_stage_stays_downloading():
    observations = [
        snap(
            index + 1,
            t,
            retained=int(min(t, 800_000) * 1250),
            package=1_000_000_000,
            throughput="10",
        )
        for index, t in enumerate(range(0, 801_000, 5_000))
    ]
    at_795, at_800 = _run(observations, [795_000, 800_000])
    _assert_row(at_795, summary=NORMAL, assessment="NORMAL_SUPPORTED", non_passed={})
    _assert_row(
        at_800,
        summary=NORMAL,
        assessment="UNKNOWN",
        non_passed={"COVERAGE": ("NO_MONITOR", "PACKAGE_COMPLETE_WITHOUT_RULE", None, None)},
    )


def test_assessment_table_not_connected_from_105():
    observations = []
    for index, t in enumerate(range(0, 106_000, 5_000)):
        retained = int(min(t, 100_000) * 1250)
        observations.append(
            snap(
                index + 1,
                t,
                retained=retained,
                package=10_000_000_000,
                throughput="10" if t <= 100_000 else "0",
                connected=t < 105_000,
            )
        )
    (at_105,) = _run(observations, [105_000])
    not_connected = ("UNAVAILABLE", "NOT_CONNECTED", None, None)
    _assert_row(
        at_105,
        summary=NORMAL,
        assessment="UNKNOWN",
        non_passed={
            "DOWNLOAD_STALLED": not_connected,
            "NETWORK_THROUGHPUT_LOW": not_connected,
            "PROGRESS_REPORTING_MISMATCH": not_connected,
            "COVERAGE": ("NO_MONITOR", "CONNECTION_LOST_WITHOUT_RULE", None, None),
        },
    )


def test_assessment_table_1_6_mbps():
    observations = []
    for index, t in enumerate(range(0, 151_000, 5_000)):
        observations.append(
            snap(
                index + 1,
                t,
                retained=int(t * 200),
                package=10_000_000_000,
                displayed="0",
                throughput="1.6",
            )
        )
    at_30, at_89, at_90 = _run(observations, [30_000, 89_000, 90_000])
    _assert_row(
        at_30,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={"NETWORK_THROUGHPUT_LOW": ("PENDING", "CONDITION_HOLDS", 0, 60_000)},
    )
    _assert_row(
        at_89,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={"NETWORK_THROUGHPUT_LOW": ("PENDING", "CONDITION_HOLDS", 59_000, 60_000)},
    )
    _assert_row(
        at_90,
        summary=ABNORMAL,
        assessment="ABNORMAL",
        non_passed={"NETWORK_THROUGHPUT_LOW": ("FAILED", "FINDING_OPEN", None, None)},
    )


def test_assessment_table_retries_before_during_and_after_a_gap():
    observations = []
    retries = 0
    sequence = 0
    for t in range(0, 711_000, 5_000):
        if t in (100_000, 105_000, 110_000, 115_000):
            retries += 1
        if t == 180_000:
            retries = 8
        if 120_000 <= t <= 175_000:
            continue
        sequence += 1
        observations.append(
            snap(
                sequence,
                t,
                retained=int(t * 1250),
                package=10_000_000_000,
                throughput="10",
                retries=retries,
            )
        )
    at_190, at_709, at_710 = _run(observations, [190_000, 709_000, 710_000])
    _assert_row(
        at_190,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={
            "EXCESSIVE_RETRIES": ("NOT_COMPLETED", "RETRIES_PARTLY_UNSEEN", None, None),
            "NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "WINDOW_FILLING", 10_000, 30_000),
        },
    )
    _assert_row(
        at_709,
        summary=NORMAL,
        assessment="OBSERVING",
        non_passed={"EXCESSIVE_RETRIES": ("NOT_COMPLETED", "RETRIES_PARTLY_UNSEEN", None, None)},
    )
    _assert_row(at_710, summary=NORMAL, assessment="NORMAL_SUPPORTED", non_passed={})


def test_assessment_rate_window_boundary_29999_and_30000_after_start_and_after_silence():
    # After the start of the download: the 30 s window is incomplete at 29,999 ms.
    rise = [
        snap(index + 1, t, retained=int(t * 1250), package=1_000_000_000, throughput="10")
        for index, t in enumerate(range(0, 30_001, 5_000))
    ]
    before, at, after = _run(rise, [29_999, 30_000, 30_001])
    assert _non_passed(before) == {
        "NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "WINDOW_FILLING", 29_999, 30_000)
    }
    assert before.assessment.value == "OBSERVING"
    assert _non_passed(at) == {} and at.assessment.value == "NORMAL_SUPPORTED"
    assert _non_passed(after) == {} and after.assessment.value == "NORMAL_SUPPORTED"

    # After a lost report (the engine knows the gap; the snapshot has no trace of it).
    lost = [
        snap(index + 1, t, retained=int(t * 1250), package=1_000_000_000, throughput="10")
        for index, t in enumerate(range(0, 236_000, 5_000))
        if t != 200_000
    ]
    before, at, after = _run(lost, [234_999, 235_000, 235_001])
    assert _non_passed(before) == {
        "NETWORK_THROUGHPUT_LOW": ("NOT_COMPLETED", "WINDOW_FILLING", 29_999, 30_000)
    }
    assert before.assessment.value == "OBSERVING"
    assert _non_passed(at) == {} and at.assessment.value == "NORMAL_SUPPORTED"
    assert _non_passed(after) == {} and after.assessment.value == "NORMAL_SUPPORTED"

    # Stall and display use the same complete-window boundary.
    flat = []
    for index, t in enumerate(range(0, 221_000, 5_000)):
        flat.append(
            snap(
                index + 1,
                t,
                retained=int(min(t, 100_000) * 1250),
                package=10_000_000_000,
                throughput="10" if t <= 100_000 else "0",
            )
        )
    just_before, at_stall = _run(flat, [219_999, 220_000])
    assert _non_passed(just_before)["DOWNLOAD_STALLED"] == (
        "PENDING",
        "CONDITION_HOLDS",
        119_999,
        120_000,
    )
    assert just_before.assessment.value == "OBSERVING"
    assert _non_passed(at_stall)["DOWNLOAD_STALLED"] == (
        "FAILED",
        "FINDING_OPEN",
        None,
        None,
    )
    assert at_stall.assessment.value == "ABNORMAL"

    display = _display_history()
    just_before, at_display = _run(display, [234_999, 235_000])
    assert _non_passed(just_before)["PROGRESS_REPORTING_MISMATCH"] == (
        "PENDING",
        "CONDITION_HOLDS",
        29_999,
        30_000,
    )
    assert just_before.assessment.value == "OBSERVING"
    assert _non_passed(at_display)["PROGRESS_REPORTING_MISMATCH"] == (
        "FAILED",
        "FINDING_OPEN",
        None,
        None,
    )
    assert at_display.assessment.value == "ABNORMAL"
