"""Policy immutability: a loaded DiagnosticPolicy cannot change after loading.

Public mutations of the policy, its rules mapping or the dict it was built from
must be refused, and the cached default profile must keep its hash and rules.
"""

from __future__ import annotations

import copy
import pickle
from collections.abc import Callable, Iterator, Mapping
from typing import Any

import pytest
from pydantic import ValidationError
from pydantic.warnings import PydanticDeprecatedSince20

from ota_sim.composition.headless import HeadlessRunner
from ota_sim.diagnostics.contracts import Severity
from ota_sim.diagnostics.policy import (
    KNOWN_RULE_CODES,
    DiagnosticPolicy,
    load_policy_v1,
)
from ota_sim.simulation.scenarios import core_config

HASH = "a3f4b7dd72a2d75b883e5e927aa718a581679bce4f6040053d6646df774db472"
STALL = "DOWNLOAD_STALLED"
STALE = "TELEMETRY_STALE"

Mutator = Callable[[DiagnosticPolicy], object]
Builder = Callable[[DiagnosticPolicy], DiagnosticPolicy]


def _fields(policy: DiagnosticPolicy) -> dict[str, Any]:
    """Return a policy's current field values."""
    return {name: getattr(policy, name) for name in DiagnosticPolicy.model_fields}


def _attempt(action: Callable[[DiagnosticPolicy], object], policy: DiagnosticPolicy) -> str:
    try:
        action(policy)
    except (TypeError, AttributeError, ValueError):
        return "refused"
    return "accepted"


@pytest.fixture(autouse=True)
def _guard_default_policy_cache() -> Iterator[None]:
    """Give each test a fresh cached default and prove it was left unchanged."""
    load_policy_v1.cache_clear()
    cached = load_policy_v1()
    yield
    current = load_policy_v1()
    if current.policy_hash != HASH or current is not cached:
        # Never let an unexpected success poison tests that follow.
        load_policy_v1.cache_clear()
        load_policy_v1()
    assert current is cached, "the test replaced or evicted the cached default policy"
    assert current.policy_hash == HASH, "the test left a changed policy in the cache"
    assert current.rules[STALL].severity is Severity.HIGH
    assert load_policy_v1.cache_info().currsize == 1


def put(policy: DiagnosticPolicy) -> None:
    policy.rules[STALL] = policy.rules[STALE]


def delete(policy: DiagnosticPolicy) -> None:
    del policy.rules[STALL]


def pop(policy: DiagnosticPolicy) -> None:
    policy.rules.pop(STALL)


def popitem(policy: DiagnosticPolicy) -> None:
    policy.rules.popitem()


def clear(policy: DiagnosticPolicy) -> None:
    policy.rules.clear()


def update(policy: DiagnosticPolicy) -> None:
    policy.rules.update({STALL: policy.rules[STALE]})


def setdefault(policy: DiagnosticPolicy) -> None:
    policy.rules.setdefault("NEW", policy.rules[STALE])


def merge(policy: DiagnosticPolicy) -> None:
    policy.rules.__ior__({STALL: policy.rules[STALE]})


def rule_field(policy: DiagnosticPolicy) -> None:
    policy.rules[STALL].severity = policy.rules[STALE].severity


def whole_mapping(policy: DiagnosticPolicy) -> None:
    policy.rules = {}


CHANGES: tuple[Mutator, ...] = (
    put,
    delete,
    pop,
    popitem,
    clear,
    update,
    setdefault,
    merge,
    rule_field,
    whole_mapping,
)


def _from_constructor(policy: DiagnosticPolicy) -> DiagnosticPolicy:
    return DiagnosticPolicy(**{**_fields(policy), "rules": dict(policy.rules)})


def _from_model_copy(policy: DiagnosticPolicy) -> DiagnosticPolicy:
    return policy.model_copy(update={"rules": dict(policy.rules)})


def _from_model_copy_of_another_field(policy: DiagnosticPolicy) -> DiagnosticPolicy:
    return policy.model_copy(update={"profile": "x"})


def _from_deep_model_copy(policy: DiagnosticPolicy) -> DiagnosticPolicy:
    return policy.model_copy(deep=True)


def _from_copy_deepcopy(policy: DiagnosticPolicy) -> DiagnosticPolicy:
    return copy.deepcopy(policy)


def _from_own_json(policy: DiagnosticPolicy) -> DiagnosticPolicy:
    return DiagnosticPolicy.model_validate_json(policy.canonical_json())


