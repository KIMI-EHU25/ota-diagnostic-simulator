"""Returned diagnostic results stay read-only however a caller handles them.

A result, finding, evidence history entry or event may be read, dumped, copied,
deep-copied or pickled. None of those paths may change the engine, another
result or a later evaluation, and every dump keeps plain-dict compared values.
"""

from __future__ import annotations

import copy
import hashlib
import pickle
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from ota_sim.composition.headless import HeadlessRunner
from ota_sim.diagnostics.contracts import (
    DiagnosticEventType,
    DiagnosticResult,
    Finding,
    FindingEvidence,
    FrozenValues,
)
from ota_sim.diagnostics.engine import DiagnosticEngine, evaluate, normalize_result
from ota_sim.diagnostics.policy import load_policy_v1
from ota_sim.observation.contracts import ObservedSnapshot
from ota_sim.simulation.scenarios import CORE_CASES, core_config
from tests.helpers import snap

POLICY = load_policy_v1()
REPORT_MS = 600_000
LATER_MS = 640_000
CORE_HASHES = {
    "healthy": "3fc2b6bf8bfa4c4b",
    "actual_stall": "a12a5918a9717092",
    "stale_display": "d0031a6846b1e684",
    "missing_telemetry": "d841325f1efcec0a",
}


@pytest.fixture(scope="module")
def stall_observations() -> list[ObservedSnapshot]:
    return list(HeadlessRunner(core_config("actual_stall")).run().observations)


@pytest.fixture(scope="module")
def later_result(stall_observations: list[ObservedSnapshot]) -> DiagnosticResult:
    return evaluate(stall_observations, POLICY, LATER_MS)


def _assert_result_is_read_only(result: DiagnosticResult) -> None:
    for finding in result.findings:
        assert type(finding.compared_values) is FrozenValues
        with pytest.raises(TypeError):
            finding.compared_values["retained_bytes"] = 1
        for evidence in finding.evidence_history:
            assert type(evidence.compared_values) is FrozenValues
            with pytest.raises(TypeError):
                evidence.compared_values["retained_bytes"] = 1
    for event in result.events:
        assert type(event.evidence.compared_values) is FrozenValues
        with pytest.raises(TypeError):
            event.evidence.compared_values["retained_bytes"] = 1


def _finding_compared_values(result: DiagnosticResult) -> Any:
    return result.findings[0].compared_values


def _evidence_history_compared_values(result: DiagnosticResult) -> Any:
    return result.findings[0].evidence_history[0].compared_values


def _event_evidence_compared_values(result: DiagnosticResult) -> Any:
    return result.events[0].evidence.compared_values


def _deep_copied_finding_compared_values(result: DiagnosticResult) -> Any:
    return copy.deepcopy(result).findings[0].compared_values


REACHES = (
    pytest.param(_finding_compared_values, id="finding-compared-values"),
    pytest.param(_evidence_history_compared_values, id="evidence-history-compared-values"),
    pytest.param(_event_evidence_compared_values, id="event-evidence-compared-values"),
    pytest.param(_deep_copied_finding_compared_values, id="deep-copied-result"),
)
Reach = Callable[[DiagnosticResult], Any]


@pytest.mark.parametrize("reach", REACHES)
def test_attempting_to_change_a_returned_value_leaves_other_results_untouched(
    stall_observations: list[ObservedSnapshot],
    later_result: DiagnosticResult,
    reach: Reach,
) -> None:
    engine = DiagnosticEngine(POLICY)
    result = engine.evaluate(stall_observations, REPORT_MS)
    before = normalize_result(result)
    same_time = engine.evaluate(stall_observations, REPORT_MS)
    target = reach(result)
    assert type(target) is FrozenValues
    with pytest.raises(TypeError):
        target["retained_bytes"] = 1
    assert normalize_result(result) == before
    assert normalize_result(same_time) == before
    assert normalize_result(engine.evaluate(stall_observations, LATER_MS)) == normalize_result(
        later_result
    )


def _assign(values: Any) -> None:
    values["retained_bytes"] = 1


def _delete(values: Any) -> None:
    del values["retained_bytes"]


def _clear(values: Any) -> None:
    values.clear()


def _pop(values: Any) -> None:
    values.pop("retained_bytes")


def _popitem(values: Any) -> None:
    values.popitem()


def _setdefault(values: Any) -> None:
    values.setdefault("retained_bytes", 1)


def _update(values: Any) -> None:
    values.update({"retained_bytes": 1})


