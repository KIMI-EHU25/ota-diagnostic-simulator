"""Behavioral regressions for transition evidence, delivery timing and guarded edges."""

from __future__ import annotations

import itertools
from decimal import Decimal

import pytest
from pydantic import ValidationError

from ota_sim.api.contract_models import compared_ok
from ota_sim.composition.headless import HeadlessRunner
from ota_sim.diagnostics.contracts import DiagnosticResult, Finding, FindingStatus
from ota_sim.diagnostics.engine import DiagnosticEngine, evaluate, normalize_result
from ota_sim.diagnostics.policy import load_policy_v1, load_policy_v1_1
from ota_sim.observation.contracts import ObservedSnapshot, OtaStage
from ota_sim.simulation.config import (
    CheckpointLoss,
    Faults,
    NetworkOutage,
    SimulationConfig,
    TelemetrySuppression,
    TransferFreeze,
)
from ota_sim.simulation.edges import InvalidTransition
from ota_sim.simulation.engine import SimulationEngine
from ota_sim.simulation.scenarios import core_config
from tests.evidence_checker import follows, in_place, present_problems, problems
from tests.evidence_runs import conclusions, digest, random_config, random_stream
from tests.helpers import snap
from tests.test_diagnostics_rules import low_series, mismatch_series, stall_series

POLICY = load_policy_v1()


def _latency(observations, pattern_ms):
    return [
        observation.model_copy(
            update={
                "delivered_sim_ms": observation.source_sim_ms + pattern_ms[index % len(pattern_ms)]
            }
        )
        for index, observation in enumerate(observations)
    ]


def _with_faults(config: SimulationConfig, **faults) -> SimulationConfig:
    return config.model_copy(update={"faults": config.faults.model_copy(update=faults)})


def test_transition_outage_report_suspends_an_open_stall():
    config = _with_faults(
        core_config("actual_stall"),
        network_outages=(NetworkOutage(at_download_ms=521_000, duration_ms=30_000),),
    )
    result = HeadlessRunner(config).run()
    at_523 = evaluate(result.observations, POLICY, config.download_start_sim_ms() + 523_000)
    stall = at_523.finding("DOWNLOAD_STALLED")
    assert stall is not None
    assert stall.status is FindingStatus.SUSPENDED
    assert stall.status_reason == "NETWORK_DISCONNECTED"
    assert stall.detected_sim_ms == 560_000


def test_outage_transition_resets_stall_window_and_reopens_at_624000():
    config = _with_faults(
        core_config("actual_stall"),
        network_outages=(NetworkOutage(at_download_ms=461_000, duration_ms=2_000),),
    )
    result = HeadlessRunner(config).run()
    before = evaluate(result.observations, POLICY, 623_000)
    assert before.finding("DOWNLOAD_STALLED") is None
    at_624 = evaluate(result.observations, POLICY, 624_000)
    stall = at_624.finding("DOWNLOAD_STALLED")
    assert stall is not None
    assert stall.status is FindingStatus.OPEN
    assert stall.detected_sim_ms == 624_000


def test_checkpoint_loss_transition_resets_stall_window_until_565000():
    config = core_config("actual_stall").model_copy(
        update={
            "faults": core_config("actual_stall").faults.model_copy(
                update={
                    "transfer_freeze": TransferFreeze(at_download_ms=402_000),
                    "checkpoint_losses": (
                        CheckpointLoss(
                            at_retained_bytes=501_250_000,
                            rollback_bytes=1_250_000,
                            wait_ms=3_000,
                        ),
                    ),
                }
            )
        }
    )
    result = HeadlessRunner(config).run()
    assert evaluate(result.observations, POLICY, 564_000).finding("DOWNLOAD_STALLED") is None
    at_565 = evaluate(result.observations, POLICY, 565_000)
    stall = at_565.finding("DOWNLOAD_STALLED")
    assert stall is not None
    assert stall.detected_sim_ms == 565_000


def test_frequent_outages_at_three_mbps_do_not_create_low_throughput_claim():
    outages = tuple(
        NetworkOutage(at_download_ms=1000 + 5000 * index, duration_ms=2000) for index in range(20)
    )
    config = core_config("healthy").model_copy(
        update={
            "bandwidth_mbps": Decimal("3"),
            "faults": core_config("healthy").faults.model_copy(update={"network_outages": outages}),
        }
    )
    result = HeadlessRunner(config).run()
    at_130 = evaluate(result.observations, POLICY, 130_000)
    assert at_130.finding("NETWORK_THROUGHPUT_LOW") is None
    assert result.diagnostics.finding("NETWORK_THROUGHPUT_LOW") is None


