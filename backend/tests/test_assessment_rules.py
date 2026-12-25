"""assessment rules: decision table, positive support, consistency and restore."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from ota_sim.composition.headless import HeadlessRunner
from ota_sim.diagnostics.contracts import (
    RULES,
    Assessment,
    AssessmentBody,
    Check,
    DiagnosticResult,
    SummaryCode,
    aggregate,
)
from ota_sim.diagnostics.engine import DiagnosticEngine, evaluate
from ota_sim.diagnostics.policy import load_policy_v1, load_policy_v1_1
from ota_sim.observation.contracts import OtaStage
from ota_sim.simulation.config import Faults, TelemetrySuppression, TransferFreeze
from ota_sim.simulation.scenarios import CORE_CASES, core_config
from tests.helpers import snap

P10 = load_policy_v1()
P11 = load_policy_v1_1()


def _check(code, result, reason_code, *, stage=None, occurrence=None, window=None):
    required = None
    if window:
        required = {
            "DOWNLOAD_STALLED": 120_000,
            "NETWORK_THROUGHPUT_LOW": 60_000,
            "PROGRESS_REPORTING_MISMATCH": 30_000,
        }[code]
    return Check(
        code=code,
        result=result,
        reason_code=reason_code,
        reason=f"{code} {result}",
        window_start_sim_ms=0 if window else None,
        required_ms=required,
        occurrence_id=occurrence,
    )


def _pass(code):
    return _check(code, "PASSED", "CONDITION_FALSE")


def _fail(code, occurrence):
    return _check(code, "FAILED", "FINDING_OPEN", occurrence=occurrence)


def _ua(code, why):
    return _check(code, "UNAVAILABLE", why)


def _na(code):
    return _check(code, "NOT_APPLICABLE", "RUN_ENDED")


def test_assessment_aggregate_decision_table_first_line_that_fits():
    passed = tuple(_pass(code) for code in RULES)
    assert aggregate(passed, False) is Assessment.NORMAL_SUPPORTED  # line 6
    failed_final = (
        *[_na(code) for code in RULES],
        _check("FINAL_REPORT", "FAILED", "REPORTED_FAILED"),
    )
    assert aggregate(failed_final, False) is Assessment.ABNORMAL  # line 1
    # Line 2 wins even when another line would also fit (invalid combination, only precedence).
    stale = (
        _fail("TELEMETRY_STALE", "occ-stale"),
        _pass("EXCESSIVE_RETRIES"),
        _fail("DOWNLOAD_STALLED", "occ-stall"),
        _pass("NETWORK_THROUGHPUT_LOW"),
        _pass("PROGRESS_REPORTING_MISMATCH"),
    )
    assert aggregate(stale, False) is Assessment.UNKNOWN
    broken = tuple(_ua(code, "NO_REPORT_YET") for code in RULES)
    assert aggregate(broken, False) is Assessment.UNKNOWN  # line 2, no report
    open_stall = (
        _pass("TELEMETRY_STALE"),
        _pass("EXCESSIVE_RETRIES"),
        _fail("DOWNLOAD_STALLED", "occ"),
        _pass("NETWORK_THROUGHPUT_LOW"),
        _pass("PROGRESS_REPORTING_MISMATCH"),
    )
    assert aggregate(open_stall, False) is Assessment.ABNORMAL  # line 3
    open_rate = (
        _pass("TELEMETRY_STALE"),
        _pass("EXCESSIVE_RETRIES"),
        _pass("DOWNLOAD_STALLED"),
        _fail("NETWORK_THROUGHPUT_LOW", "occ"),
        _pass("PROGRESS_REPORTING_MISMATCH"),
    )
    assert aggregate(open_rate, False) is Assessment.ABNORMAL
    unavailable = (
        _pass("TELEMETRY_STALE"),
        _pass("EXCESSIVE_RETRIES"),
        _ua("DOWNLOAD_STALLED", "NOT_CONNECTED"),
        _ua("NETWORK_THROUGHPUT_LOW", "NOT_CONNECTED"),
        _ua("PROGRESS_REPORTING_MISMATCH", "NOT_CONNECTED"),
    )
    assert aggregate(unavailable, False) is Assessment.UNKNOWN  # line 4
    coverage = (*passed, _check("COVERAGE", "NO_MONITOR", "STAGE_WITHOUT_RULE"))
    assert aggregate(coverage, False) is Assessment.UNKNOWN  # line 4, COVERAGE
    final_passed = (
        *[_na(code) for code in RULES],
        _check("FINAL_REPORT", "PASSED", "REPORTED_COMPLETED"),
    )
    assert aggregate(final_passed, False) is Assessment.NORMAL_SUPPORTED  # line 6, final
    assert aggregate(final_passed, True) is Assessment.UNKNOWN  # line 4, suspended
    pending = (
        _pass("TELEMETRY_STALE"),
        _pass("EXCESSIVE_RETRIES"),
        _check("DOWNLOAD_STALLED", "PENDING", "CONDITION_HOLDS", window=True),
        _pass("NETWORK_THROUGHPUT_LOW"),
        _pass("PROGRESS_REPORTING_MISMATCH"),
    )
    assert aggregate(pending, False) is Assessment.OBSERVING  # line 5
    assert aggregate(passed, True) is Assessment.OBSERVING  # line 5, suspended only
    not_completed = (
        _pass("TELEMETRY_STALE"),
        _check("EXCESSIVE_RETRIES", "NOT_COMPLETED", "RETRIES_PARTLY_UNSEEN"),
        _pass("DOWNLOAD_STALLED"),
        _pass("NETWORK_THROUGHPUT_LOW"),
        _pass("PROGRESS_REPORTING_MISMATCH"),
    )
    assert aggregate(not_completed, False) is Assessment.OBSERVING  # line 5 before line 6
    cancelled = (
        *[_na(code) for code in RULES],
        _check("FINAL_REPORT", "UNAVAILABLE", "REPORTED_CANCELLED"),
    )
    assert aggregate(cancelled, False) is Assessment.UNKNOWN  # line 4
    all_na = tuple(_na(code) for code in RULES)
    assert aggregate(all_na, False) is Assessment.UNKNOWN  # line 7


def _rise_until_30():
    return [
        snap(index + 1, t, retained=int(t * 1250), package=1_000_000_000, throughput="10")
        for index, t in enumerate(range(0, 30_001, 5_000))
    ]


def test_assessment_normal_supported_never_comes_from_empty_or_missing_evidence():
    """Rule 1: positive support is required; silence and missing data never mean normal."""

    histories = {
        "no_report": ([], 14_000),
        "stale_no_report": ([], 15_000),
        "uploading_25s": (_rise_until_30(), 25_000),
        "stale_after_report": ([snap(1, 0, retained=0, displayed=0)], 15_000),
    }
    for name, (history, now) in histories.items():
        result = evaluate(history, P11, now)
        assert result.assessment is not Assessment.NORMAL_SUPPORTED, name

    # A current, connected download where only telemetry and retries pass is not normal.
    verifying = [
        snap(
            index + 1,
            t,
            retained=int(min(t, 100_000) * 1250),
            package=10_000_000_000,
            stage=OtaStage.DOWNLOADING if t < 100_000 else OtaStage.VERIFYING,
            throughput="10" if t <= 100_000 else "0",
        )
        for index, t in enumerate(range(0, 106_000, 5_000))
    ]
    assert evaluate(verifying, P11, 100_000).assessment is Assessment.UNKNOWN
    not_connected = [
        snap(
            index + 1,
            t,
            retained=int(min(t, 100_000) * 1250),
            package=10_000_000_000,
            connected=t < 105_000,
            throughput="10" if t <= 100_000 else "0",
        )
        for index, t in enumerate(range(0, 106_000, 5_000))
    ]
    assert evaluate(not_connected, P11, 105_000).assessment is Assessment.UNKNOWN

    # All three download checks PASSED is positive; a missing window is not.
    assert evaluate(_rise_until_30(), P11, 30_000).assessment is Assessment.NORMAL_SUPPORTED


def test_assessment_summary_and_assessment_never_contradict():
    """Rule 4: the two published fields stay compatible in both directions."""

    scenarios = [
        evaluate(_rise_until_30(), P11, 25_000),
        evaluate(_rise_until_30(), P11, 30_000),
        evaluate([], P11, 15_000),
        evaluate([snap(1, 0, retained=0, displayed=0)], P11, 15_000),
    ]
    for case in CORE_CASES:
        scenarios.append(HeadlessRunner(core_config(case), policy=P11).run().diagnostics)

    for result in scenarios:
        summary, assessment = result.summary.value, result.assessment.value
        if summary == "CONFIRMED_FAILURE" or summary == "ABNORMAL_OBSERVATION":
            assert assessment == "ABNORMAL"
        elif summary == "INSUFFICIENT_EVIDENCE":
            assert assessment in {"UNKNOWN", "OBSERVING"}
        elif summary == "NORMAL_OPERATION":
            assert assessment != "ABNORMAL"
        else:  # pragma: no cover - SummaryCode is a closed set
            raise AssertionError(summary)
        # The grade follows the summary exactly (published model rule).
        if summary == "INSUFFICIENT_EVIDENCE":
            assert result.summary_evidence_grade.value == "INSUFFICIENT"
        elif summary in {"CONFIRMED_FAILURE", "NORMAL_OPERATION"}:
            assert result.summary_evidence_grade.value == "STRONG"
        # The published result also accepts its AssessmentBody projection.
        body = result.to_assessment_body()
        assert isinstance(body, AssessmentBody)
        assert AssessmentBody.model_validate(body.model_dump(mode="json")) == body
        assert body.checks == result.checks
        assert body.suspended == result.suspended


def test_assessment_equal_delivered_reports_give_equal_assessment_whatever_simulator_hides():
    """Rule 3: hidden causes never leak into the assessment answer."""

    suppressed = Faults(telemetry_suppression=TelemetrySuppression(after_download_ms=300_000))
    complete_config = core_config("healthy").model_copy(update={"faults": suppressed})
    fail_config = core_config("actual_stall").model_copy(
        update={
            "faults": Faults(
                telemetry_suppression=TelemetrySuppression(after_download_ms=300_000),
                transfer_freeze=TransferFreeze(at_download_ms=400_000, timeout_ms=300_000),
            )
        }
    )
    complete = HeadlessRunner(complete_config, policy=P11).run()
    fail = HeadlessRunner(fail_config, policy=P11).run()
    assert complete.final_state.stage is OtaStage.COMPLETED
    assert fail.final_state.stage is OtaStage.FAILED
    assert [obs.model_dump() for obs in complete.observations] == [
        obs.model_dump() for obs in fail.observations
    ]
    # Up to the hidden difference the delivered reports are identical.
    equal_complete = evaluate(complete.observations, P11, 300_000)
    equal_fail = evaluate(fail.observations, P11, 300_000)
    assert equal_complete.model_dump(mode="json") == equal_fail.model_dump(mode="json")
    assert equal_complete.assessment.value == "NORMAL_SUPPORTED"
    assert not equal_complete.findings
    # After the reports stop, both sides still say only what the reports can say.
    later_complete = evaluate(complete.observations, P11, 700_000)
    later_fail = evaluate(fail.observations, P11, 700_000)
    assert later_complete.model_dump(mode="json") == later_fail.model_dump(mode="json")
    assert later_complete.assessment.value == "UNKNOWN"
    assert later_complete.findings[0].code == "TELEMETRY_STALE"
    assert later_complete.findings[0].status.value == "OPEN"


def test_assessment_assessment_uses_only_reports_delivered_by_the_evaluation_time():
    """Rule 7: the answer at t never sees a report delivered later."""

    flat = []
    for index, t in enumerate(range(0, 226_000, 5_000)):
        retained = int(min(t, 100_000) * 1250)
        if t == 220_000:
            retained += 6_250_000
        flat.append(
            snap(
                index + 1,
                t,
                retained=retained,
                package=10_000_000_000,
                throughput="10" if t <= 100_000 or t == 220_000 else "0",
            )
        )
    full = evaluate(flat, P11, 219_000)  # includes the future 220 s report in the input list
    delivered = evaluate([obs for obs in flat if obs.delivered_sim_ms <= 219_000], P11, 219_000)
    assert full.model_dump(mode="json") == delivered.model_dump(mode="json")
    assert full.assessment.value == "OBSERVING"
    by_code = {check.code: check for check in full.checks}
    assert by_code["DOWNLOAD_STALLED"].result == "PENDING"
    assert by_code["NETWORK_THROUGHPUT_LOW"].result == "NOT_COMPLETED"


def test_assessment_result_projection_is_pure_and_read_only():
    observations = _rise_until_30()
    engine = DiagnosticEngine(P11)
    result = engine.evaluate(observations, 25_000)
    before = engine.export_memory()
    again = engine._result(25_000)
    assert again == result
    assert engine.export_memory() == before
    assert isinstance(result, DiagnosticResult)
    assert result.assessment is Assessment.OBSERVING
    with pytest.raises(ValidationError):
        result.assessment = Assessment.ABNORMAL  # type: ignore[misc]
    with pytest.raises(ValidationError):
        result.checks[0].result = "FAILED"  # type: ignore[misc]


@pytest.mark.parametrize("case", CORE_CASES)
def test_assessment_answer_after_restore_equals_uninterrupted_at_every_report(case: str):
    """Rule 6: restore from rule memory must not change the published answer."""

    run = HeadlessRunner(core_config(case)).run()
    observations = list(run.observations)
    report_times = sorted({obs.delivered_sim_ms for obs in observations})
    engine = DiagnosticEngine(P11)
    for now in report_times:
        uninterrupted = engine.evaluate(observations, now)
        memory = engine.export_memory()
        accepted = [obs for obs in observations if obs.delivered_sim_ms <= now]
        restored = DiagnosticEngine.restore(
            P11,
            memory,
            reports=accepted,
            findings=uninterrupted.findings,
            events=uninterrupted.events,
        )
        replayed = restored.evaluate(observations, now)
        assert replayed.model_dump(mode="json") == uninterrupted.model_dump(mode="json"), now
        assert replayed.suspended == uninterrupted.suspended


def _slow_pattern_history(until_ms: int) -> list:
    """1,000 bytes every second report: a long none/gaps rate pattern."""

    retained = 0
    observations = []
    for index, t in enumerate(range(0, until_ms + 1, 5_000)):
        if index and index % 2 == 0:
            retained += 1_000
        observations.append(
            snap(
                index + 1,
                t,
                retained=retained,
                package=10_000_000_000,
                displayed="0",
                throughput="1",
            )
        )
    return observations


def _brute_pattern_start(engine: DiagnosticEngine, run) -> int | None:
    if len(run) < 2 or engine._rate_state(run) not in ("none", "gaps"):
        return None
    index = len(run)
    while index > 1 and engine._rate_state(run[:index]) in ("none", "gaps"):
        index -= 1
    return run[index].delivered_sim_ms


def test_assessment_remembers_the_low_pattern_start_and_restores_it(monkeypatch):
    """The start of a long rate pattern is remembered, not read again each second."""

    observations = _slow_pattern_history(4_800_000)
    calls = {"n": 0}
    original = DiagnosticEngine._compute_low_pattern_start

    def counted(self, run):
        calls["n"] += 1
        return original(self, run)

    monkeypatch.setattr(DiagnosticEngine, "_compute_low_pattern_start", counted)
    engine = DiagnosticEngine(P11)
    first = engine.evaluate(observations, 3_000_000)
    assert calls["n"] == 1
    run = engine._download_run(connected_required=True)
    expected = _brute_pattern_start(engine, run)
    assert engine._low_pattern_start_sim_ms == expected is not None
    memory = engine.export_memory()
    assert memory.memory_version == 2
    assert memory.low_pattern_start_sim_ms == expected

    # Restoring the checkpoint in the middle of the pattern does not recalculate
    # it and the next seconds are exactly those of an uninterrupted evaluation.
    restored = DiagnosticEngine.restore(P11, memory, observations, first.findings, first.events)
    assert restored._low_pattern_start_sim_ms == expected
    second = restored.evaluate(observations, 4_800_000)
    assert calls["n"] == 1
    assert second.model_dump(mode="json") == evaluate(observations, P11, 4_800_000).model_dump(
        mode="json"
    )
    assert restored._low_pattern_start_sim_ms == expected

    # A version 1 checkpoint had no remembered start: rebuild it once from the
    # stored reports, never from the newest policy or a guess.
    old_dump = memory.model_dump(mode="json")
    old_dump["memory_version"] = 1
    old_dump.pop("low_pattern_start_sim_ms")
    old = DiagnosticEngine.restore(P11, old_dump, observations, first.findings, first.events)
    assert old._low_pattern_start_sim_ms == expected
    after = old.evaluate(observations, 4_800_000)
    assert after.model_dump(mode="json") == second.model_dump(mode="json")


def test_assessment_low_pattern_start_clears_and_restarts_with_the_pattern():
    """A gap ends the pattern; a later slow run gets its own start."""

    observations = _slow_pattern_history(2_000_000)
    # A long silence, then the slow reports resume from 2,600,000 ms.
    for index, t in enumerate(range(2_605_000, 3_600_001, 5_000), start=len(observations)):
        observations.append(
            snap(
                index + 1,
                t,
                retained=10_000 + (index % 2) * 1_000,
                package=10_000_000_000,
                displayed="0",
                throughput="1",
            )
        )
    engine = DiagnosticEngine(P11)
    at_end = engine.evaluate(observations, 3_600_000)
    run = engine._download_run(connected_required=True)
    expected = _brute_pattern_start(engine, run)
    assert expected == 2_635_000
    assert engine._low_pattern_start_sim_ms == expected
    assert at_end.assessment is Assessment.UNKNOWN
    assert [c.code for c in at_end.checks][:5] == list(RULES)


def _verification_failure_history(failure_code: str) -> list:
    observations = []
    for index, t in enumerate(range(0, 60_001, 5_000)):
        observations.append(
            snap(
                index + 1,
                t,
                stage=OtaStage.DOWNLOADING,
                retained=min(t * 1_000, 60_000_000),
                package=100_000_000,
                displayed="1",
                throughput="10",
            )
        )
    observations.append(
        snap(
            len(observations) + 1,
            65_000,
            stage=OtaStage.FAILED,
            failure_code=failure_code,
            terminal=True,
            retained=60_000_000,
            package=100_000_000,
            displayed="60",
            throughput="10",
        )
    )
    return observations


def test_assessment_verification_failed_is_opened_only_by_a_delivered_failed_final_report():
    """The new critical rule exists only in 1.1.0 and only for that failed report."""

    observations = _verification_failure_history("VERIFICATION_FAILED")
    new = evaluate(observations, P11, 66_000)
    finding = new.finding("VERIFICATION_FAILED")
    assert finding is not None
    assert finding.severity.value == "CRITICAL"
    assert finding.classification.value == "OBSERVED_SYMPTOM"
    assert finding.evidence_grade.value == "STRONG"
    assert finding.status.value == "OPEN"
    assert finding.policy_version == "1.1.0"
    assert finding.detected_sim_ms == finding.first_seen_sim_ms == 65_000
    assert [h.phase.value for h in finding.evidence_history] == ["FINDING_OPENED"]
    final = new.checks[-1]
    assert (final.code, final.result, final.reason_code) == (
        "FINAL_REPORT",
        "FAILED",
        "REPORTED_FAILED",
    )
    assert final.occurrence_id == finding.occurrence_id
    assert new.assessment is Assessment.ABNORMAL
    assert new.summary is SummaryCode.CONFIRMED_FAILURE

    old = evaluate(observations, P10, 66_000)
    assert old.finding("VERIFICATION_FAILED") is None
    assert old.checks[-1].occurrence_id is None
    assert old.assessment is Assessment.ABNORMAL

    other = evaluate(_verification_failure_history("TRANSFER_TIMEOUT"), P11, 66_000)
    assert other.finding("VERIFICATION_FAILED") is None
    assert other.checks[-1].occurrence_id is None
    assert other.assessment is Assessment.ABNORMAL