COPIES = (
    pytest.param(_from_constructor, id="constructor"),
    pytest.param(_from_model_copy, id="model_copy"),
    pytest.param(_from_model_copy_of_another_field, id="model_copy of another field"),
    pytest.param(_from_deep_model_copy, id="deep model_copy"),
    pytest.param(_from_copy_deepcopy, id="copy.deepcopy"),
    pytest.param(_from_own_json, id="from its own JSON"),
)


@pytest.mark.parametrize("change", CHANGES, ids=[change.__name__ for change in CHANGES])
def test_rules_mapping_and_policy_mutation_is_refused(change: Mutator) -> None:
    policy = load_policy_v1()
    assert _attempt(change, policy) == "refused"
    assert policy.policy_hash == HASH
    assert load_policy_v1() is policy
    assert load_policy_v1().policy_hash == HASH
    assert policy.rules[STALL].severity is Severity.HIGH


def test_default_policy_hash_is_unchanged() -> None:
    assert load_policy_v1().policy_hash == HASH


def test_constructor_does_not_share_the_given_rules_dict() -> None:
    policy = load_policy_v1()
    given = dict(policy.rules)
    built = DiagnosticPolicy(**{**_fields(policy), "rules": given})
    given[STALL] = given[STALE]
    assert built.policy_hash == HASH
    assert built.rules is not given
    assert built.rules[STALL].severity is Severity.HIGH


def test_model_copy_does_not_share_the_given_rules_dict() -> None:
    policy = load_policy_v1()
    given = dict(policy.rules)
    copied = policy.model_copy(update={"rules": given})
    given[STALL] = given[STALE]
    assert copied.policy_hash == HASH
    assert copied.rules is not given
    assert copied.rules[STALL].severity is Severity.HIGH


@pytest.mark.parametrize("build", COPIES)
def test_every_kind_of_copy_is_read_only(build: Builder) -> None:
    other = build(load_policy_v1())
    before = other.policy_hash
    assert _attempt(put, other) == "refused"
    assert other.policy_hash == before
    assert other.rules[STALL].severity is Severity.HIGH


def test_json_round_trip_keeps_the_hash() -> None:
    policy = load_policy_v1()
    round_tripped = DiagnosticPolicy.model_validate_json(policy.canonical_json())
    assert round_tripped.policy_hash == HASH
    assert round_tripped.canonical_json() == policy.canonical_json()


def test_dumped_rules_are_a_plain_dict() -> None:
    policy = load_policy_v1()
    dumped = policy.model_dump(mode="json")["rules"]
    assert type(dumped) is dict
    dumped[STALL] = dumped[STALE]
    assert policy.policy_hash == HASH

    plain = policy.model_dump()["rules"]
    assert type(plain) is dict
    plain[STALL] = plain[STALE]
    plain[STALL]["severity"] = "LOW"
    assert policy.policy_hash == HASH
    assert policy.rules[STALL].severity is Severity.HIGH


def test_a_missing_rule_is_still_refused() -> None:
    policy = load_policy_v1()
    missing = {code: rule for code, rule in policy.rules.items() if code != STALL}
    fields = {**_fields(policy), "rules": missing}

    def build(_: DiagnosticPolicy) -> DiagnosticPolicy:
        return DiagnosticPolicy(**fields)

    assert _attempt(build, policy) == "refused"
    with pytest.raises(ValidationError, match=f"missing rule metadata for {STALL}"):
        DiagnosticPolicy(**fields)
    assert policy.policy_hash == HASH


def test_a_later_session_keeps_the_stall_rule() -> None:
    policy = load_policy_v1()
    assert _attempt(put, policy) == "refused"
    finding = HeadlessRunner(core_config("actual_stall")).run().diagnostics.finding(STALL)
    assert finding is not None
    assert (finding.severity.value, finding.policy_hash) == ("HIGH", HASH)
    assert load_policy_v1() is policy


def test_attempted_mutations_leave_nothing_changed_in_the_cache() -> None:
    cached = load_policy_v1()
    for change in CHANGES:
        assert _attempt(change, cached) == "refused"
    assert load_policy_v1() is cached
    assert load_policy_v1().policy_hash == HASH
    assert set(load_policy_v1().rules) == set(KNOWN_RULE_CODES)
    assert load_policy_v1().rules[STALL].severity is Severity.HIGH