def test_verifying_transition_report_clears_low_at_843000_not_next_heartbeat():
    config = SimulationConfig(bandwidth_mbps=Decimal("1"), package_size_bytes=100_375_000)
    result = HeadlessRunner(config).run()
    before = evaluate(result.observations, POLICY, 842_000)
    assert before.finding("NETWORK_THROUGHPUT_LOW").status is FindingStatus.OPEN
    at_843 = evaluate(result.observations, POLICY, 843_000)
    finding = at_843.finding("NETWORK_THROUGHPUT_LOW")
    assert finding.status is FindingStatus.RESOLVED
    assert finding.resolved_sim_ms == 843_000
    assert finding.resolution.value == "RECOVERED"


def test_suppressed_terminal_transfer_but_delivered_verifying_report_clears_low_at_243000():
    config = SimulationConfig(
        bandwidth_mbps=Decimal("1"),
        package_size_bytes=25_375_000,
        faults=Faults(telemetry_suppression=TelemetrySuppression(after_download_ms=203_000)),
    )
    result = HeadlessRunner(config).run()
    at_242 = evaluate(result.observations, POLICY, 242_000)
    assert at_242.finding("NETWORK_THROUGHPUT_LOW").status is FindingStatus.OPEN
    at_243 = evaluate(result.observations, POLICY, 243_000)
    finding = at_243.finding("NETWORK_THROUGHPUT_LOW")
    assert finding.status is FindingStatus.RESOLVED
    assert finding.resolved_sim_ms == 243_000
    assert result.observed_outcome == "UNCONFIRMED"


def test_first_downloading_transition_report_starts_stall_clock_at_42000_opens_162000():
    config = SimulationConfig(bandwidth_mbps=Decimal("0"), connecting_ms=17_000)
    result = HeadlessRunner(config).run()
    assert evaluate(result.observations, POLICY, 161_000).finding("DOWNLOAD_STALLED") is None
    at_162 = evaluate(result.observations, POLICY, 162_000)
    stall = at_162.finding("DOWNLOAD_STALLED")
    assert stall is not None
    assert stall.status is FindingStatus.OPEN
    assert stall.detected_sim_ms == 162_000


def test_disconnect_transition_report_suspends_low_without_refresh():
    config = SimulationConfig(
        bandwidth_mbps=Decimal("1"),
        faults=Faults(network_outages=(NetworkOutage(at_download_ms=101_000, duration_ms=30_000),)),
    )
    result = HeadlessRunner(config).run()
    at_144 = evaluate(result.observations, POLICY, 144_000)
    finding = at_144.finding("NETWORK_THROUGHPUT_LOW")
    assert finding.status is FindingStatus.SUSPENDED
    assert finding.status_reason == "NETWORK_DISCONNECTED"
    assert finding.last_seen_sim_ms == 140_000


@pytest.mark.parametrize(
    "latency_pattern_ms",
    [[0, 1000], [1000, 0, 2000]],
    ids=["zero_one", "one_zero_two"],
)
def test_uneven_delivery_latency_preserves_stall_low_and_mismatch(latency_pattern_ms):
    stall = evaluate(_latency(stall_series(150_000), latency_pattern_ms), POLICY, 130_000)
    stall_finding = stall.finding("DOWNLOAD_STALLED")
    assert stall_finding is not None
    assert 120_000 <= stall_finding.detected_sim_ms <= 122_000
    assert stall.summary.value == "ABNORMAL_OBSERVATION"

    low = evaluate(
        _latency(low_series("1", until_ms=120_000), latency_pattern_ms),
        POLICY,
        100_000,
    )
    low_finding = low.finding("NETWORK_THROUGHPUT_LOW")
    assert low_finding is not None
    assert 90_000 <= low_finding.detected_sim_ms <= 92_000

    mismatch = evaluate(
        _latency(mismatch_series(until_ms=60_000), latency_pattern_ms),
        POLICY,
        45_000,
    )
    mismatch_finding = mismatch.finding("PROGRESS_REPORTING_MISMATCH")
    assert mismatch_finding is not None
    assert 35_000 <= mismatch_finding.detected_sim_ms <= 37_000