def _merge(values: Any) -> None:
    values |= {"retained_bytes": 1}


def _reinitialise(values: Any) -> None:
    values.__init__({"retained_bytes": 1})


MUTATIONS: tuple[Callable[[Any], None], ...] = (
    _assign,
    _delete,
    _clear,
    _pop,
    _popitem,
    _setdefault,
    _update,
    _merge,
    _reinitialise,
)


@pytest.mark.parametrize("mutate", MUTATIONS, ids=[mutation.__name__ for mutation in MUTATIONS])
def test_every_mutation_of_returned_compared_values_is_refused(
    stall_observations: list[ObservedSnapshot],
    later_result: DiagnosticResult,
    mutate: Callable[[Any], None],
) -> None:
    engine = DiagnosticEngine(POLICY)
    result = engine.evaluate(stall_observations, REPORT_MS)
    before = normalize_result(result)
    targets = [
        result.findings[0].compared_values,
        result.findings[0].evidence_history[0].compared_values,
        result.events[0].evidence.compared_values,
    ]
    for values in targets:
        assert isinstance(values, FrozenValues)
        with pytest.raises(TypeError):
            mutate(values)
    assert normalize_result(result) == before
    assert normalize_result(engine.evaluate(stall_observations, REPORT_MS)) == before
    assert normalize_result(engine.evaluate(stall_observations, LATER_MS)) == normalize_result(
        later_result
    )


def _dumped_compared_values(payload: dict[str, Any]) -> Iterator[dict[str, Any]]:
    for finding in payload["findings"]:
        yield finding["compared_values"]
        for evidence in finding["evidence_history"]:
            yield evidence["compared_values"]
    for event in payload["events"]:
        yield event["evidence"]["compared_values"]


@pytest.mark.parametrize("mode", ["python", "json"])
def test_dumped_compared_values_are_plain_dicts(later_result: DiagnosticResult, mode: str) -> None:
    before = normalize_result(later_result)
    payload = later_result.model_dump(mode=mode)
    compared = list(_dumped_compared_values(payload))
    assert compared
    assert all(type(values) is dict for values in compared)
    for values in compared:
        values["retained_bytes"] = -1
        values["unexpected"] = True
    assert normalize_result(later_result) == before


def test_python_and_json_dumps_show_the_same_compared_values(
    later_result: DiagnosticResult,
) -> None:
    python_values = list(_dumped_compared_values(later_result.model_dump()))
    json_values = list(_dumped_compared_values(later_result.model_dump(mode="json")))
    assert python_values == json_values
    assert python_values[0] == dict(later_result.findings[0].compared_values)


def test_round_tripped_dumps_return_read_only_values(later_result: DiagnosticResult) -> None:
    for rebuilt in (
        DiagnosticResult.model_validate(later_result.model_dump()),
        DiagnosticResult.model_validate_json(later_result.model_dump_json()),
    ):
        assert normalize_result(rebuilt) == normalize_result(later_result)
        _assert_result_is_read_only(rebuilt)


def _first_finding(result: DiagnosticResult) -> Finding:
    return result.findings[0]


def _first_history_evidence(result: DiagnosticResult) -> FindingEvidence:
    return result.findings[0].evidence_history[0]


MODEL_COPY_SOURCES = (
    pytest.param(_first_finding, id="finding"),
    pytest.param(_first_history_evidence, id="evidence"),
)


@pytest.mark.parametrize("source", MODEL_COPY_SOURCES)
def test_model_copy_with_plain_compared_values_returns_a_read_only_snapshot(
    later_result: DiagnosticResult,
    source: Callable[[DiagnosticResult], Finding | FindingEvidence],
) -> None:
    original = source(later_result)
    given = {"retained_bytes": 7, "custom": "value"}
    copied = original.model_copy(update={"compared_values": given})
    assert type(copied.compared_values) is FrozenValues
    assert dict(copied.compared_values) == {"retained_bytes": 7, "custom": "value"}
    given["retained_bytes"] = 8
    assert copied.compared_values["retained_bytes"] == 7
    with pytest.raises(TypeError):
        copied.compared_values["retained_bytes"] = 1
    assert copied.compared_values is not original.compared_values


def test_evidence_without_compared_values_still_gets_a_read_only_mapping() -> None:
    evidence = FindingEvidence(
        phase=DiagnosticEventType.FINDING_OPENED, sim_ms=0, threshold="explained threshold"
    )
    assert type(evidence.compared_values) is FrozenValues
    with pytest.raises(TypeError):
        evidence.compared_values["retained_bytes"] = 1


