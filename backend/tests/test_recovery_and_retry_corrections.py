"""Recovery evidence windows, retry suspension counts and evaluation-error safety."""

from __future__ import annotations

from collections.abc import Sequence
from decimal import Decimal

import pytest

from ota_sim.diagnostics.contracts import DiagnosticResult
from ota_sim.diagnostics.engine import DiagnosticEngine, evaluate, normalize_result
from ota_sim.diagnostics.policy import load_policy_v1
from ota_sim.observation.contracts import ObservedSnapshot, OtaStage
from tests.helpers import snap

POLICY = load_policy_v1()
RETRIES = "EXCESSIVE_RETRIES"
MISMATCH = "PROGRESS_REPORTING_MISMATCH"
STALL = "DOWNLOAD_STALLED"
LOW = "NETWORK_THROUGHPUT_LOW"
SIX_RETRIES = (5, 10, 15, 20, 25, 30)
REOPENED_RETRIES = (*SIX_RETRIES, 635, 640, 640, 645, 650, 655)


def _events(result: DiagnosticResult, code: str) -> list[tuple[str, int]]:
    return [
        (event.event_type.value.removeprefix("FINDING_"), event.sim_ms // 1000)
        for event in result.events
        if event.code == code
    ]


def _first_and_detected(result: DiagnosticResult, code: str) -> tuple[int, int]:
    finding = result.finding(code)
    assert finding is not None
    return finding.first_seen_sim_ms // 1000, finding.detected_sim_ms // 1000


def _retry_history(end_s: int, retry_times: Sequence[int]) -> list[ObservedSnapshot]:
    return [
        snap(
            index + 1,
            t * 1000,
            retained=100_000_000 + t * 1_250_000,
            package=20_000_000_000,
            retries=sum(retry <= t for retry in retry_times),
        )
        for index, t in enumerate(range(0, end_s + 1, 5))
    ]


def _mismatch_history(end_s: int = 120) -> list[ObservedSnapshot]:
    observations = []
    for index, t in enumerate(range(0, end_s + 1, 5)):
        retained = 500_000_000 + index * 1_000_000
        if t == 0:
            gap = Decimal(0)
        elif 40 <= t < 60:
            gap = Decimal(2)
        else:
            gap = Decimal("10.1")
        observations.append(
            snap(
                index + 1,
                t * 1000,
                retained=retained,
                displayed=Decimal(retained) * Decimal(100) / Decimal(1_000_000_000) - gap,
            )
        )
    return observations


def _stall_history(end_s: int = 300) -> list[ObservedSnapshot]:
    return [
        snap(
            index + 1,
            t * 1000,
            retained=500_000_000 + (t >= 125) * 1_000_000 + (t >= 130) * 1_000_000,
            displayed=50,
            throughput="0",
        )
        for index, t in enumerate(range(0, end_s + 1, 5))
    ]


def _low_recovery_history(end_s: int = 400) -> list[ObservedSnapshot]:
    observations = []
    total = 0
    for index, t in enumerate(range(0, end_s + 1, 5)):
        rate = Decimal("1") if t < 120 or t >= 170 else Decimal("4")
        if index:
            total += int(rate * Decimal(625_000))
        observations.append(
            snap(
                index + 1,
                t * 1000,
                retained=total,
                package=10_000_000_000,
                displayed=0,
                throughput=rate,
            )
        )
    return observations


def test_retries_during_cooldown_are_kept_and_reopen_at_recovery_plus_30s():
    history = _retry_history(700, REOPENED_RETRIES)
    settled = [("OPENED", 30), ("RECOVERED", 630)]
    assert _events(evaluate(history, POLICY, 659_000), RETRIES) == settled
    reopened = [*settled, ("OPENED", 660)]
    assert _events(evaluate(history, POLICY, 660_000), RETRIES) == reopened
    assert _events(evaluate(history, POLICY, 661_000), RETRIES) == reopened


def test_reopened_retry_finding_starts_at_sixth_retry_and_detects_at_cooldown_end():
    history = _retry_history(700, REOPENED_RETRIES)
    assert _first_and_detected(evaluate(history, POLICY, 661_000), RETRIES) == (655, 660)


def test_reopened_retry_first_seen_stays_at_sixth_retry_with_extra_retries_in_cooldown():
    history = _retry_history(700, [*SIX_RETRIES, 635, 640, 640, 645, 645, 650, 655])
    result = evaluate(history, POLICY, 660_000)
    assert _events(result, RETRIES) == [
        ("OPENED", 30),
        ("RECOVERED", 630),
        ("OPENED", 660),
    ]
    assert _first_and_detected(result, RETRIES) == (650, 660)


def test_reopened_retry_finding_waits_for_sixth_retry_after_cooldown():
    history = _retry_history(700, [*SIX_RETRIES, 635, 640, 645, 650, 655, 665])
    assert _events(evaluate(history, POLICY, 660_000), RETRIES) == [
        ("OPENED", 30),
        ("RECOVERED", 630),
    ]
    assert _events(evaluate(history, POLICY, 700_000), RETRIES) == [
        ("OPENED", 30),
        ("RECOVERED", 630),
        ("OPENED", 665),
    ]


def test_five_retries_after_recovery_do_not_open_a_new_occurrence():
    history = _retry_history(1200, [*SIX_RETRIES, 635, 640, 645, 650, 655])
    assert _events(evaluate(history, POLICY, 1_200_000), RETRIES) == [
        ("OPENED", 30),
        ("RECOVERED", 630),
    ]


def test_mismatch_reopens_only_with_full_evidence_counted_from_recovery():
    history = _mismatch_history()
    first = [("OPENED", 35), ("RECOVERED", 55)]
    assert _events(evaluate(history, POLICY, 89_000), MISMATCH) == first
    assert _events(evaluate(history, POLICY, 90_000), MISMATCH) == [*first, ("OPENED", 90)]


def test_reopened_mismatch_first_seen_is_post_recovery_evidence_start():
    assert _first_and_detected(evaluate(_mismatch_history(), POLICY, 90_000), MISMATCH) == (
        60,
        90,
    )


def test_short_mismatch_sustain_opens_at_cooldown_end_after_evidence_is_complete():
    fast = POLICY.model_copy(update={"progress_mismatch_sustained_ms": 10_000})
    history = _mismatch_history()
    first = [("OPENED", 15), ("RECOVERED", 55)]
    assert _events(evaluate(history, fast, 84_000), MISMATCH) == first
    assert _events(evaluate(history, fast, 85_000), MISMATCH) == [*first, ("OPENED", 85)]


def test_stall_reopen_counts_unchanged_bytes_from_recovery():
    history = _stall_history()
    first = [("OPENED", 120), ("RECOVERED", 130)]
    assert _events(evaluate(history, POLICY, 249_000), STALL) == first
    assert _events(evaluate(history, POLICY, 250_000), STALL) == [*first, ("OPENED", 250)]


def test_low_throughput_reopen_needs_complete_window_counted_from_recovery():
    history = _low_recovery_history()
    assert _events(evaluate(history, POLICY, 164_000), LOW) == [("OPENED", 90)]
    first = [("OPENED", 90), ("RECOVERED", 165)]
    assert _events(evaluate(history, POLICY, 165_000), LOW) == first
    assert _events(evaluate(history, POLICY, 254_000), LOW) == first
    reopened = evaluate(history, POLICY, 255_000)
    assert _events(reopened, LOW) == [*first, ("OPENED", 255)]
    finding = reopened.finding(LOW)
    assert finding is not None
    assert finding.first_seen_sim_ms == 195_000
    assert finding.detected_sim_ms == 255_000


def test_suspended_retry_finding_reports_window_count_at_suspension():
    result = evaluate(_retry_history(605, SIX_RETRIES), POLICY, 620_000)
    suspended = [event for event in result.events if event.code == RETRIES][-1]
    finding = result.finding(RETRIES)
    assert finding is not None
    # The count is that of the suspension; the named reports, and how many there were, are
    # those of the last support.
    expected = {"retries_in_window": 2, "window_ms": 600_000, "threshold_gt": 5} | {
        "reports_in_window": 121,
        "first_report_sim_ms": 0,
        "last_report_sim_ms": 600_000,
    }
    assert suspended.event_type.value == "FINDING_SUSPENDED"
    assert suspended.sim_ms == 620_000
    assert suspended.evidence.compared_values == expected
    assert finding.compared_values == expected
    assert finding.last_seen_sim_ms == 604_000


def test_completed_after_stale_silence_counts_as_one_fresh_valid_sample():
    observations = [
        snap(index + 1, t * 1000, retained=500_000_000, displayed=50)
        for index, t in enumerate(range(0, 21, 5))
    ]
    observations.append(
        snap(6, 60_000, stage=OtaStage.COMPLETED, retained=1_000_000_000, displayed=100)
    )
    result = evaluate(observations, POLICY, 60_000)
    stale = result.finding("TELEMETRY_STALE")
    assert stale is not None
    assert stale.status.value == "RESOLVED"
    assert result.summary.value == "NORMAL_OPERATION"
    assert result.fresh_valid_samples == 1


def test_engine_refuses_further_evaluation_after_unexpected_rule_error():
    observations = _retry_history(60, SIX_RETRIES)
    observations[7] = observations[7].model_copy(update={"delivered_sim_ms": 40_000})
    expected = normalize_result(evaluate(observations, POLICY, 60_000))

    engine = DiagnosticEngine(POLICY)
    engine.evaluate(observations, 39_000)

    def explode(*args, **kwargs):
        raise RuntimeError("injected")

    real = engine._eval_mismatch
    engine._eval_mismatch = explode
    with pytest.raises(RuntimeError, match="unusable"):
        engine.evaluate(observations, 40_000)
    engine._eval_mismatch = real

    with pytest.raises(RuntimeError, match="unusable"):
        engine.evaluate(observations, 60_000)
    with pytest.raises(RuntimeError, match="unusable"):
        engine.evaluate(observations, 61_000)

    assert normalize_result(evaluate(observations, POLICY, 60_000)) == expected


def test_argument_errors_do_not_poison_the_engine():
    observations = _retry_history(60, SIX_RETRIES)
    engine = DiagnosticEngine(POLICY)
    engine.evaluate(observations, 30_000)
    with pytest.raises(ValueError, match="backwards"):
        engine.evaluate(observations, 29_000)
    with pytest.raises(ValueError, match="non-negative"):
        engine.evaluate(observations, -1)
    with pytest.raises(TypeError, match="integer"):
        engine.evaluate(observations, "30000")  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="ObservedSnapshot"):
        engine.evaluate(
            [*observations[:2], {"not": "an observation"}],
            35_000,  # type: ignore[list-item]
        )
    assert normalize_result(engine.evaluate(observations, 35_000)) == normalize_result(
        evaluate(observations, POLICY, 35_000)
    )