@pytest.mark.parametrize("latency_ms", [2_000, 6_000, 10_000], ids=["2s", "6s", "10s"])
def test_constant_delivery_latency_still_finds_stall_low_and_mismatch(latency_ms):
    stall = evaluate(
        _latency(stall_series(150_000), [latency_ms]), POLICY, 120_000 + latency_ms
    ).finding("DOWNLOAD_STALLED")
    assert stall is not None
    assert stall.detected_sim_ms == 120_000 + latency_ms
    low = evaluate(
        _latency(low_series("1", until_ms=120_000), [latency_ms]),
        POLICY,
        90_000 + latency_ms,
    ).finding("NETWORK_THROUGHPUT_LOW")
    assert low is not None
    assert low.detected_sim_ms == 90_000 + latency_ms
    mismatch = evaluate(
        _latency(mismatch_series(until_ms=60_000), [latency_ms]),
        POLICY,
        35_000 + latency_ms,
    ).finding("PROGRESS_REPORTING_MISMATCH")
    assert mismatch is not None
    assert mismatch.detected_sim_ms == 35_000 + latency_ms


def test_missing_source_heartbeat_resets_windows_even_with_uneven_delivery():
    observations = _latency(
        [
            observation
            for observation in low_series("1", until_ms=160_000)
            if observation.source_sim_ms != 50_000
        ],
        [0, 1000],
    )
    assert evaluate(observations, POLICY, 90_000).finding("NETWORK_THROUGHPUT_LOW") is None
    result = evaluate(observations, POLICY, 145_000)
    finding = result.finding("NETWORK_THROUGHPUT_LOW")
    assert finding is not None
    assert finding.detected_sim_ms == 145_000


def test_four_second_profile_low_opens_with_complete_at_least_30s_window():
    policy = POLICY.model_copy(update={"expected_heartbeat_ms": 4000, "profile": "heartbeat-4000"})
    observations = []
    for index, sim_ms in enumerate(range(0, 470_001, 4000)):
        observations.append(
            snap(
                index + 1,
                sim_ms,
                retained=index * 500_000,
                package=10_000_000_000,
                displayed="0",
                throughput="1",
            )
        )
    result = evaluate(observations, policy, 470_000)
    finding = result.finding("NETWORK_THROUGHPUT_LOW")
    assert finding is not None
    assert finding.status is FindingStatus.OPEN
    assert finding.detected_sim_ms == 92_000
    assert finding.compared_values["mean_mbps"] == "1.000"


def test_first_report_retry_count_is_baseline_not_excessive_retries():
    observations = [
        snap(index + 1, sim_ms, retained=0, displayed=0, throughput=0, retries=7)
        for index, sim_ms in enumerate(range(0, 101_000, 5000))
    ]
    for now in (0, 30_000, 60_000, 100_000):
        assert evaluate(observations, POLICY, now).finding("EXCESSIVE_RETRIES") is None


def test_retry_jump_across_telemetry_gap_is_not_attributed_six_retries_at_resume():
    losses = tuple(
        CheckpointLoss(
            at_retained_bytes=200_000_000 + index * 50_000_000,
            rollback_bytes=0,
            wait_ms=210_000,
        )
        for index in range(6)
    )
    config = SimulationConfig(
        faults=Faults(
            checkpoint_losses=losses,
            telemetry_suppression=TelemetrySuppression(
                after_download_ms=150_000, resume_at_download_ms=1_700_000
            ),
        )
    )
    result = HeadlessRunner(config).run()
    assert result.final_state.retries == 6
    assert result.diagnostics.finding("EXCESSIVE_RETRIES") is None
    at_resume = evaluate(result.observations, POLICY, 1_745_000)
    assert at_resume.finding("EXCESSIVE_RETRIES") is None


def test_suspended_retry_finding_resolves_after_fresh_quiet_progress_about_770_to_775():
    losses = tuple(
        CheckpointLoss(
            at_retained_bytes=10_000_000 * (index + 1),
            rollback_bytes=0,
            wait_ms=1_000,
        )
        for index in range(7)
    )
    config = SimulationConfig(
        package_size_bytes=2_000_000_000,
        bandwidth_mbps=Decimal("10"),
        faults=Faults(
            checkpoint_losses=losses,
            telemetry_suppression=TelemetrySuppression(
                after_download_ms=100_000, resume_at_download_ms=130_000
            ),
        ),
    )
    result = HeadlessRunner(config).run()
    assert result.final_state.stage is OtaStage.COMPLETED
    mid = evaluate(result.observations, POLICY, 200_000)
    assert mid.finding("EXCESSIVE_RETRIES").status is FindingStatus.SUSPENDED
    finding = result.diagnostics.finding("EXCESSIVE_RETRIES")
    assert finding is not None
    assert finding.status is FindingStatus.RESOLVED
    assert finding.resolved_sim_ms is not None
    assert 770_000 <= finding.resolved_sim_ms <= 775_000


