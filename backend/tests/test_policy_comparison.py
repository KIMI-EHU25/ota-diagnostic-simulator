"""policy 1.0.0 and 1.1.0 differ only in the written list of allowed facts."""

from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
from multiprocessing import get_context

from ota_sim.composition.headless import HeadlessRunner
from ota_sim.diagnostics.engine import evaluate
from ota_sim.diagnostics.policy import load_policy_v1, load_policy_v1_1
from ota_sim.simulation.scenarios import CORE_CASES, core_config

OLD = load_policy_v1()
NEW = load_policy_v1_1()


def _assert_only_allowed_finding_differences(old_result, new_result) -> None:
    old = old_result.model_dump(mode="json")
    new = new_result.model_dump(mode="json")
    assert old["evaluation_sim_ms"] == new["evaluation_sim_ms"]
    assert old["summary"] == new["summary"]
    assert old["summary_detail"] == new["summary_detail"]
    assert old["summary_evidence_grade"] == new["summary_evidence_grade"]
    assert old["fresh_valid_samples"] == new["fresh_valid_samples"]
    assert old["assessment"] == new["assessment"]
    assert old["checks"] == new["checks"]
    assert old["suspended"] == new["suspended"]
    assert old["events"] == new["events"]
    assert [f["occurrence_id"] for f in old["findings"]] == [
        f["occurrence_id"] for f in new["findings"]
    ]
    for before, after in zip(old["findings"], new["findings"], strict=True):
        assert before["code"] == after["code"]
        changed = {key for key in before if before[key] != after[key]}
        if before["code"] == "DOWNLOAD_STALLED":
            assert changed == {
                "policy_version",
                "policy_hash",
                "uncertainty",
                "suggested_next_check",
            }, (before["occurrence_id"], changed)
        else:
            assert changed == {"policy_version", "policy_hash"}, (
                before["occurrence_id"],
                changed,
            )
        # Everything except the written list is identical, including times and numbers.
        for key in (
            "status",
            "first_seen_sim_ms",
            "detected_sim_ms",
            "last_seen_sim_ms",
            "resolved_sim_ms",
            "resolution",
            "severity",
            "classification",
            "evidence_grade",
            "compared_values",
            "sample_refs",
            "threshold",
            "evidence_history",
        ):
            assert before[key] == after[key], (before["occurrence_id"], key)


def _assert_only_allowed_policy_differences(old, new) -> None:
    """The same written list, at the policy level: version, hash, two stall texts, new rule."""

    assert old.version == "1.0.0" and new.version == "1.1.0"
    assert old.policy_hash != new.policy_hash
    for field in ("schema_version", "policy_id", "profile"):
        assert getattr(old, field) == getattr(new, field)
    for field in (
        "expected_heartbeat_ms",
        "telemetry_stale_after_heartbeats",
        "telemetry_recovery_samples",
        "download_stalled_after_ms",
        "throughput_low_window_ms",
        "throughput_low_lt_mbps",
        "throughput_low_sustained_ms",
        "throughput_recovery_gte_mbps",
        "throughput_recovery_sustained_ms",
        "progress_mismatch_gt_pp",
        "progress_mismatch_sustained_ms",
        "progress_mismatch_clear_lte_pp",
        "progress_mismatch_clear_sustained_ms",
        "finding_cooldown_ms",
        "excessive_retries_window_ms",
        "excessive_retries_gt",
        "excessive_retries_clear_quiet_ms",
        "evidence_sample_limit",
    ):
        assert getattr(old, field) == getattr(new, field), field
    assert set(new.rules) == set(old.rules) | {"VERIFICATION_FAILED"}
    for code in old.rules:
        if code == "DOWNLOAD_STALLED":
            assert old.rules[code].severity == new.rules[code].severity
            assert old.rules[code].classification == new.rules[code].classification
            assert old.rules[code].evidence_grade == new.rules[code].evidence_grade
            assert old.rules[code].suggested_next_check != new.rules[code].suggested_next_check
            assert old.rules[code].uncertainty != new.rules[code].uncertainty
        else:
            assert old.rules[code] == new.rules[code], code


def _assert_same_result(old_result, new_result) -> None:
    _assert_only_allowed_finding_differences(old_result, new_result)


def test_assessment_policy_1_0_and_1_1_differ_only_in_the_written_list():
    _assert_only_allowed_policy_differences(OLD, NEW)


def test_assessment_four_core_cases_agree_between_policies():
    for case in CORE_CASES:
        config = core_config(case)
        old_run = HeadlessRunner(config, policy=OLD).run()
        new_run = HeadlessRunner(config, policy=NEW).run()
        # The simulation is policy-independent; only the diagnostic answer is compared.
        assert old_run.observations == new_run.observations
        assert old_run.observed_outcome == new_run.observed_outcome
        _assert_same_result(old_run.diagnostics, new_run.diagnostics)


def _compare_batch_case(index: int) -> int:
    case = CORE_CASES[index % len(CORE_CASES)]
    config = core_config(case).model_copy(
        update={"vehicle_id": f"SYN-VEH-{index + 1:03d}", "seed": 1000 + index}
    )
    old_run = HeadlessRunner(config, policy=OLD).run()
    new_run_obs = old_run.observations
    new_result = evaluate(new_run_obs, NEW, old_run.diagnostics.evaluation_sim_ms)
    assert new_run_obs  # the simulation itself is policy-independent
    _assert_same_result(old_run.diagnostics, new_result)
    return index


def test_assessment_200_batch_sessions_agree_between_policies():
    """The same 200 sessions as run_batch: same facts under both packaged policies."""

    with ProcessPoolExecutor(max_workers=6, mp_context=get_context("fork")) as pool:
        results = list(pool.map(_compare_batch_case, range(200)))
    assert results == list(range(200))


def test_assessment_policy_comparison_covers_every_finding_type_present_in_batch():
    """The 200-session comparison must actually exercise more than healthy runs."""

    old_codes: set[str] = set()
    for index in range(8):
        case = CORE_CASES[index % len(CORE_CASES)]
        config = core_config(case).model_copy(
            update={"vehicle_id": f"SYN-VEH-{index + 1:03d}", "seed": 1000 + index}
        )
        run = HeadlessRunner(config, policy=OLD).run()
        old_codes.update(f.code for f in run.diagnostics.findings)
    assert {"DOWNLOAD_STALLED", "PROGRESS_REPORTING_MISMATCH", "TELEMETRY_STALE"} <= old_codes
    assert "VERIFICATION_FAILED" not in old_codes