def test_deep_model_copy_returns_read_only_values(later_result: DiagnosticResult) -> None:
    finding = later_result.findings[0]
    copied = finding.model_copy(deep=True)
    assert type(copied.compared_values) is FrozenValues
    with pytest.raises(TypeError):
        copied.compared_values["retained_bytes"] = 1
    assert all(
        type(evidence.compared_values) is FrozenValues for evidence in copied.evidence_history
    )


def test_model_copy_refreezes_plain_evidence_history_entries(
    later_result: DiagnosticResult,
) -> None:
    finding = later_result.findings[0]
    raw = [evidence.model_dump() for evidence in finding.evidence_history]
    copied = finding.model_copy(update={"evidence_history": raw})
    assert all(type(item) is FindingEvidence for item in copied.evidence_history)
    assert all(type(item.compared_values) is FrozenValues for item in copied.evidence_history)
    raw[0]["compared_values"]["retained_bytes"] = -1
    assert copied.evidence_history[0].compared_values == finding.evidence_history[0].compared_values


def _pickle_round_trip(result: DiagnosticResult) -> DiagnosticResult:
    return pickle.loads(pickle.dumps(result))


CLONERS = (
    pytest.param(copy.copy, id="copy"),
    pytest.param(copy.deepcopy, id="deepcopy"),
    pytest.param(_pickle_round_trip, id="pickle"),
)


@pytest.mark.parametrize("clone", CLONERS)
def test_copies_of_a_result_remain_read_only(
    later_result: DiagnosticResult,
    clone: Callable[[DiagnosticResult], DiagnosticResult],
) -> None:
    before = normalize_result(later_result)
    copied = clone(later_result)
    assert normalize_result(copied) == before
    _assert_result_is_read_only(copied)
    assert normalize_result(later_result) == before


def test_copies_and_pickled_compared_values_remain_read_only(
    later_result: DiagnosticResult,
) -> None:
    values = later_result.findings[0].compared_values
    for cloned in (copy.copy(values), copy.deepcopy(values), pickle.loads(pickle.dumps(values))):
        assert type(cloned) is FrozenValues
        assert cloned == values
        with pytest.raises(TypeError):
            cloned["retained_bytes"] = 1
    assert dict(values) == dict(later_result.findings[0].compared_values)


def test_compared_values_copy_returns_an_independent_plain_dict(
    later_result: DiagnosticResult,
) -> None:
    values = later_result.findings[0].compared_values
    before = dict(values)
    copied = values.copy()
    assert type(copied) is dict
    copied["retained_bytes"] = 1
    assert dict(values) == before
    assert dict(later_result.findings[0].compared_values) == before


def _stall_with_heartbeat_gap() -> list[ObservedSnapshot]:
    stalled = [
        snap(index + 1, t, retained=0, displayed=0, throughput=0)
        for index, t in enumerate(range(0, 120_001, 5000))
    ]
    return [
        *stalled,
        snap(26, 150_000, retained=100, displayed="0.00001", throughput="10"),
        snap(27, 155_000, retained=200, displayed="0.00002", throughput="10"),
        snap(28, 160_000, retained=300, displayed="0.00003", throughput="10"),
    ]


def test_findings_rebuilt_by_engine_copies_stay_read_only() -> None:
    observations = _stall_with_heartbeat_gap()
    engine = DiagnosticEngine(POLICY)
    for at_ms in (120_000, 135_000, 155_000, 160_000):
        result = engine.evaluate(observations, at_ms)
        assert result.findings
        _assert_result_is_read_only(result)
    final = engine.evaluate(observations, 160_000)
    fresh = evaluate(observations, POLICY, 160_000)
    assert normalize_result(final) == normalize_result(fresh)
    stall = final.finding("DOWNLOAD_STALLED")
    assert stall is not None
    assert [evidence.phase.value for evidence in stall.evidence_history] == [
        "FINDING_OPENED",
        "FINDING_SUSPENDED",
        "FINDING_RECOVERED",
    ]


@pytest.mark.parametrize("case", CORE_CASES)
def test_core_case_result_hash_is_unchanged(case: str) -> None:
    diagnostics = HeadlessRunner(core_config(case)).run().diagnostics
    digest = hashlib.sha256(normalize_result(diagnostics).encode("utf-8")).hexdigest()[:16]
    assert digest == CORE_HASHES[case]
