"""Acceptance fixtures from the private simulator through observed diagnostics."""

from __future__ import annotations

from decimal import Decimal

import pytest
from pydantic import ValidationError

from ota_sim.composition.headless import HeadlessRunner
from ota_sim.diagnostics.engine import DiagnosticEngine
from ota_sim.diagnostics.policy import load_policy_v1
from ota_sim.observation.contracts import OtaStage
from ota_sim.simulation.config import Faults, TransferFreeze
from ota_sim.simulation.scenarios import CORE_CASES, core_config

T0 = 40_000  # first DOWNLOADING entry for the default 40 s pre-download path


def at(t_seconds: int) -> int:
    return T0 + t_seconds * 1000


def case(case_name: str):
    return HeadlessRunner(core_config(case_name)).run()


def observations_at(result, sim_ms: int):
    return [obs for obs in result.observations if obs.source_sim_ms == sim_ms]


def finding_at(result, code: str):
    return result.diagnostics.finding(code)


def event_times(result, code: str) -> list[tuple[str, int]]:
    return [
        (event.event_type.value, event.sim_ms)
        for event in result.diagnostics.events
        if event.code == code
    ]


def test_dem_01_four_core_cases_share_profile_and_400_second_checkpoint():
    configs = [core_config(name) for name in CORE_CASES]
    baseline = configs[0]
    assert {config.vehicle_id for config in configs} == {baseline.vehicle_id}
    assert {config.vehicle_profile for config in configs} == {"synthetic-sedan-lr-v1"}
    assert {config.package_size_bytes for config in configs} == {1_000_000_000}
    assert {str(config.bandwidth_mbps) for config in configs} == {"10"}
    assert {config.seed for config in configs} == {42}
    assert {config.heartbeat_ms for config in configs} == {5000}
    assert {config.jitter_ms for config in configs} == {0}

    prefixes = []
    for config in configs:
        result = HeadlessRunner(config).run()
        downloading = [
            obs for obs in result.observations if obs.reported_stage is OtaStage.DOWNLOADING
        ]
        first_downloading_ms = downloading[0].source_sim_ms
        assert first_downloading_ms == T0
        checkpoint = observations_at(result, first_downloading_ms + 400_000)
        assert len(checkpoint) == 1
        observation = checkpoint[0]
        assert observation.retained_bytes == 500_000_000
        assert observation.displayed_progress_pct == Decimal("50")
        assert observation.heartbeat is True
        assert observation.connected is True
        prefixes.append(
            [
                obs.model_dump(exclude={"source_sequence"})
                for obs in result.observations
                if obs.source_sim_ms <= first_downloading_ms + 400_000
            ]
        )
    assert prefixes[0] == prefixes[1] == prefixes[2] == prefixes[3]


def test_healthy_finishes_at_1055_without_findings_and_commits_version_once():
    result = case("healthy")
    assert result.final_state.stage is OtaStage.COMPLETED
    assert result.final_state.sim_ms == at(1055)
    assert result.final_state.downloaded_bytes == 1_000_000_000
    assert result.final_state.transferred_bytes == 1_000_000_000
    assert result.final_state.retries == 0
    assert result.final_state.installed_version == "SYN-1.5.0"
    assert result.observations[-1].reported_stage is OtaStage.COMPLETED
    assert result.observations[-1].reported_version == "SYN-1.5.0"
    assert result.observations[-1].terminal_report is True
    assert result.observations[-1].source_sim_ms == at(1055)
    assert result.observations[-1].source_sim_ms % 5000 == 0
    assert result.observed_outcome == "COMPLETED"
    assert result.diagnostics.findings == ()
    assert result.diagnostics.summary.value == "NORMAL_OPERATION"
    completed_transitions = [t for t in result.transitions if t.to_stage is OtaStage.COMPLETED]
    assert len(completed_transitions) == 1
    assert completed_transitions[0].sim_ms == at(1055)
    assert result.transitions[-1].to_stage is OtaStage.COMPLETED


