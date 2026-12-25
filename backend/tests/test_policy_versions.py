"""policy 1.1.0: hashes, exact texts, the new rule and the written diff."""

from __future__ import annotations

import hashlib

import pytest

from ota_sim.diagnostics.contracts import (
    FindingClassification,
    Severity,
)
from ota_sim.diagnostics.policy import (
    DiagnosticPolicy,
    load_default_policy,
    load_policy_by_hash,
    load_policy_v1,
    load_policy_v1_1,
    policy_from_stored,
    seed_policies,
)

HASH_1_0 = "a3f4b7dd72a2d75b883e5e927aa718a581679bce4f6040053d6646df774db472"
HASH_1_1 = "1f81c4333df26fd1ed7f2272521a67bb1628ed5e629deabe543a4d88bd534747"

STALL_UNCERTAINTY = (
    "No new bytes were reported for the stated time. The reports do not show whether the "
    "transfer stopped or the vehicle is busy with work that it does not report. No network, "
    "server, vehicle or regional cause is identified."
)
STALL_NEXT_CHECK = (
    "Check whether the vehicle reports another stage or any other activity. Confirm fresh "
    "telemetry, check the vehicle Wi-Fi signal and local internet link, then observe whether "
    "retained bytes advance on the next two reports."
)


def test_assessment_policy_versions_hashes_and_packaged_default():
    old, new = load_policy_v1(), load_policy_v1_1()
    assert (old.version, old.policy_hash) == ("1.0.0", HASH_1_0)
    assert (new.version, new.policy_hash) == ("1.1.0", HASH_1_1)
    assert load_default_policy() is new
    assert tuple(seed_policies()) == (old, new)
    assert load_policy_by_hash(HASH_1_0) is old
    assert load_policy_by_hash(HASH_1_1) is new
    assert load_policy_by_hash("0" * 64) is None


def test_assessment_policy_hash_is_sha256_of_canonical_json():
    for policy in seed_policies():
        assert policy.policy_hash == hashlib.sha256(policy.canonical_json().encode()).hexdigest()
        round_tripped = DiagnosticPolicy.model_validate_json(policy.canonical_json())
        assert round_tripped.policy_hash == policy.policy_hash
        assert round_tripped.version == policy.version


def test_assessment_policy_1_1_0_stall_texts_are_exact():
    old, new = load_policy_v1(), load_policy_v1_1()
    rule = new.rules["DOWNLOAD_STALLED"]
    assert rule.uncertainty == STALL_UNCERTAINTY
    assert rule.suggested_next_check == STALL_NEXT_CHECK
    assert rule.uncertainty != old.rules["DOWNLOAD_STALLED"].uncertainty
    assert rule.suggested_next_check != old.rules["DOWNLOAD_STALLED"].suggested_next_check
    # New text starts with the new first check and keeps the present text after it.
    assert rule.suggested_next_check.startswith(
        "Check whether the vehicle reports another stage or any other activity. "
    )
    assert rule.suggested_next_check.endswith(old.rules["DOWNLOAD_STALLED"].suggested_next_check)


def test_assessment_policy_1_1_0_adds_only_verification_failed_rule():
    old, new = load_policy_v1(), load_policy_v1_1()
    assert set(old.rules) == {
        "TELEMETRY_STALE",
        "DOWNLOAD_STALLED",
        "NETWORK_THROUGHPUT_LOW",
        "PROGRESS_REPORTING_MISMATCH",
        "EXCESSIVE_RETRIES",
    }
    assert set(new.rules) == set(old.rules) | {"VERIFICATION_FAILED"}
    rule = new.rules["VERIFICATION_FAILED"]
    assert rule.severity is Severity.CRITICAL
    assert rule.classification is FindingClassification.OBSERVED_SYMPTOM
    assert rule.evidence_grade.value == "STRONG"
    assert rule.uncertainty and rule.suggested_next_check
    assert "VERIFICATION_FAILED" not in old.rules


def test_assessment_written_list_of_allowed_policy_differences():
    """Only the written list may differ between 1.0.0 and 1.1.0."""

    old, new = load_policy_v1(), load_policy_v1_1()
    differences: set[tuple[str, str]] = set()
    for field in DiagnosticPolicy.model_fields:
        if field == "rules":
            continue
        if getattr(old, field) != getattr(new, field):
            differences.add(("policy", field))
    if old.policy_hash != new.policy_hash:
        differences.add(("policy", "hash"))
    for code in old.rules:
        old_rule, new_rule = old.rules[code].model_dump(), new.rules[code].model_dump()
        for field in old_rule:
            if old_rule[field] != new_rule[field]:
                differences.add((code, field))
    for code in set(new.rules) - set(old.rules):
        differences.add((code, "new rule"))
    assert differences == {
        ("policy", "version"),
        ("policy", "hash"),
        ("DOWNLOAD_STALLED", "uncertainty"),
        ("DOWNLOAD_STALLED", "suggested_next_check"),
        ("VERIFICATION_FAILED", "new rule"),
    }


def test_assessment_policy_from_stored_checks_text_hash_and_version():
    old, new = load_policy_v1(), load_policy_v1_1()
    for policy in (old, new):
        restored = policy_from_stored(policy.policy_hash, policy.version, policy.canonical_json())
        assert restored == policy
    # Damaged text, another text under the hash, or the wrong version is refused.
    with pytest.raises(ValueError):
        policy_from_stored(old.policy_hash, old.version, old.canonical_json() + " ")
    with pytest.raises(ValueError):
        policy_from_stored(new.policy_hash, new.version, old.canonical_json())
    with pytest.raises(ValueError):
        policy_from_stored(old.policy_hash, "9.9.9", old.canonical_json())
    with pytest.raises(ValueError):
        policy_from_stored(old.policy_hash, old.version, "{not json")
