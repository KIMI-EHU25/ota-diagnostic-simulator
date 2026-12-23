"""Regressions for retry freshness, LOW recovery, terminal retries and timing."""

from __future__ import annotations

from decimal import Decimal

from ota_sim.composition.headless import HeadlessRunner
from ota_sim.diagnostics.contracts import FindingStatus
from ota_sim.diagnostics.engine import DiagnosticEngine, evaluate
from ota_sim.diagnostics.policy import load_policy_v1
from ota_sim.observation.contracts import OtaStage, ReportableFailureCode
from ota_sim.simulation.config import DisplayFreeze, Faults, SimulationConfig
from tests.helpers import snap

POLICY = load_policy_v1()
PACKAGE = 10_000_000_000
B = 500_000_000


def _pct(retained: int, package: int = PACKAGE) -> Decimal:
    return Decimal(retained) * Decimal(100) / Decimal(package)


def _retained(seconds: int) -> int:
    return B + seconds * 1_250_000


def _history(rows: list[dict], *, package: int = PACKAGE) -> list:
    ordered = sorted(rows, key=lambda row: (row["source"], row.get("delivered", row["source"])))
    observations = []
    for index, row in enumerate(ordered):
        retained = row["retained"]
        displayed = _pct(retained, package) - Decimal(row.get("gap", 0))
        observations.append(
            snap(
                index + 1,
                int(row["source"] * 1000),
                stage=row.get("stage", OtaStage.DOWNLOADING),
                retained=retained,
                package=package,
                displayed=max(Decimal(0), displayed),
                throughput=row.get("throughput", "10"),
                connected=row.get("connected", True),
                retries=row.get("retries", 0),
                delivered_sim_ms=int(row.get("delivered", row["source"]) * 1000),
                heartbeat=row.get("heartbeat", row["source"] % 5 == 0),
                failure_code=row.get("failure_code"),
            )
        )
    return observations