def test_rules_is_a_read_only_mapping_and_its_copy_is_a_plain_dict() -> None:
    policy = load_policy_v1()
    assert isinstance(policy.rules, Mapping)
    assert not isinstance(policy.rules, dict)
    copied = policy.rules.copy()
    assert type(copied) is dict
    copied[STALL] = copied[STALE]
    assert policy.policy_hash == HASH
    with pytest.raises(AttributeError):
        policy.rules.anything = "x"


def test_a_validated_copy_of_the_dumped_payload_does_not_alias_its_input() -> None:
    original = load_policy_v1()
    raw = original.model_dump(mode="json")
    rebuilt = DiagnosticPolicy.model_validate(raw)
    raw["profile"] = "changed"
    raw["rules"][STALL]["severity"] = "LOW"
    assert rebuilt.policy_hash == HASH
    assert rebuilt.rules[STALL].severity is Severity.HIGH


def test_copy_copy_and_pickle_round_trip_remain_read_only() -> None:
    policy = load_policy_v1()
    for clone in (copy.copy(policy), pickle.loads(pickle.dumps(policy))):
        assert _attempt(put, clone) == "refused"
        assert clone.policy_hash == HASH
        assert clone.rules[STALL].severity is Severity.HIGH


def test_model_construct_still_freezes_a_supplied_rules_mapping() -> None:
    policy = load_policy_v1()
    given = dict(policy.rules)
    built = DiagnosticPolicy.model_construct(**{**_fields(policy), "rules": given})
    given[STALL] = given[STALE]
    assert built.policy_hash == HASH
    assert _attempt(put, built) == "refused"


def test_model_construct_with_raw_rule_dicts_freezes_the_supplied_payload() -> None:
    policy = load_policy_v1()
    raw = copy.deepcopy(policy.model_dump())
    built = DiagnosticPolicy.model_construct(**raw)
    raw["rules"][STALL]["severity"] = raw["rules"][STALE]["severity"]
    assert built.policy_hash == HASH
    assert built.rules[STALL].severity is Severity.HIGH
    assert _attempt(put, built) == "refused"


def test_model_copy_refuses_a_rules_update_that_drops_a_required_rule() -> None:
    policy = load_policy_v1()
    missing = {code: rule for code, rule in policy.rules.items() if code != STALL}
    with pytest.raises(ValidationError, match=f"missing rule metadata for {STALL}"):
        policy.model_copy(update={"rules": missing})
    assert policy.policy_hash == HASH


def test_deep_model_copy_with_a_rules_update_still_copies_the_given_dict() -> None:
    policy = load_policy_v1()
    given = dict(policy.rules)
    copied = policy.model_copy(update={"rules": given}, deep=True)
    given[STALL] = given[STALE]
    assert copied.policy_hash == HASH
    assert _attempt(put, copied) == "refused"


@pytest.mark.parametrize("deep", [False, True], ids=["shallow", "deep"])
def test_copy_with_replaced_rules_is_read_only_and_does_not_alias_its_input(deep: bool) -> None:
    policy = load_policy_v1()
    given = dict(policy.rules)
    with pytest.warns(PydanticDeprecatedSince20):
        copied = policy.copy(update={"rules": given}, deep=deep)
    given[STALL] = given[STALE]
    assert copied.policy_hash == HASH
    assert copied.rules[STALL].severity is Severity.HIGH
    assert _attempt(put, copied) == "refused"
    assert policy.policy_hash == HASH


def test_copy_with_replaced_rules_refuses_a_missing_rule() -> None:
    policy = load_policy_v1()
    missing = {code: rule for code, rule in policy.rules.items() if code != STALL}
    with pytest.raises(ValidationError, match=f"missing rule metadata for {STALL}"):
        policy.copy(update={"rules": missing})
    assert policy.policy_hash == HASH


def test_copy_with_include_or_exclude_still_freezes_replaced_rules() -> None:
    policy = load_policy_v1()
    for options in ({"include": {"rules"}}, {"exclude": {"rules"}}):
        given = dict(policy.rules)
        with pytest.warns(PydanticDeprecatedSince20):
            copied = policy.copy(**options, update={"rules": given})
        given[STALL] = given[STALE]
        assert copied.rules[STALL].severity is Severity.HIGH
        assert _attempt(put, copied) == "refused"
    assert policy.policy_hash == HASH


def test_copy_with_include_keeps_the_deprecated_field_selection() -> None:
    policy = load_policy_v1()
    with pytest.warns(PydanticDeprecatedSince20):
        partial = policy.copy(include={"profile"})
    assert partial.profile == policy.profile
    assert "rules" not in partial.__dict__