def test_second_scheduled_outage_pauses_at_121000_on_reentry_before_any_bytes():
    config = SimulationConfig(
        faults=Faults(
            network_outages=(
                NetworkOutage(at_download_ms=100_000, duration_ms=20_000),
                NetworkOutage(at_download_ms=121_000, duration_ms=20_000),
            )
        )
    )
    result = HeadlessRunner(config).run()
    start = config.download_start_sim_ms()
    paused = [
        transition
        for transition in result.transitions
        if transition.from_stage is OtaStage.DOWNLOADING
        and transition.to_stage is OtaStage.TRANSFER_PAUSED
    ]
    assert [transition.sim_ms - start for transition in paused] == [100_000, 121_000]
    tick = next(record for record in result.tick_records if record.sim_ms == start + 121_000)
    assert tick.retained_bytes_delta == 0
    assert tick.transferred_bytes_delta == 0
    assert [(item.from_stage, item.to_stage) for item in tick.transitions] == [
        (OtaStage.CONNECTING, OtaStage.DOWNLOADING),
        (OtaStage.DOWNLOADING, OtaStage.TRANSFER_PAUSED),
    ]


def test_expired_outage_is_not_replayed_after_checkpoint_loss_reentry():
    config = SimulationConfig(
        faults=Faults(
            checkpoint_losses=(
                CheckpointLoss(
                    at_retained_bytes=125_000_000,
                    rollback_bytes=0,
                    wait_ms=20_000,
                ),
            ),
            network_outages=(NetworkOutage(at_download_ms=102_000, duration_ms=10_000),),
        )
    )
    result = HeadlessRunner(config).run()
    assert result.final_state.stage is OtaStage.COMPLETED
    assert any(t.to_stage is OtaStage.RETRY_WAIT for t in result.transitions)
    assert all(t.to_stage is not OtaStage.TRANSFER_PAUSED for t in result.transitions)


def test_observation_numeric_fields_are_bound_before_evaluation():
    valid = snap(1, 0, retained=0, displayed=0).model_dump()
    invalid_values = {
        "throughput_mbps": "1e30",
        "retained_bytes": 1_000_000_000_000_001,
        "package_size_bytes": 1_000_000_000_000_001,
        "storage_available_bytes": 1_000_000_000_000_001,
        "retries": 1_000_001,
        "latency_ms": 86_400_001,
        "source_sequence": 2_147_483_648,
        "source_sim_ms": 2_147_483_648,
        "delivered_sim_ms": 2_147_483_648,
    }
    for field, value in invalid_values.items():
        with pytest.raises(ValidationError):
            ObservedSnapshot.model_validate(valid | {field: value})
    with pytest.raises(ValidationError):
        SimulationConfig(bandwidth_mbps=Decimal("1e30"))
    with pytest.raises(ValidationError):
        SimulationConfig(package_size_bytes=1_000_000_000_000_001)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("vehicle_id", "Synthetic Sedan LR"),
        ("vehicle_profile", "Synthetic Sedan LR"),
        ("initial_version", "version with space"),
        ("target_version", "target version"),
    ],
)
def test_simulation_config_strings_follow_the_identifier_rule(field, value):
    with pytest.raises(ValidationError):
        SimulationConfig(**{field: value})
    valid = SimulationConfig(**{field: value.replace(" ", "-")})
    assert getattr(valid, field) == value.replace(" ", "-")


def test_real_engine_transition_rejects_forbidden_edge_without_side_effects():
    engine = SimulationEngine(SimulationConfig())
    engine.initial_candidate()
    before_stage = engine.state.stage
    before_transitions = list(engine.transitions)
    with pytest.raises(InvalidTransition):
        engine._transition(OtaStage.COMPLETED, "NORMAL", now=0)
    assert engine.state.stage is before_stage
    assert engine.transitions == before_transitions


def test_missing_source_heartbeat_clears_mismatch_clear_timer_at_60_but_clears_at_75():
    observations = [
        observation
        for observation in mismatch_series(open_until_ms=45_000, clear_gap="2", until_ms=90_000)
        if observation.source_sim_ms != 55_000
    ]
    at_60 = evaluate(observations, POLICY, 60_000).finding("PROGRESS_REPORTING_MISMATCH")
    assert at_60.status is FindingStatus.OPEN
    assert at_60.resolved_sim_ms is None
    at_75 = evaluate(observations, POLICY, 75_000).finding("PROGRESS_REPORTING_MISMATCH")
    assert at_75.status is FindingStatus.RESOLVED
    assert at_75.resolved_sim_ms == 75_000