def test_actual_stall_a_opens_at_520_and_fails_at_700_without_recovery():
    result = case("actual_stall")
    finding = finding_at(result, "DOWNLOAD_STALLED")
    assert finding is not None
    assert finding.first_seen_sim_ms == at(400)
    assert finding.detected_sim_ms == at(520)
    assert finding.status.value == "ENDED_UNRESOLVED"
    assert finding.resolved_sim_ms == at(700)
    assert finding.resolution.value == "ENDED_UNRESOLVED"
    assert result.final_state.sim_ms == at(700)
    assert result.final_state.stage is OtaStage.FAILED
    assert result.final_state.failure_reason is not None
    assert result.final_state.failure_reason.value == "TRANSFER_TIMEOUT"
    assert result.final_state.downloaded_bytes == 500_000_000
    assert result.final_state.installed_version == "SYN-1.4.0"
    assert result.observations[-1].failure_code == "TRANSFER_TIMEOUT"
    assert result.observations[-1].terminal_report is True
    assert result.observed_outcome == "FAILED"
    assert result.diagnostics.summary.value == "CONFIRMED_FAILURE"
    assert [event.event_type.value for event in result.diagnostics.events] == [
        "FINDING_OPENED",
        "FINDING_ENDED_UNRESOLVED",
    ]


@pytest.mark.parametrize("timeout_s", [129, 1801])
def test_the_transfer_timeout_is_refused_outside_130_to_1800_seconds(timeout_s: int):
    with pytest.raises(ValidationError, match="timeout_ms"):
        TransferFreeze(at_download_ms=400_000, timeout_ms=timeout_s * 1000)


@pytest.mark.parametrize("timeout_s", [130, 180, 1800])
def test_the_transfer_timeout_moves_the_failure_but_not_the_detection(timeout_s: int):
    freeze = TransferFreeze(at_download_ms=400_000, timeout_ms=timeout_s * 1000)
    config = core_config("actual_stall").model_copy(
        update={"faults": Faults(transfer_freeze=freeze)}
    )
    result = HeadlessRunner(config).run()
    assert result.final_state.failure_reason.value == "TRANSFER_TIMEOUT"
    assert result.final_state.sim_ms == at(400 + timeout_s)
    finding = finding_at(result, "DOWNLOAD_STALLED")
    assert finding.first_seen_sim_ms == at(400)
    assert finding.detected_sim_ms == at(520)
    assert finding.policy_hash == load_policy_v1().policy_hash
    assert finding.threshold == finding_at(case("actual_stall"), "DOWNLOAD_STALLED").threshold


def test_stale_display_b_gap_480_qualifies_485_opens_515_resolves_695():
    result = case("stale_display")
    at_480 = observations_at(result, at(480))[0]
    at_485 = observations_at(result, at(485))[0]
    assert at_480.retained_bytes == 600_000_000
    assert at_480.displayed_progress_pct == Decimal("50")
    assert at_480.retained_progress_pct - at_480.displayed_progress_pct == Decimal("10.0")
    assert at_485.retained_bytes == 606_250_000
    assert at_485.displayed_progress_pct == Decimal("50")
    assert at_485.retained_progress_pct - at_485.displayed_progress_pct > Decimal("10")
    assert at_485.throughput_mbps == Decimal("10")

    finding = finding_at(result, "PROGRESS_REPORTING_MISMATCH")
    assert finding is not None
    assert finding.first_seen_sim_ms == at(485)
    assert finding.detected_sim_ms == at(515)
    assert finding.status.value == "RESOLVED"
    assert finding.resolved_sim_ms == at(695)
    assert finding.resolution.value == "RECOVERED"
    assert [event.event_type.value for event in result.diagnostics.events] == [
        "FINDING_OPENED",
        "FINDING_RECOVERED",
    ]
    assert result.final_state.stage is OtaStage.COMPLETED
    assert result.final_state.sim_ms == at(1055)
    assert result.observed_outcome == "COMPLETED"
    assert result.diagnostics.summary.value == "NORMAL_OPERATION"


