"""K4 regressions: the headless runner requires a heartbeat matching its policy profile."""

from __future__ import annotations

import pytest

from ota_sim.composition.headless import HeadlessRunner
from ota_sim.diagnostics.contracts import FindingStatus
from ota_sim.diagnostics.engine import evaluate
from ota_sim.diagnostics.policy import load_policy_v1
from ota_sim.observation.contracts import OtaStage
from ota_sim.simulation.scenarios import core_config


@pytest.mark.parametrize(
    ("heartbeat_ms", "expected_heartbeat_ms"),
    [(6000, 5000), (10000, 5000)],
    ids=["6000-vs-default-5000", "10000-vs-default-5000"],
)
def test_k4_1_default_policy_refuses_mismatched_heartbeat_naming_both_values(
    heartbeat_ms: int, expected_heartbeat_ms: int
) -> None:
    config = core_config("actual_stall").model_copy(update={"heartbeat_ms": heartbeat_ms})
    assert config.heartbeat_ms == heartbeat_ms
    assert load_policy_v1().expected_heartbeat_ms == expected_heartbeat_ms

    with pytest.raises(ValueError) as excinfo:
        HeadlessRunner(config).run()

    message = str(excinfo.value)
    assert f"heartbeat_ms={heartbeat_ms}" in message
    assert f"expected_heartbeat_ms={expected_heartbeat_ms}" in message


@pytest.mark.parametrize("heartbeat_ms", [6000, 10000])
def test_k4_1_mismatched_heartbeat_is_refused_at_construction(heartbeat_ms: int) -> None:
    config = core_config("actual_stall").model_copy(update={"heartbeat_ms": heartbeat_ms})
    with pytest.raises(ValueError):
        HeadlessRunner(config)


@pytest.mark.parametrize("heartbeat_ms", [5000, 6000])
def test_k4_1_ten_second_policy_refuses_5000_and_6000_heartbeats(heartbeat_ms: int) -> None:
    policy = load_policy_v1().model_copy(
        update={"expected_heartbeat_ms": 10_000, "profile": "heartbeat-10000"}
    )
    config = core_config("actual_stall").model_copy(update={"heartbeat_ms": heartbeat_ms})
    with pytest.raises(ValueError) as excinfo:
        HeadlessRunner(config, policy=policy)

    message = str(excinfo.value)
    assert f"heartbeat_ms={heartbeat_ms}" in message
    assert "expected_heartbeat_ms=10000" in message


def test_k4_2_matching_ten_second_profile_opens_stall_at_520_ends_at_700() -> None:
    default_policy = load_policy_v1()
    policy = default_policy.model_copy(
        update={"expected_heartbeat_ms": 10_000, "profile": "heartbeat-10000"}
    )
    assert policy.policy_hash != default_policy.policy_hash
    assert policy.telemetry_stale_after_ms == 30_000

    config = core_config("actual_stall").model_copy(update={"heartbeat_ms": 10_000})
    result = HeadlessRunner(config, policy=policy).run()

    t0 = config.download_start_sim_ms()
    assert t0 == 40_000
    assert result.config.heartbeat_ms == 10_000
    assert result.policy.expected_heartbeat_ms == 10_000
    assert result.diagnostics.finding("TELEMETRY_STALE") is None

    stall = result.diagnostics.finding("DOWNLOAD_STALLED")
    assert stall is not None
    assert stall.first_seen_sim_ms == t0 + 400_000
    assert stall.detected_sim_ms == t0 + 520_000
    assert stall.resolved_sim_ms == t0 + 700_000
    assert stall.status is FindingStatus.ENDED_UNRESOLVED
    assert stall.resolution.value == "ENDED_UNRESOLVED"
    assert result.final_state.stage is OtaStage.FAILED
    assert result.final_state.sim_ms == t0 + 700_000
    assert result.diagnostics.summary.value == "CONFIRMED_FAILURE"
    assert [
        (event.event_type.value, event.sim_ms)
        for event in result.diagnostics.events
        if event.code == "DOWNLOAD_STALLED"
    ] == [
        ("FINDING_OPENED", t0 + 520_000),
        ("FINDING_ENDED_UNRESOLVED", t0 + 700_000),
    ]

    before = evaluate(result.observations, policy, t0 + 519_000)
    assert before.finding("DOWNLOAD_STALLED") is None
    opened = evaluate(result.observations, policy, t0 + 520_000)
    assert opened.finding("DOWNLOAD_STALLED").status is FindingStatus.OPEN
    still_open = evaluate(result.observations, policy, t0 + 699_000)
    assert still_open.finding("DOWNLOAD_STALLED").status is FindingStatus.OPEN