def _retry_window_boundary_history() -> list[ObservedSnapshot]:
    boundary_now = 700_000
    event_times = [100_000, 695_000, 696_000, 697_000, 698_000, 699_000]
    times = sorted(set(range(0, boundary_now + 1, 5000)) | set(event_times))
    observations = []
    for index, sim_ms in enumerate(times):
        retries = sum(1 for event_ms in event_times if event_ms <= sim_ms)
        observations.append(
            snap(
                index + 1,
                sim_ms,
                retained=sim_ms * 1000,
                package=10_000_000_000,
                displayed="0",
                throughput="10",
                retries=retries,
            )
        )
    return observations


def test_excessive_retry_window_boundary_is_strict_and_not_1000ms_wider():
    observations = _retry_window_boundary_history()
    inside = evaluate(observations, POLICY, 699_000).finding("EXCESSIVE_RETRIES")
    assert inside is not None
    assert inside.status is FindingStatus.OPEN
    assert inside.detected_sim_ms == 699_000
    at_boundary = evaluate(observations, POLICY, 700_000).finding("EXCESSIVE_RETRIES")
    assert at_boundary.status is FindingStatus.OPEN
    assert at_boundary.last_seen_sim_ms == 699_000
    outside = evaluate(observations, POLICY, 701_000).finding("EXCESSIVE_RETRIES")
    assert outside.status is FindingStatus.OPEN
    assert outside.last_seen_sim_ms == 699_000


def test_stale_last_seen_and_age_advance_without_a_new_report():
    observations = [snap(1, 0, retained=0, displayed=0)]
    at_15 = evaluate(observations, POLICY, 15_000).finding("TELEMETRY_STALE")
    assert at_15.last_seen_sim_ms == 15_000
    assert at_15.compared_values["age_ms"] == 15_000
    at_20 = evaluate(observations, POLICY, 20_000).finding("TELEMETRY_STALE")
    assert at_20.last_seen_sim_ms == 20_000
    assert at_20.compared_values["age_ms"] == 20_000


def test_failed_report_without_failure_code_is_rejected_at_observation_boundary():
    valid = snap(
        1,
        15_000,
        stage=OtaStage.FAILED,
        retained=0,
        displayed=0,
        throughput=0,
        failure_code="TRANSFER_TIMEOUT",
    ).model_dump()
    with pytest.raises(ValidationError):
        ObservedSnapshot.model_validate(valid | {"failure_code": None})


def test_terminal_report_flag_must_match_reported_stage():
    downloading = snap(1, 0, stage=OtaStage.DOWNLOADING, retained=0, displayed=0).model_dump()
    with pytest.raises(ValidationError):
        ObservedSnapshot.model_validate(downloading | {"terminal_report": True})
    completed = snap(
        2,
        1000,
        stage=OtaStage.COMPLETED,
        retained=1000,
        package=1000,
        displayed=100,
        throughput=0,
        reported_version="SYN-1.5.0",
    ).model_dump()
    with pytest.raises(ValidationError):
        ObservedSnapshot.model_validate(completed | {"terminal_report": False})


# --------------------------------------------------------------------------------------
# The reports that a finding names are enough to work its rule out again
# --------------------------------------------------------------------------------------

P = load_policy_v1_1()
PACKAGE = 10_000_000_000
FAST, SLOW = 25_000_000, 500_000
# For each rule: how long after the change the condition begins, and how long it must hold.
RULES = {
    "DOWNLOAD_STALLED": (0, 120),
    "NETWORK_THROUGHPUT_LOW": (30, 60),
    "PROGRESS_REPORTING_MISMATCH": (205, 30),
    "EXCESSIVE_RETRIES": (25, 0),
}


def _download(
    code: str, *times: tuple[int, int], end: int, missing: tuple[int, ...] = ()
) -> list[ObservedSnapshot]:
    """A report every 5 s; during each time something is wrong, and one rule sees it."""

    reports, received, shown, retries = [], 0, 0, 0
    for second in range(0, end + 1, 5):
        wrong = any(begin < second <= until for begin, until in times)
        fast = not (wrong and code in ("DOWNLOAD_STALLED", "NETWORK_THROUGHPUT_LOW"))
        slow = SLOW if code == "NETWORK_THROUGHPUT_LOW" else 0
        received += 0 if second == 0 else FAST if fast else slow
        if not (wrong and code == "PROGRESS_REPORTING_MISMATCH"):
            shown = received
        # Retries begin with the report at the begin of the time itself.
        retries += code == "EXCESSIVE_RETRIES" and any(b <= second <= u for b, u in times)
        if second not in missing:
            reports.append(
                snap(
                    second // 5 + 1,
                    second * 1000,
                    retained=received,
                    package=PACKAGE,
                    displayed=Decimal(shown) * 100 / PACKAGE,
                    retries=retries,
                )
            )
    return reports