def test_missing_telemetry_c_stales_at_415_suppresses_other_claims_and_is_unconfirmed():
    result = case("missing_telemetry")
    last = result.observations[-1]
    assert last.source_sim_ms == at(400)
    assert last.retained_bytes == 500_000_000
    assert last.displayed_progress_pct == Decimal("50")
    assert result.final_state.stage is OtaStage.COMPLETED
    assert result.final_state.sim_ms == at(1055)
    assert result.final_state.installed_version == "SYN-1.5.0"
    assert result.observed_outcome == "UNCONFIRMED"
    assert result.observed_stage is OtaStage.DOWNLOADING
    assert result.observed_version == "SYN-1.4.0"
    codes = {finding.code for finding in result.diagnostics.findings}
    assert codes == {"TELEMETRY_STALE"}
    stale = finding_at(result, "TELEMETRY_STALE")
    assert stale.detected_sim_ms == at(415)
    assert stale.status.value == "OPEN"
    assert stale.resolved_sim_ms is None
    assert result.diagnostics.summary.value == "INSUFFICIENT_EVIDENCE"
    assert not any(
        finding.code in {"DOWNLOAD_STALLED", "PROGRESS_REPORTING_MISMATCH"}
        for finding in result.diagnostics.findings
    )


def test_missing_telemetry_recovery_resumes_650_clears_655_and_confirms_at_terminal():
    result = case("missing_telemetry_recovery")
    after_gap = [obs for obs in result.observations if obs.source_sim_ms >= at(650)]
    assert after_gap[0].source_sim_ms == at(650)
    assert after_gap[1].source_sim_ms == at(655)
    before_resume = [obs for obs in result.observations if obs.source_sim_ms <= at(400)]
    assert after_gap[0].source_sequence > before_resume[-1].source_sequence + 1
    stale = finding_at(result, "TELEMETRY_STALE")
    assert stale is not None
    assert stale.detected_sim_ms == at(415)
    assert stale.resolved_sim_ms == at(655)
    assert stale.status.value == "RESOLVED"
    assert stale.resolution.value == "RECOVERED"
    assert result.diagnostics.summary.value == "NORMAL_OPERATION"
    terminal = result.observations[-1]
    assert terminal.terminal_report is True
    assert terminal.reported_stage is OtaStage.COMPLETED
    assert terminal.source_sim_ms == at(1055)
    assert result.observed_outcome == "COMPLETED"
    assert result.final_state.sim_ms == at(1055)


@pytest.mark.parametrize("case_name", ["healthy", "actual_stall", "stale_display"])
def test_terminal_reports_only_follow_a_full_fresh_snapshot(case_name):
    result = case(case_name)
    terminal = [obs for obs in result.observations if obs.terminal_report]
    assert len(terminal) == 1
    assert terminal[0] is result.observations[-1]
    assert terminal[0].source_sim_ms == result.final_state.sim_ms
    assert terminal[0].delivered_sim_ms == terminal[0].source_sim_ms
    assert terminal[0].heartbeat is True
    assert terminal[0].reported_version == (
        "SYN-1.5.0" if terminal[0].reported_stage is OtaStage.COMPLETED else "SYN-1.4.0"
    )


def test_missing_telemetry_recovery_stale_is_still_open_at_650_and_survives_one_fresh_report():
    result = case("missing_telemetry_recovery")
    history = list(result.observations)
    engine = DiagnosticEngine(load_policy_v1())
    before_second = engine.evaluate(history, at(654))
    stale = before_second.finding("TELEMETRY_STALE")
    assert stale is not None and stale.status.value == "OPEN"
    after_second = engine.evaluate(history, at(655))
    assert after_second.finding("TELEMETRY_STALE").status.value == "RESOLVED"
    assert after_second.finding("TELEMETRY_STALE").resolved_sim_ms == at(655)
