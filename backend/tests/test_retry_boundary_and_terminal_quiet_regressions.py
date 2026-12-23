"""Behavioral regressions for retry-gap boundaries and terminal quiet periods."""

from __future__ import annotations

from decimal import Decimal

from ota_sim.composition.headless import HeadlessRunner
from ota_sim.diagnostics.contracts import DiagnosticEventType, DiagnosticResult
from ota_sim.diagnostics.engine import evaluate
from ota_sim.diagnostics.policy import load_policy_v1
from ota_sim.observation.contracts import ObservedSnapshot, OtaStage
from ota_sim.simulation.config import DisplayFreeze, Faults, SimulationConfig
from tests.helpers import snap

POLICY = load_policy_v1()


def _history(rows: list[tuple[int, int, int, OtaStage]]) -> list[ObservedSnapshot]:
    """Build one report per row; bytes rise 1.25 MB/s and every report is a heartbeat."""
    return [
        snap(
            index + 1,
            source_seconds * 1000,
            retained=10**8 + source_seconds * 1_250_000,
            package=2 * 10**10,
            throughput="10",
            retries=retries,
            delivered_sim_ms=delivered_seconds * 1000,
            heartbeat=True,
            stage=stage,
        )
        for index, (source_seconds, retries, delivered_seconds, stage) in enumerate(rows)
    ]


def _heartbeats(start: int, stop: int, retries: int = 0) -> list[tuple[int, int, int, OtaStage]]:
    return [
        (seconds, retries, seconds, OtaStage.DOWNLOADING) for seconds in range(start, stop + 1, 5)
    ]


def _excessive_retry_events(result: DiagnosticResult) -> list[tuple[int, DiagnosticEventType]]:
    return [
        (event.sim_ms, event.event_type)
        for event in result.events
        if event.code == "EXCESSIVE_RETRIES"
    ]


def test_exactly_fifteen_second_source_jump_counts_retry_increment() -> None:
    observations = _history(_heartbeats(0, 30) + _heartbeats(45, 80, retries=6))
    result = evaluate(observations, POLICY, 80_000)
    assert _excessive_retry_events(result) == [(45_000, DiagnosticEventType.FINDING_OPENED)]


def test_first_report_after_stale_window_opens_does_not_count_retry_increment() -> None:
    rows = [
        *_heartbeats(0, 30),
        (40, 6, 47, OtaStage.DOWNLOADING),
        (45, 6, 48, OtaStage.DOWNLOADING),
        *_heartbeats(50, 100, retries=6),
    ]
    result = evaluate(_history(rows), POLICY, 100_000)
    assert _excessive_retry_events(result) == []


def test_retry_limit_compares_source_times_not_delivery_times() -> None:
    rows = [
        *_heartbeats(0, 60),
        (200, 0, 214, OtaStage.DOWNLOADING),
        *_heartbeats(216, 300, retries=6),
    ]
    result = evaluate(_history(rows), POLICY, 300_000)
    assert _excessive_retry_events(result) == []


def test_completed_report_does_not_finish_excessive_retries_quiet_period() -> None:
    rows = [
        (seconds, min(seconds // 10, 6), seconds, OtaStage.DOWNLOADING)
        for seconds in range(0, 656, 5)
    ] + [(660, 6, 660, OtaStage.COMPLETED)]
    result = evaluate(_history(rows), POLICY, 660_000)
    assert _excessive_retry_events(result) == [(60_000, DiagnosticEventType.FINDING_OPENED)]


def test_slow_mismatch_evidence_reports_continuing_progress_as_bytes_rise() -> None:
    result = HeadlessRunner(
        SimulationConfig(
            package_size_bytes=10_000,
            bandwidth_mbps=Decimal("0.0002"),
            faults=Faults(
                display_freeze=DisplayFreeze(
                    at_download_ms=100_000,
                    until_download_ms=300_000,
                    frozen_pct=25,
                )
            ),
        )
    ).run()
    mismatch = next(
        event for event in result.diagnostics.events if event.code == "PROGRESS_REPORTING_MISMATCH"
    )
    assert mismatch.sim_ms == 215_000
    assert mismatch.event_type is DiagnosticEventType.FINDING_OPENED
    assert mismatch.evidence.compared_values["continuing_progress"] is True