def _events(result) -> list[tuple[int, str, str]]:
    return [
        (event.sim_ms // 1000, event.code, event.event_type.value.replace("FINDING_", ""))
        for event in result.events
    ]


# ---------------------------------------------------- retry freshness, windows and recovery anchors


def test_retry_increment_after_second_silence_is_unknown_and_does_not_open():
    retry_times = [400, 800, 1200, 1600, 2000, 2400]
    sources = [*range(0, 61, 5), 200, *range(2500, 2601, 5)]
    observations = _history(
        [
            {
                "source": source,
                "retained": _retained(source),
                "retries": sum(1 for retry in retry_times if retry <= source),
            }
            for source in sources
        ]
    )
    assert evaluate(observations, POLICY, 2_600_000).finding("EXCESSIVE_RETRIES") is None


def test_retry_increment_after_short_silence_opens_excessive_retries_at_215():
    retry_times = [201, 203, 205, 207, 208, 209]
    sources = [*range(0, 61, 5), 200, *range(210, 301, 5)]
    observations = _history(
        [
            {
                "source": source,
                "retained": _retained(source),
                "retries": sum(1 for retry in retry_times if retry <= source),
            }
            for source in sources
        ]
    )
    assert evaluate(observations, POLICY, 214_000).finding("EXCESSIVE_RETRIES") is None
    result = evaluate(observations, POLICY, 215_000)
    finding = result.finding("EXCESSIVE_RETRIES")
    assert finding is not None
    assert finding.status is FindingStatus.OPEN
    assert finding.detected_sim_ms == 215_000


def test_retry_from_before_first_recovery_heartbeat_is_not_fresh():
    rows = [
        {"source": source, "retained": _retained(source), "retries": 0}
        for source in range(0, 36, 5)
    ]
    rows.append(
        {
            "source": 49,
            "delivered": 50,
            "retained": _retained(49),
            "retries": 6,
            "heartbeat": False,
        }
    )
    rows.append({"source": 50, "delivered": 51, "retained": _retained(50), "retries": 6})
    rows.extend(
        {"source": source, "retained": _retained(source), "retries": 6}
        for source in range(55, 301, 5)
    )
    observations = _history(rows)
    assert evaluate(observations, POLICY, 300_000).finding("EXCESSIVE_RETRIES") is None


def test_ten_second_latency_retry_stays_suspended_after_recovery_by_200():
    rows = [
        {
            "source": source,
            "delivered": source + 10,
            "retained": _retained(source),
            "retries": 0 if source < 60 else 6,
        }
        for source in range(0, 201, 5)
        if source != 65
    ]
    result = evaluate(_history(rows), POLICY, 200_000)
    assert [
        (event.sim_ms, event.event_type.value.replace("FINDING_", ""))
        for event in result.events
        if event.code == "EXCESSIVE_RETRIES"
    ] == [
        (70_000, "OPENED"),
        (75_000, "SUSPENDED"),
    ]
    assert result.finding("EXCESSIVE_RETRIES").status is FindingStatus.SUSPENDED


def test_four_second_latency_retry_quiet_anchor_is_first_recovery_delivery_804():
    retry_times = [10, 20, 30, 40, 50, 60]
    rows = [
        {
            "source": source,
            "delivered": source + 4,
            "retained": _retained(source),
            "retries": sum(1 for retry in retry_times if retry <= source),
        }
        for source in range(0, 811, 5)
        if not 65 <= source <= 195
    ]
    result = evaluate(_history(rows), POLICY, 805_000)
    assert [
        (event.sim_ms // 1000, event.event_type.value.replace("FINDING_", ""))
        for event in result.events
        if event.code == "EXCESSIVE_RETRIES"
    ] == [(64, "OPENED"), (75, "SUSPENDED"), (804, "RECOVERED")]
    finding = result.finding("EXCESSIVE_RETRIES")
    assert finding.resolved_sim_ms == 804_000


def test_transition_retries_before_second_recovery_do_not_open_later():
    rows = [
        {
            "source": source,
            "delivered": source + 1,
            "retained": _retained(source),
            "retries": 0,
        }
        for source in range(0, 61, 5)
    ]
    rows.extend(
        [
            {
                "source": 78,
                "delivered": 79,
                "retained": _retained(78),
                "retries": 0,
                "stage": OtaStage.TRANSFER_PAUSED,
                "connected": False,
                "heartbeat": False,
            },
            {
                "source": 79,
                "delivered": 80,
                "retained": _retained(79),
                "retries": 6,
                "stage": OtaStage.CONNECTING,
                "connected": False,
                "heartbeat": False,
            },
        ]
    )
    rows.extend(
        {
            "source": source,
            "delivered": source + 1,
            "retained": _retained(source),
            "retries": 6,
        }
        for source in range(80, 201, 5)
    )
    result = evaluate(_history(rows), POLICY, 200_000)
    assert result.finding("EXCESSIVE_RETRIES") is None


# --------------------------------------------------------------------- suspended LOW recovery timer


def test_suspended_low_recovery_timer_resets_on_slow_window_and_recovers_at_215():
    observations = []
    retained = 0
    for seconds in range(0, 241, 5):
        if 105 <= seconds <= 125:
            continue
        if seconds == 0:
            increment = 0
        elif seconds <= 100 or seconds == 130 or 140 <= seconds <= 180:
            increment = 625_000
        else:
            increment = 9_375_000
        retained += increment
        observations.append(
            snap(
                len(observations) + 1,
                seconds * 1000,
                retained=retained,
                package=1_000_000_000,
                displayed=None,
                throughput="1.0",
            )
        )
    result = evaluate(observations, POLICY, 220_000)
    assert [
        (event.sim_ms // 1000, event.event_type.value.replace("FINDING_", ""))
        for event in result.events
        if event.code == "NETWORK_THROUGHPUT_LOW"
    ] == [(90, "OPENED"), (115, "SUSPENDED"), (215, "RECOVERED")]
    finding = result.finding("NETWORK_THROUGHPUT_LOW")
    assert finding.detected_sim_ms == 90_000
    assert finding.resolved_sim_ms == 215_000


# --------------------------------------------------------------------- retries in a terminal report


def _terminal_retry_history(stage: OtaStage, failure_code=None) -> list:
    rows = [
        {
            "source": source,
            "retained": _retained(source),
            "retries": sum(1 for retry in (10, 20, 30, 40, 50) if retry <= source),
        }
        for source in range(0, 61, 5)
    ]
    rows.append(
        {
            "source": 62,
            "retained": _retained(62),
            "retries": 6,
            "stage": stage,
            "heartbeat": False,
            "failure_code": failure_code,
        }
    )
    return _history(rows)


def test_terminal_failed_report_opens_and_ends_excessive_retries_at_62():
    result = evaluate(
        _terminal_retry_history(OtaStage.FAILED, ReportableFailureCode.RETRY_EXHAUSTED),
        POLICY,
        62_000,
    )
    finding = result.finding("EXCESSIVE_RETRIES")
    assert finding.status is FindingStatus.ENDED_UNRESOLVED
    assert finding.first_seen_sim_ms == 62_000
    assert finding.detected_sim_ms == 62_000
    assert finding.resolved_sim_ms == 62_000
    assert [
        event.event_type.value for event in result.events if event.code == "EXCESSIVE_RETRIES"
    ] == ["FINDING_OPENED", "FINDING_ENDED_UNRESOLVED"]
    assert result.summary.value == "CONFIRMED_FAILURE"


def test_terminal_completed_report_opens_but_does_not_close_excessive_retries_at_62():
    result = evaluate(_terminal_retry_history(OtaStage.COMPLETED), POLICY, 62_000)
    finding = result.finding("EXCESSIVE_RETRIES")
    assert finding.status is FindingStatus.OPEN
    assert finding.detected_sim_ms == 62_000
    assert finding.resolved_sim_ms is None
    assert [
        event.event_type.value for event in result.events if event.code == "EXCESSIVE_RETRIES"
    ] == ["FINDING_OPENED"]
    assert result.summary.value == "ABNORMAL_OBSERVATION"


# ------------------------------------------------ stale recovery, query ticks and mismatch progress


def test_early_heartbeat_becomes_new_first_recovery_and_stale_closes_at_38():
    observations = [
        snap(
            index + 1,
            seconds * 1000,
            retained=_retained(seconds),
            package=PACKAGE,
            displayed=None,
            throughput="1.6",
        )
        for index, seconds in enumerate((0, 30, 33, 38, 43))
    ]
    before = evaluate(observations, POLICY, 37_000).finding("TELEMETRY_STALE")
    assert before.status is FindingStatus.OPEN
    result = evaluate(observations, POLICY, 38_000)
    finding = result.finding("TELEMETRY_STALE")
    assert finding.status is FindingStatus.RESOLVED
    assert finding.resolved_sim_ms == 38_000
    assert (
        evaluate(observations, POLICY, 43_000).finding("TELEMETRY_STALE").resolved_sim_ms == 38_000
    )


def test_query_at_12345_ms_resumes_whole_second_ticks_and_stall_opens_at_120000():
    observations = [
        snap(
            index + 1,
            seconds * 1000,
            retained=0,
            displayed=0,
            throughput=0,
        )
        for index, seconds in enumerate(range(0, 201, 5))
    ]
    engine = DiagnosticEngine(POLICY)
    first = engine.evaluate(observations, 12_345)
    assert first.finding("DOWNLOAD_STALLED") is None
    result = engine.evaluate(observations, 200_000)
    finding = result.finding("DOWNLOAD_STALLED")
    assert finding.status is FindingStatus.OPEN
    assert finding.detected_sim_ms == 120_000
    assert [
        (event.sim_ms // 1000, event.event_type.value.replace("FINDING_", ""))
        for event in result.events
        if event.code == "DOWNLOAD_STALLED"
    ] == [(120, "OPENED")]


def test_low_speed_mismatch_progress_uses_only_rising_retained_bytes():
    config = SimulationConfig(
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
    result = HeadlessRunner(config).run()
    download_start = next(
        transition.sim_ms
        for transition in result.transitions
        if transition.to_stage is OtaStage.DOWNLOADING
    )
    assert download_start == 40_000
    finding = result.diagnostics.finding("PROGRESS_REPORTING_MISMATCH")
    assert finding.detected_sim_ms == 215_000
    assert finding.resolved_sim_ms == 355_000
    assert finding.detected_sim_ms - download_start == 175_000
    assert finding.resolved_sim_ms - download_start == 315_000
    assert [
        (event.sim_ms // 1000, event.event_type.value.replace("FINDING_", ""))
        for event in result.diagnostics.events
        if event.code == "PROGRESS_REPORTING_MISMATCH"
    ] == [(215, "OPENED"), (355, "RECOVERED")]