def _only(result: DiagnosticResult, code: str) -> list[Finding]:
    return [finding for finding in result.findings if finding.code == code]


def _seconds(reports: list[ObservedSnapshot], refs: tuple[int, ...]) -> list[int]:
    return [r.source_sim_ms // 1000 for r in reports if r.source_sequence in refs]


@pytest.mark.parametrize("code", RULES)
def test_a_late_begin_is_shown_by_reports_from_its_own_time(code: str) -> None:
    after, needed = RULES[code]
    begin = 1500
    found = begin + after + needed
    reports = _download(code, (begin, 2000), end=found)
    # One second before the time is over nothing is found.
    assert not evaluate(reports[:-1], P, found * 1000 - 1000).findings
    result = evaluate(reports, P, found * 1000)
    (finding,) = result.findings
    assert (finding.code, finding.detected_sim_ms) == (code, found * 1000)
    assert problems(result, reports, P) == []
    named = _seconds(reports, finding.sample_refs)
    assert len(named) <= 16
    assert named[-1] == found
    expected_first = {
        "DOWNLOAD_STALLED": begin - 5,  # the last report with other bytes
        "NETWORK_THROUGHPUT_LOW": begin,  # one window before the first slow one ends
        "PROGRESS_REPORTING_MISMATCH": begin + after - 5,
        "EXCESSIVE_RETRIES": begin - 5,
    }
    assert named[0] == expected_first[code]


@pytest.mark.parametrize("code", RULES)
def test_early_reports_among_the_named_ones_are_noticed(code: str) -> None:
    after, needed = RULES[code]
    found = 1500 + after + needed
    reports = _download(code, (1500, 2000), end=found)
    (finding,) = evaluate(reports, P, found * 1000).findings

    def verdict(refs: list[int]) -> tuple[bool, list[str]]:
        named = [r for r in reports if r.source_sequence in refs]
        entry = (code, "FINDING_OPENED", None)
        ok, _ = follows(*entry, named, found * 1000, P)
        return ok, in_place(*entry, refs, finding.compared_values, reports, found * 1000, P, None)

    chosen = list(finding.sample_refs)
    assert verdict(chosen) == (True, [])
    # The choice of before: the first and the last eight reports of the whole download.
    before = [r.source_sequence for r in (*reports[:8], *reports[-8:])]
    if code == "EXCESSIVE_RETRIES":
        before = [reports[-1].source_sequence]
    ok, wrong = verdict(before)
    assert wrong or not ok
    assert ok == (code == "PROGRESS_REPORTING_MISMATCH"), "its last eight reports were enough"
    # One early report instead of one that is needed.
    assert verdict([1, *chosen[1:]])[1]


@pytest.mark.parametrize("code", RULES)
def test_the_same_again_after_a_recovery_names_nothing_of_the_first_time(code: str) -> None:
    after, needed = RULES[code]
    first = (100, 100 + after + needed + 20)
    again = first[1] + {"EXCESSIVE_RETRIES": 700}.get(code, 200)
    reports = _download(code, first, (again, again + after + needed + 20), end=1900)
    result = evaluate(reports, P, 1_900_000)
    assert problems(result, reports, P) == []
    one, two = _only(result, code)[:2]
    assert one.resolved_sim_ms is not None and one.resolved_sim_ms < two.first_seen_sim_ms
    opened = two.evidence_history[0]
    assert min(_seconds(reports, opened.sample_refs)) * 1000 >= one.resolved_sim_ms
    # The recovery itself can be worked out as well, which `problems` has done.
    assert one.evidence_history[-1].phase.value == "FINDING_RECOVERED"


def _rows(received: list[int], retries: list[int], *, missing: int = -1) -> list[ObservedSnapshot]:
    """A report every 5 s with these bytes, in megabytes, and this retry counter."""

    return [
        snap(n + 1, n * 5000, retained=mb * 1_000_000, package=PACKAGE, retries=count)
        for n, (mb, count) in enumerate(zip(received, retries, strict=True))
        if n != missing
    ]


def test_a_stall_that_begins_with_the_recovery_has_no_baseline_from_before() -> None:
    # Two increases end the first stall at 135 s, and with that report the next one begins.
    received = [1] * 26 + [2, 3] + [3] * 30
    reports = _rows(received, [0] * len(received))
    result = evaluate(reports, P, 285_000)
    one, two = result.findings
    assert (one.resolved_sim_ms, two.first_seen_sim_ms) == (135_000, 135_000)
    assert _seconds(reports, two.evidence_history[0].sample_refs)[0] == 135
    assert problems(result, reports, P) == []


def test_retries_before_and_after_a_falling_counter_are_all_shown() -> None:
    retries = [0, 1, 2, 3, 0, 1, 2, 3]
    reports = _rows([10 * n for n in range(8)], retries)
    result = evaluate(reports, P, 35_000)
    (finding,) = result.findings
    assert finding.compared_values["retries_in_window"] == 6
    # Without the report at zero between them only five of the six would be seen.
    assert 20 in _seconds(reports, finding.sample_refs)
    assert problems(result, reports, P) == []


@pytest.mark.parametrize("moved_at", [3, 70])
def test_the_end_of_many_retries_shows_the_quiet_time_and_the_new_bytes(moved_at: int) -> None:
    """Bytes come once: between the last retry and a lost report, or late in the quiet."""

    count = 180
    received = [10 if n < 7 + moved_at else 11 for n in range(count)]
    retries = [min(n, 6) for n in range(count)]
    reports = _rows(received, retries, missing=12)
    result = evaluate(reports, P, (count - 1) * 5000)
    (finding,) = _only(result, "EXCESSIVE_RETRIES")
    ended = finding.evidence_history[-1]
    assert ended.reason == "RETRY_ACTIVITY_QUIET_AND_PROGRESS_RESUMED"
    # The quiet time begins anew with the report behind the lost one, at 65 s.
    assert ended.sim_ms == 665_000
    named = _seconds(reports, ended.sample_refs)
    assert 65 in named
    assert {(6 + moved_at) * 5, (7 + moved_at) * 5} <= set(named)
    assert problems(result, reports, P) == []


@pytest.mark.parametrize("code", ["DOWNLOAD_STALLED", "NETWORK_THROUGHPUT_LOW"])
def test_after_a_lost_report_only_the_time_behind_it_counts(code: str) -> None:
    after, needed = RULES[code]
    lost = 1500 + after + needed - 20
    reports = _download(code, (1500, 1990), end=1950, missing=(lost,))
    result = evaluate(reports, P, 1_950_000)
    (finding,) = result.findings
    assert finding.detected_sim_ms == (lost + 5 + after + needed) * 1000
    assert problems(result, reports, P) == []
    assert min(_seconds(reports, finding.evidence_history[0].sample_refs)) == lost + 5


def test_a_retry_count_goes_on_across_a_lost_report() -> None:
    reports = _download("EXCESSIVE_RETRIES", (1500, 1600), end=1525, missing=(1510,))
    (finding,) = evaluate(reports, P, 1_525_000).findings
    # The counter rose by two between 1505 and 1515; both reports are named.
    assert _seconds(reports, finding.sample_refs) == [1495, 1500, 1505, 1515, 1520, 1525]


def test_a_missing_baseline_is_not_replaced() -> None:
    whole = _download("DOWNLOAD_STALLED", (1500, 1900), end=1620)
    (finding,) = evaluate(whole, P, 1_620_000).findings
    assert _seconds(whole, finding.sample_refs)[:2] == [1495, 1500]
    # Without the report before, the window begins with the first of the same bytes.
    reports = [r for r in whole if r.source_sim_ms != 1_495_000]
    result = evaluate(reports, P, 1_620_000)
    (finding,) = result.findings
    assert (finding.first_seen_sim_ms, finding.detected_sim_ms) == (1_500_000, 1_620_000)
    assert _seconds(reports, finding.sample_refs)[0] == 1500
    assert problems(result, reports, P) == []


def test_a_selection_says_how_many_reports_there_were_and_from_when_to_when() -> None:
    reports = _download("DOWNLOAD_STALLED", (1500, 1990), end=1900)
    result = evaluate(reports, P, 1_620_000)
    (finding,) = result.findings
    added = {
        "reports_in_window": 26,
        "first_report_sim_ms": 1_495_000,
        "last_report_sim_ms": 1_620_000,
    }
    assert added.items() <= finding.compared_values.items()
    assert len(finding.sample_refs) == 16
    # Sixteen of them are spread over the time and not crowded at its ends.
    named = _seconds(reports, finding.sample_refs)
    assert max(b - a for a, b in itertools.pairwise(named)) <= 15
    # Where every report is named there is nothing to say.
    few = _download("EXCESSIVE_RETRIES", (1500, 1600), end=1525)
    (finding,) = evaluate(few, P, 1_525_000).findings
    assert not added.keys() & finding.compared_values.keys()


def test_the_answer_names_a_selection_only_with_its_whole_window() -> None:
    whole = {
        "reports_in_window": 26,
        "first_report_sim_ms": 1_495_000,
        "last_report_sim_ms": 1_620_000,
    }
    compared_ok(whole, 1_620_000)
    # A slow download of an older release names the end of its window and nothing else.
    compared_ok({"window_end_report_sim_ms": 1_620_000}, 1_620_000)
    for name in whole:
        part = {key: value for key, value in whole.items() if key != name}
        with pytest.raises(ValueError, match="whole window"):
            compared_ok(part, 1_620_000)
    with pytest.raises(ValueError, match="whole window"):
        compared_ok(whole | {"first_report_sim_ms": 1_620_001}, 1_620_001)
    with pytest.raises(ValueError, match="future"):
        compared_ok(whole, 1_619_999)


@pytest.mark.parametrize("code", RULES)
def test_a_smaller_limit_keeps_the_reports_that_the_rule_needs(code: str) -> None:
    after, needed = RULES[code]
    found = (1500 + after + needed) * 1000
    reports = _download(code, (1500, 2000), end=found // 1000)
    small = P.model_copy(update={"evidence_sample_limit": 4})
    (finding,) = evaluate(reports, small, found).findings
    named = [r for r in reports if r.source_sequence in finding.sample_refs]
    assert len(named) <= 4
    assert follows(code, "FINDING_OPENED", None, named, found, small)[0]


@pytest.mark.parametrize("code", RULES)
def test_a_checkpoint_at_any_second_of_the_window_changes_nothing(code: str) -> None:
    after, needed = RULES[code]
    found = 300 + after + needed
    reports = _download(code, (300, 300 + after + needed + 60), end=found + 100)
    whole = normalize_result(evaluate(reports, P, (found + 100) * 1000))
    engine = DiagnosticEngine(P)
    for second in range(0, found + 101):
        delivered = [r for r in reports if r.delivered_sim_ms <= second * 1000]
        result = engine.evaluate(delivered, second * 1000)
        if second >= 300:
            # As after a killed server: only what is stored goes on.
            engine = DiagnosticEngine.restore(
                P,
                engine.export_memory().model_dump(mode="json"),
                delivered,
                [f.model_dump(mode="json") for f in result.findings],
                [e.model_dump(mode="json") for e in result.events],
            )
    assert normalize_result(result) == whole


def _random_runs() -> list[list[ObservedSnapshot]]:
    simulated = [HeadlessRunner(random_config(i), policy=P).run().observations for i in range(40)]
    # Rare, so they are named: a stall that goes on after a silence (two runs), and a display
    # that falls behind with two reports that arrive in the same second.
    rare = [random_stream(296), random_stream(430), random_stream(1071)]
    return [*map(list, simulated), *(random_stream(i) for i in range(60)), *rare]


def test_random_runs_every_entry_of_every_rule_follows_and_no_conclusion_moved() -> None:
    results, seen = [], set()
    for reports in _random_runs():
        end = max((r.delivered_sim_ms for r in reports), default=0) + 700_000
        result = evaluate(reports, P, end)
        assert problems(result, reports, P) == []
        seen |= {(e.code, e.event_type.value) for e in result.events}
        results.append(conclusions(result))
    # The runs are not empty: each rule opened, was suspended, went on and recovered.
    for code in RULES:
        for phase in ("OPENED", "SUSPENDED", "RESUMED", "RECOVERED"):
            assert (code, f"FINDING_{phase}") in seen, (code, phase)
    # Made with the engine before the choice of the reports changed.
    assert digest(results[:40])[:16] == "f61cc9807012728a"
    assert digest(results[40:100])[:16] == "55f0253df113a457"


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("healthy", "74d2d8c0d98e80ea"),
        ("actual_stall", "d0229ff8c1a2e739"),
        ("stale_display", "8f75cd1c6a05da82"),
        ("missing_telemetry", "6edb9001af1d549d"),
    ],
)
def test_the_conclusions_of_the_core_cases_are_those_of_before(case: str, expected: str) -> None:
    run = HeadlessRunner(core_config(case), policy=P).run()
    assert digest(conclusions(run.diagnostics))[:16] == expected
    assert problems(run.diagnostics, run.observations, P) == []


def test_an_open_finding_names_what_supports_it_now() -> None:
    checked = dict.fromkeys(RULES, 0)
    for reports in _random_runs()[::4]:
        engine = DiagnosticEngine(P)
        for now in range(0, max((r.delivered_sim_ms for r in reports), default=0), 7000):
            result = engine.evaluate([r for r in reports if r.delivered_sim_ms <= now], now)
            for finding in result.findings:
                supported = finding.last_seen_sim_ms == now and finding.code in RULES
                if finding.status is FindingStatus.OPEN and supported:
                    assert present_problems(finding, reports, now, P) == [], (finding.code, now)
                    checked[finding.code] += 1
    assert min(checked.values()) > 20, checked
