"""Checkpoint memory and restore for the simulation, delivery and diagnostic engines.

Each engine exports a strict versioned memory model and restores from that
model plus rows owned by the caller. The written inventories below are the
contract: every instance attribute names where its restored value comes from.
Adding an attribute to an engine without declaring its source fails the guards,
so a forgotten field cannot silently escape the complete-state comparisons.
"""

from __future__ import annotations

import dataclasses
import json
import random
from dataclasses import dataclass, field
from decimal import Decimal

import pytest
from pydantic import ValidationError

from ota_sim.diagnostics.contracts import DiagnosticResult
from ota_sim.diagnostics.engine import DiagnosticEngine
from ota_sim.diagnostics.memory import DiagnosticMemory
from ota_sim.diagnostics.policy import load_policy_v1
from ota_sim.observation.contracts import ObservationPayload, ObservedSnapshot, OtaStage
from ota_sim.observation.delivery import (
    DeliveryMemory,
    ObservationSequencer,
    SuppressionWindow,
    SuppressionWindowMemory,
)
from ota_sim.simulation.config import (
    CheckpointLoss,
    DisplayFreeze,
    Faults,
    NetworkOutage,
    SimulationConfig,
    TelemetrySuppression,
)
from ota_sim.simulation.edges import StageTransition
from ota_sim.simulation.engine import (
    RngState,
    SimulationEngine,
    SimulationMemory,
    SimulationState,
)
from tests.helpers import TARGET_VERSION, snap

POLICY = load_policy_v1()

# ---------------------------------------------------------------------------
# Written provenance of every instance attribute.
# ---------------------------------------------------------------------------

DIAGNOSTIC_ATTRIBUTE_SOURCES: dict[str, str] = {
    "policy": "restore argument: DiagnosticPolicy",
    "_last_evaluated_sim_ms": "checkpoint rule memory: last_evaluated_sim_ms",
    "_latest": "report rows: last accepted report",
    "_latest_heartbeat": "report rows: last accepted heartbeat report",
    "_last_heartbeat_delivered_sim_ms": (
        "report rows: delivered_sim_ms of the last accepted heartbeat"
    ),
    "_heartbeat_gap_sequences": "checkpoint rule memory: heartbeat_gap_sequences",
    "_source_gap_sequences": "checkpoint rule memory: source_gap_sequences",
    "_stale_generation": "checkpoint rule memory: stale_generation",
    "_last_accepted_stale_generation": ("checkpoint rule memory: last_accepted_stale_generation"),
    "_accepted": "report rows: accepted reports in delivery order",
    "_seen_delivery_sequences": "report rows: every processed source_sequence",
    "_max_accepted_sequence": "report rows: largest accepted source_sequence",
    "_max_accepted_source_sim_ms": "report rows: largest accepted source_sim_ms",
    "_fresh_epoch_start_sim_ms": "checkpoint rule memory: fresh_epoch_start_sim_ms",
    "_fresh_epoch_start_delivered_sim_ms": (
        "checkpoint rule memory: fresh_epoch_start_delivered_sim_ms"
    ),
    "_stale_recovery_count": "checkpoint rule memory: stale_recovery_count",
    "_stale_recovery_last_source_ms": ("checkpoint rule memory: stale_recovery_last_source_ms"),
    "_stale_recovery_first_source_ms": ("checkpoint rule memory: stale_recovery_first_source_ms"),
    "_stale_recovery_first_delivered_sim_ms": (
        "checkpoint rule memory: stale_recovery_first_delivered_sim_ms"
    ),
    "_findings": "finding rows: occurrence_id to Finding",
    "_active_occurrence": "finding rows: OPEN/SUSPENDED occurrence per code",
    "_occurrence_counts": "finding rows: number of finding rows per code",
    "_cooldown_until": "checkpoint rule memory: cooldown_until",
    "_evidence_reset_sim_ms": "checkpoint rule memory: evidence_reset_sim_ms",
    "_pending_start": "checkpoint rule memory: pending_start",
    "_low_recovery_start": "checkpoint rule memory: low_recovery_start",
    "_low_pattern_start_sim_ms": "checkpoint rule memory: low_pattern_start_sim_ms",
    "_mismatch_clear_start": "checkpoint rule memory: mismatch_clear_start",
    "_retry_quiet_reset_sim_ms": "checkpoint rule memory: retry_quiet_reset_sim_ms",
    "_retry_events": "checkpoint rule memory: retry_events",
    "_retry_event_sequences": "checkpoint rule memory: retry_event_sequences",
    "_retry_event_source_sims": "checkpoint rule memory: retry_event_source_sims",
    "_events": "event rows: DiagnosticEvent in event_index order",
    "_accepted_observation_count": "report rows: number of accepted reports",
    "_ignored_delivery_count": "report rows: ignored non-duplicate reports",
    "_failure_reason": "constructor: healthy engine; a failed engine cannot export memory",
}

SIMULATION_STATE_FIELD_SOURCES: dict[str, str] = {
    "sim_ms": "checkpoint simulation memory: sim_ms",
    "ticks": "checkpoint simulation memory: ticks",
    "stage": "checkpoint simulation memory: stage",
    "stage_elapsed_ms": "checkpoint simulation memory: stage_elapsed_ms",
    "download_started_sim_ms": "checkpoint simulation memory: download_started_sim_ms",
    "downloaded_bytes": "checkpoint simulation memory: downloaded_bytes",
    "transferred_bytes": "checkpoint simulation memory: transferred_bytes",
    "fractional_carry": "checkpoint simulation memory: fractional_carry (decimal text)",
    "retries": "checkpoint simulation memory: retries",
    "connected": "checkpoint simulation memory: connected",
    "installed_version": "checkpoint simulation memory: installed_version",
    "failure_reason": "checkpoint simulation memory: failure_reason",
    "completion_committed": "checkpoint simulation memory: completion_committed",
    "checkpoint_loss_index": "checkpoint simulation memory: checkpoint_loss_index",
    "network_outage_index": "checkpoint simulation memory: network_outage_index",
    "network_resume_sim_ms": "checkpoint simulation memory: network_resume_sim_ms",
    "retry_resume_sim_ms": "checkpoint simulation memory: retry_resume_sim_ms",
    "retrying": "checkpoint simulation memory: retrying",
    "connecting_target_ms": "checkpoint simulation memory: connecting_target_ms",
    "last_report_sim_ms": "checkpoint simulation memory: last_report_sim_ms",
    "last_report_retained_bytes": ("checkpoint simulation memory: last_report_retained_bytes"),
    "heartbeat_reports": "checkpoint simulation memory: heartbeat_reports",
    "transition_reports": "checkpoint simulation memory: transition_reports",
}

SIMULATION_ATTRIBUTE_SOURCES: dict[str, str] = {
    "config": "config: SimulationConfig argument",
    "state": "checkpoint simulation memory: every SimulationState field",
    "transitions": "transition rows: private.state_transitions in event order",
    "_checkpoint_losses": ("config: config.faults.checkpoint_losses sorted by at_retained_bytes"),
    "_network_outages": "config: config.faults.network_outages sorted by at_download_ms",
    "_started": "checkpoint simulation memory: started",
    "_initial_candidate": (
        "report rows: accepted t=0 report (source_sequence 1, source_sim_ms 0, "
        "heartbeat); never stored in memory"
    ),
}

SEQUENCER_ATTRIBUTE_SOURCES: dict[str, str] = {
    "last_sequence": "checkpoint delivery memory: last_sequence",
    "delivered_count": "checkpoint delivery memory: delivered_count",
    "suppressed_count": "checkpoint delivery memory: suppressed_count",
    "delivery_window": "checkpoint delivery memory: delivery_window",
}

SUPPRESSION_WINDOW_FIELD_SOURCES: dict[str, str] = {
    "after_download_ms": "checkpoint delivery memory: delivery_window.after_download_ms",
    "resume_at_download_ms": ("checkpoint delivery memory: delivery_window.resume_at_download_ms"),
}

DIAGNOSTIC_MEMORY_FIELD_ATTRIBUTES: dict[str, str] = {
    "last_evaluated_sim_ms": "_last_evaluated_sim_ms",
    "heartbeat_gap_sequences": "_heartbeat_gap_sequences",
    "source_gap_sequences": "_source_gap_sequences",
    "stale_generation": "_stale_generation",
    "last_accepted_stale_generation": "_last_accepted_stale_generation",
    "fresh_epoch_start_sim_ms": "_fresh_epoch_start_sim_ms",
    "fresh_epoch_start_delivered_sim_ms": "_fresh_epoch_start_delivered_sim_ms",
    "stale_recovery_count": "_stale_recovery_count",
    "stale_recovery_last_source_ms": "_stale_recovery_last_source_ms",
    "stale_recovery_first_source_ms": "_stale_recovery_first_source_ms",
    "stale_recovery_first_delivered_sim_ms": "_stale_recovery_first_delivered_sim_ms",
    "cooldown_until": "_cooldown_until",
    "evidence_reset_sim_ms": "_evidence_reset_sim_ms",
    "pending_start": "_pending_start",
    "low_recovery_start": "_low_recovery_start",
    "low_pattern_start_sim_ms": "_low_pattern_start_sim_ms",
    "mismatch_clear_start": "_mismatch_clear_start",
    "retry_quiet_reset_sim_ms": "_retry_quiet_reset_sim_ms",
    "retry_events": "_retry_events",
    "retry_event_sequences": "_retry_event_sequences",
    "retry_event_source_sims": "_retry_event_source_sims",
}

_SOURCE_PREFIXES = (
    "checkpoint",
    "config",
    "report rows",
    "finding rows",
    "event rows",
    "transition rows",
    "restore argument",
    "constructor",
)


def _fast_config(**updates: object) -> SimulationConfig:
    base: dict[str, object] = {
        "idle_ms": 1000,
        "update_available_ms": 1000,
        "precheck_ms": 1000,
        "connecting_ms": 1000,
        "reconnect_ms": 1000,
        "verification_ms": 1000,
        "ready_hold_ms": 1000,
        "installation_ms": 1000,
        "post_install_check_ms": 1000,
        "package_size_bytes": 10_000_000,
        "bandwidth_mbps": Decimal("10"),
    }
    base.update(updates)
    return SimulationConfig(**base)  # type: ignore[arg-type]


def _assert_inventory(instance: object, expected: dict[str, str]) -> None:
    actual = set(vars(instance))
    assert actual == set(expected), (
        f"unclassified attributes: {sorted(actual - set(expected))}; "
        f"declared but absent: {sorted(set(expected) - actual)}"
    )
    assert all(source.strip() for source in expected.values())


# ---------------------------------------------------------------------------
# Guard tests: the written attribute inventory is the complete one.
# ---------------------------------------------------------------------------


def test_diagnostic_engine_attribute_inventory_and_sources_are_exhaustive():
    engine = DiagnosticEngine(POLICY)
    engine.evaluate([], 0)
    _assert_inventory(engine, DIAGNOSTIC_ATTRIBUTE_SOURCES)


def test_simulation_engine_attribute_inventory_and_sources_are_exhaustive():
    engine = SimulationEngine(_fast_config())
    engine.initial_candidate()
    _assert_inventory(engine, SIMULATION_ATTRIBUTE_SOURCES)
    assert set(vars(engine.state)) == set(SIMULATION_STATE_FIELD_SOURCES)
    _assert_inventory(engine.state, SIMULATION_STATE_FIELD_SOURCES)


def test_observation_sequencer_attribute_inventory_and_sources_are_exhaustive():
    sequencer = ObservationSequencer()
    _assert_inventory(sequencer, SEQUENCER_ATTRIBUTE_SOURCES)
    assert set(vars(sequencer.delivery_window)) == set(SUPPRESSION_WINDOW_FIELD_SOURCES)
    _assert_inventory(sequencer.delivery_window, SUPPRESSION_WINDOW_FIELD_SOURCES)


def test_every_declared_source_names_one_restore_origin():
    for sources in (
        DIAGNOSTIC_ATTRIBUTE_SOURCES,
        SIMULATION_ATTRIBUTE_SOURCES,
        SIMULATION_STATE_FIELD_SOURCES,
        SEQUENCER_ATTRIBUTE_SOURCES,
        SUPPRESSION_WINDOW_FIELD_SOURCES,
    ):
        for attribute, source in sources.items():
            assert source.startswith(_SOURCE_PREFIXES), (attribute, source)


def test_dataclass_state_fields_are_exactly_the_declared_ones():
    assert {item.name for item in dataclasses.fields(SimulationState)} == set(
        SIMULATION_STATE_FIELD_SOURCES
    )
    assert {item.name for item in dataclasses.fields(SuppressionWindow)} == set(
        SUPPRESSION_WINDOW_FIELD_SOURCES
    )


def test_memory_model_fields_are_all_mapped_to_declared_attributes():
    assert set(DiagnosticMemory.model_fields) == {"memory_version"} | set(
        DIAGNOSTIC_MEMORY_FIELD_ATTRIBUTES
    )
    for memory_field, attribute in DIAGNOSTIC_MEMORY_FIELD_ATTRIBUTES.items():
        assert attribute in DIAGNOSTIC_ATTRIBUTE_SOURCES
        assert DIAGNOSTIC_ATTRIBUTE_SOURCES[attribute].startswith("checkpoint rule memory")
        assert memory_field == attribute.removeprefix("_")

    assert set(SimulationMemory.model_fields) == {
        "memory_version",
        "started",
        "rng_state",
    } | set(SIMULATION_STATE_FIELD_SOURCES)
    for state_field in SIMULATION_STATE_FIELD_SOURCES:
        assert state_field in SimulationMemory.model_fields

    assert set(RngState.model_fields) == {
        "memory_version",
        "strategy",
        "random_numbers_used",
        "seed",
    }
    assert set(DeliveryMemory.model_fields) == {
        "memory_version",
        "last_sequence",
        "delivered_count",
        "suppressed_count",
        "delivery_window",
    }
    assert set(SuppressionWindowMemory.model_fields) == set(SUPPRESSION_WINDOW_FIELD_SOURCES)


@pytest.mark.parametrize(
    ("instance", "expected"),
    [
        (DiagnosticEngine(POLICY), DIAGNOSTIC_ATTRIBUTE_SOURCES),
        (SimulationEngine(_fast_config()), SIMULATION_ATTRIBUTE_SOURCES),
        (ObservationSequencer(), SEQUENCER_ATTRIBUTE_SOURCES),
        (SuppressionWindow(), SUPPRESSION_WINDOW_FIELD_SOURCES),
    ],
    ids=["diagnostic", "simulation", "sequencer", "window"],
)
def test_attribute_guard_rejects_an_unclassified_instance_attribute(
    instance: object, expected: dict[str, str]
):
    _assert_inventory(instance, expected)
    object.__setattr__(instance, "unclassified_probe", 1)
    with pytest.raises(AssertionError):
        _assert_inventory(instance, expected)


# ---------------------------------------------------------------------------
# Strict, versioned memory models.
# ---------------------------------------------------------------------------


def _sample_memory_dumps() -> dict[str, tuple[type, dict[str, object]]]:
    diagnostic = DiagnosticEngine(POLICY)
    diagnostic.evaluate([], 0)
    simulation = SimulationEngine(_fast_config())
    simulation.initial_candidate()
    sequencer = ObservationSequencer(delivery_window=SuppressionWindow(after_download_ms=1000))
    sequencer.register(
        _observation_payload(), sim_ms=0, heartbeat=True, download_started_sim_ms=None
    )
    return {
        "diagnostic": (DiagnosticMemory, diagnostic.export_memory().model_dump(mode="json")),
        "simulation": (SimulationMemory, simulation.export_memory().model_dump(mode="json")),
        "rng": (RngState, simulation.export_memory().rng_state.model_dump(mode="json")),
        "delivery": (DeliveryMemory, sequencer.export_memory().model_dump(mode="json")),
        "window": (
            SuppressionWindowMemory,
            sequencer.export_memory().delivery_window.model_dump(mode="json"),
        ),
    }


@pytest.mark.parametrize("name", ["diagnostic", "simulation", "rng", "delivery", "window"])
def test_memory_models_roundtrip_json_and_reject_unknown_fields_or_versions(name: str):
    model, dump = _sample_memory_dumps()[name]
    validated = model.model_validate(dump)
    assert model.model_validate_json(json.dumps(dump)) == validated
    assert validated.model_dump(mode="json") == dump
    with pytest.raises(ValidationError):
        model.model_validate({**dump, "unexpected_field": 1})
    if name == "diagnostic":
        assert dump["memory_version"] == 2
        # A checkpoint from the previous release (version 1) has no pattern start.
        old_dump = {**dump, "memory_version": 1}
        old_dump.pop("low_pattern_start_sim_ms", None)
        old = DiagnosticMemory.model_validate(old_dump)
        assert old.low_pattern_start_sim_ms is None
        with pytest.raises(ValidationError):
            model.model_validate({**dump, "memory_version": 3})
    elif "memory_version" in dump:
        assert dump["memory_version"] == 1
        with pytest.raises(ValidationError):
            model.model_validate({**dump, "memory_version": 2})
    required_field = next(name for name, info in model.model_fields.items() if info.is_required())
    missing = dict(dump)
    missing.pop(required_field)
    with pytest.raises(ValidationError):
        model.model_validate(missing)


def test_memory_models_reject_non_text_decimal_boolean_and_bogus_enum_values():
    _, simulation_dump = _sample_memory_dumps()["simulation"]
    with pytest.raises(ValidationError):
        SimulationMemory.model_validate({**simulation_dump, "fractional_carry": 0.5})
    with pytest.raises(ValidationError):
        SimulationMemory.model_validate({**simulation_dump, "stage": "NOT_A_STAGE"})
    with pytest.raises(ValidationError):
        RngState.model_validate({"seed": 42, "random_numbers_used": True})
    with pytest.raises(ValidationError):
        RngState.model_validate({"seed": True})


def test_memory_models_do_not_carry_rows_payloads_or_transitions():
    assert not {
        "accepted",
        "reports",
        "findings",
        "events",
        "latest",
        "latest_heartbeat",
    } & set(DiagnosticMemory.model_fields)
    assert not {"transitions", "reports", "initial_candidate", "candidate", "state"} & set(
        SimulationMemory.model_fields
    )
    assert not {"session", "suppression_window"} & set(DeliveryMemory.model_fields)


def test_fractional_carry_travels_as_decimal_text_and_roundtrips():
    config = _fast_config(package_size_bytes=1_000_000, bandwidth_mbps=Decimal("2.0001"))
    engine = SimulationEngine(config)
    sequencer = ObservationSequencer()
    initial = engine.initial_candidate()
    sequencer.register(initial.payload, sim_ms=0, heartbeat=True, download_started_sim_ms=None)
    while not engine.state.terminal:
        engine.step()
    assert engine.state.fractional_carry == Decimal(0)

    # Re-run to a tick whose carry is fractional; text is exact, not rounded.
    engine = SimulationEngine(config)
    engine.initial_candidate()
    while not engine.state.terminal:
        engine.step()
        if engine.state.fractional_carry != 0:
            break
    assert engine.state.fractional_carry != 0
    dump = engine.export_memory().model_dump(mode="json")
    assert isinstance(dump["fractional_carry"], str)
    assert Decimal(dump["fractional_carry"]) == engine.state.fractional_carry
    restored = SimulationEngine.restore(config, dump)
    assert restored.state.fractional_carry == engine.state.fractional_carry


def test_poisoned_diagnostic_engine_cannot_export_memory():
    engine = DiagnosticEngine(POLICY)
    engine.evaluate([], 0)
    engine._findings = None  # type: ignore[assignment]
    with pytest.raises(RuntimeError):
        engine.evaluate([snap(1, 1000, retained=0, displayed=0, throughput=0)], 1000)
    assert engine._failure_reason is not None
    with pytest.raises(RuntimeError):
        engine.export_memory()


# ---------------------------------------------------------------------------
# Diagnostic report histories and the complete-state roundtrip driver.
# ---------------------------------------------------------------------------


def _stall_series(end_ms: int) -> list[ObservedSnapshot]:
    return [
        snap(index + 1, t, retained=0, displayed=0, throughput=0)
        for index, t in enumerate(range(0, end_ms + 1, 5000))
    ]


def _mismatch_series(until_ms: int = 70_000) -> list[ObservedSnapshot]:
    observations: list[ObservedSnapshot] = []
    for index, t in enumerate(range(0, until_ms + 1, 5000)):
        retained = 500_000_000 + index * 1_000_000
        actual = Decimal(retained) * Decimal(100) / Decimal(1_000_000_000)
        if index == 0:
            displayed = actual
        elif t < 40_000:
            displayed = actual - Decimal("10.1")
        else:
            displayed = actual - Decimal("2")
        observations.append(
            snap(
                index + 1,
                t,
                retained=retained,
                package=1_000_000_000,
                displayed=displayed,
                throughput="10",
            )
        )
    return observations


def _mismatch_reopened_series(until_ms: int = 80_000) -> list[ObservedSnapshot]:
    observations = _mismatch_series(60_000)
    for offset, t in enumerate(range(65_000, until_ms + 1, 5000)):
        retained = 513_000_000 + offset * 1_000_000
        actual = Decimal(retained) * Decimal(100) / Decimal(1_000_000_000)
        observations.append(
            snap(
                len(observations) + 1,
                t,
                retained=retained,
                package=1_000_000_000,
                displayed=actual - Decimal("10.1"),
                throughput="10",
            )
        )
    return observations


def _retry_series(*, with_gap: bool) -> list[ObservedSnapshot]:
    times = (
        [0, 5000, 15000, 20000, 25000, 30000, 35000, 40000]
        if with_gap
        else list(range(0, 30_001, 5000))
    )
    return [
        snap(
            index + 1,
            t,
            retained=index * 1_000_000,
            package=1_000_000_000,
            throughput="10",
            retries=index,
        )
        for index, t in enumerate(times)
    ]


def _low_throughput_recovery_series() -> list[ObservedSnapshot]:
    observations: list[ObservedSnapshot] = []
    total = 0
    for index, t in enumerate(range(0, 110_001, 5000)):
        rate = 1 if t <= 100_000 else 10
        if index:
            total += rate * 125_000 * 5
        observations.append(
            snap(
                index + 1,
                t,
                retained=int(total),
                package=10_000_000_000,
                displayed="0",
                throughput=str(rate),
            )
        )
    return observations


def _healthy_completed_series() -> list[ObservedSnapshot]:
    observations = [
        snap(
            index + 1,
            index * 5000,
            retained=min(index * 200_000_000, 1_000_000_000),
            package=1_000_000_000,
            throughput="10",
        )
        for index in range(7)
    ]
    observations.append(
        snap(
            8,
            35_000,
            stage=OtaStage.COMPLETED,
            retained=1_000_000_000,
            package=1_000_000_000,
            displayed="100",
            throughput=0,
            terminal=True,
            reported_version=TARGET_VERSION,
        )
    )
    return observations


def _duplicate_and_late_series() -> list[ObservedSnapshot]:
    return [
        snap(1, 0, retained=0, displayed=0, throughput=0),
        snap(2, 5000, retained=0, displayed=0, throughput=0),
        snap(2, 5000, retained=0, displayed=0, throughput=0, delivered_sim_ms=6000),
        snap(3, 4000, retained=0, displayed=0, throughput=0, delivered_sim_ms=7000),
        snap(4, 10_000, retained=0, displayed=0, throughput=0),
    ]


@dataclass(frozen=True)
class DiagnosticStateCase:
    observations: tuple[ObservedSnapshot, ...]
    horizon_ms: int
    expected_memory: dict[str, object] = field(default_factory=dict)
    expected_findings: frozenset[tuple[str, str]] = frozenset()


DIAGNOSTIC_STATE_CASES: dict[str, DiagnosticStateCase] = {
    "no_observations": DiagnosticStateCase(
        observations=(),
        horizon_ms=0,
        expected_memory={"last_evaluated_sim_ms": 0, "fresh_epoch_start_sim_ms": None},
        expected_findings=frozenset(),
    ),
    "single_fresh_report": DiagnosticStateCase(
        observations=(snap(1, 0, retained=0, displayed=0, throughput=0),),
        horizon_ms=0,
        expected_memory={
            "last_evaluated_sim_ms": 0,
            "fresh_epoch_start_sim_ms": 0,
            "pending_start": {"DOWNLOAD_STALLED": 0},
        },
        expected_findings=frozenset(),
    ),
    "telemetry_stale_open": DiagnosticStateCase(
        observations=(snap(1, 0, retained=0, displayed=0, throughput=0),),
        horizon_ms=15_000,
        expected_memory={
            "last_evaluated_sim_ms": 15_000,
            "stale_generation": 1,
            "last_accepted_stale_generation": 0,
            "stale_recovery_count": 0,
            "fresh_epoch_start_sim_ms": None,
        },
        expected_findings=frozenset({("TELEMETRY_STALE", "OPEN")}),
    ),
    "telemetry_stale_recovery_pending": DiagnosticStateCase(
        observations=tuple(
            [
                *_stall_series(120_000),
                snap(26, 150_000, retained=100, displayed="0.00001", throughput="10"),
            ]
        ),
        horizon_ms=150_000,
        expected_memory={
            "last_evaluated_sim_ms": 150_000,
            "heartbeat_gap_sequences": [26],
            "source_gap_sequences": [26],
            "stale_generation": 1,
            "last_accepted_stale_generation": 1,
            "stale_recovery_count": 1,
            "stale_recovery_last_source_ms": 150_000,
            "stale_recovery_first_source_ms": 150_000,
            "stale_recovery_first_delivered_sim_ms": 150_000,
        },
        expected_findings=frozenset(
            {("DOWNLOAD_STALLED", "SUSPENDED"), ("TELEMETRY_STALE", "OPEN")}
        ),
    ),
    "telemetry_stale_recovered": DiagnosticStateCase(
        observations=tuple(
            [
                *_stall_series(120_000),
                snap(26, 150_000, retained=100, displayed="0.00001", throughput="10"),
                snap(27, 155_000, retained=200, displayed="0.00002", throughput="10"),
            ]
        ),
        horizon_ms=155_000,
        expected_memory={
            "last_evaluated_sim_ms": 155_000,
            "heartbeat_gap_sequences": [],
            "source_gap_sequences": [],
            "stale_generation": 1,
            "last_accepted_stale_generation": 1,
            "fresh_epoch_start_sim_ms": 150_000,
            "fresh_epoch_start_delivered_sim_ms": 150_000,
            "stale_recovery_count": 0,
            "pending_start": {"DOWNLOAD_STALLED": 155_000},
        },
        expected_findings=frozenset(
            {("DOWNLOAD_STALLED", "SUSPENDED"), ("TELEMETRY_STALE", "RESOLVED")}
        ),
    ),
    "download_stalled_pending": DiagnosticStateCase(
        observations=tuple(_stall_series(60_000)),
        horizon_ms=60_000,
        expected_memory={
            "last_evaluated_sim_ms": 60_000,
            "pending_start": {"DOWNLOAD_STALLED": 0},
        },
        expected_findings=frozenset(),
    ),
    "download_stalled_open": DiagnosticStateCase(
        observations=tuple(_stall_series(120_000)),
        horizon_ms=120_000,
        expected_memory={"last_evaluated_sim_ms": 120_000, "pending_start": {}},
        expected_findings=frozenset({("DOWNLOAD_STALLED", "OPEN")}),
    ),
    "download_stalled_terminal_failure": DiagnosticStateCase(
        observations=tuple(
            [
                *_stall_series(120_000),
                snap(
                    26,
                    160_000,
                    stage=OtaStage.FAILED,
                    retained=0,
                    displayed=0,
                    throughput=0,
                    failure_code="TRANSFER_TIMEOUT",
                    terminal=True,
                ),
            ]
        ),
        horizon_ms=160_000,
        expected_memory={
            "last_evaluated_sim_ms": 160_000,
            "heartbeat_gap_sequences": [26],
            "source_gap_sequences": [26],
            "stale_generation": 1,
            "last_accepted_stale_generation": 1,
        },
        expected_findings=frozenset(
            {
                ("DOWNLOAD_STALLED", "ENDED_UNRESOLVED"),
                ("TELEMETRY_STALE", "ENDED_UNRESOLVED"),
            }
        ),
    ),
    "mismatch_clear_pending": DiagnosticStateCase(
        observations=tuple(_mismatch_series(45_000)),
        horizon_ms=45_000,
        expected_memory={
            "last_evaluated_sim_ms": 45_000,
            "mismatch_clear_start": 40_000,
        },
        expected_findings=frozenset({("PROGRESS_REPORTING_MISMATCH", "OPEN")}),
    ),
    "mismatch_recovered_cooldown": DiagnosticStateCase(
        observations=tuple(_mismatch_series(70_000)),
        horizon_ms=55_000,
        expected_memory={
            "last_evaluated_sim_ms": 55_000,
            "cooldown_until": {"PROGRESS_REPORTING_MISMATCH": 85_000},
            "evidence_reset_sim_ms": {"PROGRESS_REPORTING_MISMATCH": 55_000},
            "mismatch_clear_start": None,
        },
        expected_findings=frozenset({("PROGRESS_REPORTING_MISMATCH", "RESOLVED")}),
    ),
    "mismatch_reopen_pending_cooldown": DiagnosticStateCase(
        observations=tuple(_mismatch_reopened_series(80_000)),
        horizon_ms=80_000,
        expected_memory={
            "last_evaluated_sim_ms": 80_000,
            "cooldown_until": {"PROGRESS_REPORTING_MISMATCH": 85_000},
            "evidence_reset_sim_ms": {"PROGRESS_REPORTING_MISMATCH": 55_000},
            "pending_start": {
                "DOWNLOAD_STALLED": 80_000,
                "NETWORK_THROUGHPUT_LOW": 30_000,
                "PROGRESS_REPORTING_MISMATCH": 65_000,
            },
        },
        expected_findings=frozenset({("PROGRESS_REPORTING_MISMATCH", "RESOLVED")}),
    ),
    "excessive_retries_open": DiagnosticStateCase(
        observations=tuple(_retry_series(with_gap=False)),
        horizon_ms=30_000,
        expected_memory={
            "last_evaluated_sim_ms": 30_000,
            "retry_events": [5000, 10000, 15000, 20000, 25000, 30000],
            "retry_event_sequences": [2, 3, 4, 5, 6, 7],
            "retry_event_source_sims": [5000, 10000, 15000, 20000, 25000, 30000],
        },
        expected_findings=frozenset({("EXCESSIVE_RETRIES", "OPEN")}),
    ),
    "excessive_retries_with_gap": DiagnosticStateCase(
        observations=tuple(_retry_series(with_gap=True)),
        horizon_ms=40_000,
        expected_memory={
            "last_evaluated_sim_ms": 40_000,
            "retry_quiet_reset_sim_ms": 15_000,
            "retry_events": [5000, 15000, 20000, 25000, 30000, 35000, 40000],
            "retry_event_sequences": [2, 3, 4, 5, 6, 7, 8],
            "retry_event_source_sims": [5000, 15000, 20000, 25000, 30000, 35000, 40000],
        },
        expected_findings=frozenset({("EXCESSIVE_RETRIES", "OPEN")}),
    ),
    "low_throughput_recovery_pending": DiagnosticStateCase(
        observations=tuple(_low_throughput_recovery_series()),
        horizon_ms=110_000,
        expected_memory={
            "last_evaluated_sim_ms": 110_000,
            "low_recovery_start": 110_000,
        },
        expected_findings=frozenset({("NETWORK_THROUGHPUT_LOW", "OPEN")}),
    ),
    "healthy_terminal_completed": DiagnosticStateCase(
        observations=tuple(_healthy_completed_series()),
        horizon_ms=35_000,
        expected_memory={
            "last_evaluated_sim_ms": 35_000,
            "fresh_epoch_start_sim_ms": 0,
            "fresh_epoch_start_delivered_sim_ms": 0,
            "retry_events": [],
        },
        expected_findings=frozenset(),
    ),
    "duplicate_and_late_report_rows": DiagnosticStateCase(
        observations=tuple(_duplicate_and_late_series()),
        horizon_ms=10_000,
        expected_memory={"last_evaluated_sim_ms": 10_000},
        expected_findings=frozenset(),
    ),
}


def _assert_diagnostic_state_equal(left: DiagnosticEngine, right: DiagnosticEngine) -> None:
    assert set(vars(left)) == set(DIAGNOSTIC_ATTRIBUTE_SOURCES)
    assert vars(left) == vars(right)
    assert left.export_memory() == right.export_memory()
    assert left.export_memory().model_dump(mode="json") == right.export_memory().model_dump(
        mode="json"
    )


def _drive_diagnostic_history(
    observations: list[ObservedSnapshot] | tuple[ObservedSnapshot, ...],
    horizon_ms: int,
) -> tuple[DiagnosticEngine, DiagnosticResult]:
    engine = DiagnosticEngine(POLICY)
    result = engine.evaluate(observations, 0)
    for now in range(0, horizon_ms + 1, 1000):
        result = engine.evaluate(observations, now)
        rows = [obs for obs in observations if obs.delivered_sim_ms <= now]
        memory = engine.export_memory()
        restored = DiagnosticEngine.restore(
            POLICY,
            memory.model_dump(mode="json"),
            reports=rows,
            findings=result.findings,
            events=result.events,
        )
        _assert_diagnostic_state_equal(engine, restored)
        assert restored.evaluate(observations, now) == result
        if now < horizon_ms:
            next_now = now + 1000
            original_next = engine.evaluate(observations, next_now)
            restored_next = restored.evaluate(observations, next_now)
            assert restored_next == original_next
            _assert_diagnostic_state_equal(engine, restored)
    return engine, result


@pytest.mark.parametrize(
    "case_name", list(DIAGNOSTIC_STATE_CASES), ids=list(DIAGNOSTIC_STATE_CASES)
)
def test_diagnostic_state_restores_completely_after_every_tick(case_name: str):
    case = DIAGNOSTIC_STATE_CASES[case_name]
    engine, result = _drive_diagnostic_history(case.observations, case.horizon_ms)
    memory = engine.export_memory()
    assert {name: getattr(memory, name) for name in case.expected_memory} == case.expected_memory
    assert {(finding.code, finding.status.value) for finding in result.findings} == set(
        case.expected_findings
    )


def test_diagnostic_restore_applies_the_engines_own_late_and_repeated_report_rule():
    observations = _duplicate_and_late_series()
    horizon_ms = 10_000
    engine = DiagnosticEngine(POLICY)
    for now in range(0, horizon_ms + 1, 1000):
        result = engine.evaluate(observations, now)
    memory = engine.export_memory()
    restored = DiagnosticEngine.restore(
        POLICY, memory, observations, result.findings, result.events
    )

    assert vars(restored) == vars(engine)
    assert [obs.source_sequence for obs in restored._accepted] == [1, 2, 4]
    assert restored._seen_delivery_sequences == {1, 2, 3, 4}
    assert restored._ignored_delivery_count == 1
    assert restored._max_accepted_sequence == 4
    assert restored._max_accepted_source_sim_ms == 10_000
    assert restored._accepted_observation_count == 3

    # Bypassing the acceptance rule would blindly load every report row.
    assert len(observations) != len(restored._accepted)

    # Only the accepted rows are not enough for complete state: the repeated and
    # late audit rows are what rebuild the seen set and the ignored counter.
    accepted_only = DiagnosticEngine.restore(
        POLICY, memory, list(restored._accepted), result.findings, result.events
    )
    assert accepted_only._accepted == restored._accepted
    assert accepted_only._seen_delivery_sequences != restored._seen_delivery_sequences
    assert accepted_only._ignored_delivery_count == 0


def test_diagnostic_restore_sorts_any_row_order_and_ignores_rows_after_the_clock():
    observations = [
        *_stall_series(120_000),
        snap(26, 150_000, retained=100, displayed="0.00001", throughput="10"),
    ]
    horizon_ms = 150_000
    engine = DiagnosticEngine(POLICY)
    for now in range(0, horizon_ms + 1, 1000):
        result = engine.evaluate(observations, now)
    future = snap(99, 160_000, retained=0, displayed=0, throughput=0)
    shuffled_rows = list(reversed([*observations, future]))
    restored = DiagnosticEngine.restore(
        POLICY,
        engine.export_memory().model_dump(mode="json"),
        reports=shuffled_rows,
        findings=list(reversed(result.findings)),
        events=list(reversed(result.events)),
    )
    assert vars(restored) == vars(engine)


def test_diagnostic_restore_requires_report_rows_named_by_rule_memory():
    observations = [
        *_stall_series(120_000),
        snap(26, 150_000, retained=100, displayed="0.00001", throughput="10"),
    ]
    engine = DiagnosticEngine(POLICY)
    for now in range(0, 150_001, 1000):
        result = engine.evaluate(observations, now)
    memory = engine.export_memory()
    assert memory.heartbeat_gap_sequences == [26]
    with pytest.raises(ValueError, match="report sequence not present"):
        DiagnosticEngine.restore(
            POLICY, memory, reports=[], findings=result.findings, events=result.events
        )


def test_diagnostic_restore_rejects_non_contiguous_event_indices():
    observations = [
        *_stall_series(120_000),
        snap(26, 150_000, retained=100, displayed="0.00001", throughput="10"),
    ]
    engine = DiagnosticEngine(POLICY)
    for now in range(0, 150_001, 1000):
        result = engine.evaluate(observations, now)
    assert len(result.events) >= 2
    broken = [
        event.model_copy(update={"event_index": event.event_index + 1}) for event in result.events
    ]
    with pytest.raises(ValueError, match="contiguous event_index"):
        DiagnosticEngine.restore(
            POLICY, engine.export_memory(), observations, result.findings, broken
        )


def test_diagnostic_restore_accepts_database_style_mapping_rows():
    observations = [
        *_stall_series(120_000),
        snap(26, 150_000, retained=100, displayed="0.00001", throughput="10"),
    ]
    horizon_ms = 150_000
    engine = DiagnosticEngine(POLICY)
    for now in range(0, horizon_ms + 1, 1000):
        result = engine.evaluate(observations, now)

    report_rows = [
        {**obs.model_dump(mode="json"), "id": index, "session_id": "session-a"}
        for index, obs in enumerate(observations)
    ]
    finding_rows = []
    for index, finding in enumerate(result.findings):
        row = finding.model_dump(mode="json")
        row.pop("policy_version")
        row.pop("policy_hash")
        row.update({"id": index, "session_id": "session-a"})
        finding_rows.append(row)
    event_rows = [
        {
            **event.model_dump(mode="json"),
            "event_id": 100 + index,
            "session_id": "session-a",
        }
        for index, event in enumerate(result.events)
    ]

    restored = DiagnosticEngine.restore(
        POLICY,
        engine.export_memory().model_dump(mode="json"),
        reports=report_rows,
        findings=finding_rows,
        events=event_rows,
    )
    assert vars(restored) == vars(engine)
    assert all(f.policy_hash == POLICY.policy_hash for f in restored._findings.values())


# ---------------------------------------------------------------------------
# Seeded random report histories: duplicate and late audit rows on every tick.
# ---------------------------------------------------------------------------

# The 20 histories use deterministic seeds 1100..1119; history `seed` is built
# with random.Random(seed), so replaying a seed rebuilds exactly the same rows.
RANDOM_HISTORY_SEEDS: tuple[int, ...] = tuple(range(1100, 1120))


def _random_report_history(seed: int) -> tuple[list[ObservedSnapshot], int]:
    rng = random.Random(seed)
    horizon_ms = 30_000 + 5000 * rng.randrange(0, 6)
    full_times = list(range(0, horizon_ms + 1, 5000))
    times = [0] + [t for t in full_times[1:] if rng.random() > 0.15]
    for candidate in full_times:
        if len(times) >= 6:
            break
        if candidate not in times:
            times.append(candidate)
    times.sort()

    package = 1_000_000_000
    retained = 0
    retries = 0
    source_rows: list[ObservedSnapshot] = []
    for index, t in enumerate(times):
        if index:
            retained = max(0, min(package, retained + rng.randrange(-10_000_000, 45_000_000)))
            if rng.random() < 0.5:
                retries += rng.randrange(0, 3)
        else:
            retained = rng.randrange(0, 5_000_000)
        actual = Decimal(retained) * Decimal(100) / Decimal(package)
        gap = Decimal(rng.randrange(0, 13_000)) / Decimal(1000)
        source_rows.append(
            snap(
                index + 1,
                t,
                retained=retained,
                package=package,
                displayed=max(Decimal(0), actual - gap),
                throughput=str(rng.randrange(0, 11)),
                connected=rng.random() > 0.15,
                retries=retries,
                heartbeat=index == 0 or rng.random() > 0.15,
            )
        )

    delivered = [row.source_sim_ms for row in source_rows]
    for index in range(1, len(source_rows)):
        if rng.random() < 0.3:
            delay = 1000 * rng.randrange(0, 4)
            delivered[index] = min(horizon_ms, source_rows[index].source_sim_ms + delay)

    # A sequence-late delivery: sequence 3 arrives after sequences 4 and 5.
    delivered[2] = min(horizon_ms, source_rows[4].source_sim_ms + 1000)
    if delivered[2] <= source_rows[2].source_sim_ms:
        delivered[2] = min(horizon_ms, source_rows[2].source_sim_ms + 6000)

    rows = [
        row.model_copy(update={"delivered_sim_ms": delivered[index]})
        for index, row in enumerate(source_rows)
    ]

    duplicate_indices = rng.sample(
        range(1, len(rows)), k=min(2 + rng.randrange(0, 2), len(rows) - 1)
    )
    for index in duplicate_indices:
        later = min(horizon_ms, rows[index].delivered_sim_ms + 1000 * rng.randrange(0, 2))
        rows.append(
            rows[index].model_copy(
                update={"delivered_sim_ms": max(rows[index].source_sim_ms, later)}
            )
        )

    # A source-late row: unseen sequence, older source time, delivered at the end.
    max_sequence = max(row.source_sequence for row in rows)
    rows.append(
        rows[1].model_copy(
            update={"source_sequence": max_sequence + 1, "delivered_sim_ms": horizon_ms}
        )
    )
    rows.sort(key=lambda row: (row.delivered_sim_ms, row.source_sequence, row.source_sim_ms))
    return rows, horizon_ms


def _replay_acceptance(
    rows: list[ObservedSnapshot],
) -> tuple[list[ObservedSnapshot], int, int]:
    seen: set[int] = set()
    max_sequence = 0
    max_source = -1
    accepted: list[ObservedSnapshot] = []
    repeated = 0
    late = 0
    for row in sorted(
        rows, key=lambda item: (item.delivered_sim_ms, item.source_sequence, item.source_sim_ms)
    ):
        if row.source_sequence in seen:
            repeated += 1
            continue
        seen.add(row.source_sequence)
        if row.source_sequence <= max_sequence or row.source_sim_ms < max_source:
            late += 1
            continue
        accepted.append(row)
        max_sequence = row.source_sequence
        max_source = row.source_sim_ms
    return accepted, repeated, late


@pytest.mark.parametrize(
    "seed", RANDOM_HISTORY_SEEDS, ids=[f"seed={seed}" for seed in RANDOM_HISTORY_SEEDS]
)
def test_random_report_history_restores_completely_after_every_tick(seed: int):
    rows, horizon_ms = _random_report_history(seed)
    accepted, repeated, late = _replay_acceptance(rows)
    assert repeated >= 2
    assert late >= 1
    assert accepted[0].source_sequence == 1
    assert accepted[0].source_sim_ms == 0
    assert len(rows) > len(accepted)
    _drive_diagnostic_history(rows, horizon_ms)


# ---------------------------------------------------------------------------
# Simulation state cases.
# ---------------------------------------------------------------------------


def _sequencer_for(config: SimulationConfig) -> ObservationSequencer:
    suppression = config.faults.telemetry_suppression
    window = SuppressionWindow(
        after_download_ms=(suppression.after_download_ms if suppression is not None else None),
        resume_at_download_ms=(
            suppression.resume_at_download_ms if suppression is not None else None
        ),
    )
    return ObservationSequencer(delivery_window=window)


@dataclass(frozen=True)
class SimulationStateCase:
    config: SimulationConfig
    expected_state: dict[str, object] = field(default_factory=dict)
    expected_sequencer: dict[str, object] = field(default_factory=dict)


SIMULATION_STATE_CASES: dict[str, SimulationStateCase] = {
    "healthy_completed": SimulationStateCase(
        config=_fast_config(),
        expected_state={
            "stage": OtaStage.COMPLETED,
            "failure_reason": None,
            "installed_version": TARGET_VERSION,
            "completion_committed": True,
            "retries": 0,
            "sim_ms": 16_000,
        },
    ),
    "fractional_carry": SimulationStateCase(
        config=_fast_config(package_size_bytes=1_000_000, bandwidth_mbps=Decimal("2.0001")),
        expected_state={"stage": OtaStage.COMPLETED, "completion_committed": True},
    ),
    "network_outage_recovery": SimulationStateCase(
        config=_fast_config(
            faults=Faults(network_outages=(NetworkOutage(at_download_ms=1000, duration_ms=2000),))
        ),
        expected_state={
            "stage": OtaStage.COMPLETED,
            "network_outage_index": 1,
            "retries": 1,
            "connected": True,
        },
    ),
    "checkpoint_loss_retry": SimulationStateCase(
        config=_fast_config(
            faults=Faults(
                checkpoint_losses=(
                    CheckpointLoss(
                        at_retained_bytes=5_000_000,
                        rollback_bytes=1_000_000,
                        wait_ms=2000,
                    ),
                )
            )
        ),
        expected_state={
            "stage": OtaStage.COMPLETED,
            "checkpoint_loss_index": 1,
            "retries": 1,
        },
    ),
    "telemetry_suppression": SimulationStateCase(
        config=_fast_config(
            faults=Faults(telemetry_suppression=TelemetrySuppression(after_download_ms=1000))
        ),
        expected_state={"stage": OtaStage.COMPLETED},
        expected_sequencer={
            "last_sequence": 12,
            "delivered_count": 6,
            "suppressed_count": 6,
        },
    ),
    "verification_failure": SimulationStateCase(
        config=_fast_config(faults=Faults(verification_failure=True)),
        expected_state={
            "stage": OtaStage.FAILED,
            "failure_reason": "VERIFICATION_FAILED",
            "completion_committed": False,
        },
    ),
    "post_install_failure": SimulationStateCase(
        config=_fast_config(faults=Faults(post_install_check_failure=True)),
        expected_state={
            "stage": OtaStage.FAILED,
            "failure_reason": "POST_INSTALL_CHECK_FAILED",
        },
    ),
    "watchdog_sim_timeout": SimulationStateCase(
        config=_fast_config(watchdog_ms=2000),
        expected_state={"stage": OtaStage.FAILED, "failure_reason": "SIM_TIMEOUT"},
    ),
    "storage_insufficient": SimulationStateCase(
        config=_fast_config(storage_available_bytes=1),
        expected_state={
            "stage": OtaStage.FAILED,
            "failure_reason": "STORAGE_INSUFFICIENT",
        },
    ),
    "display_freeze": SimulationStateCase(
        config=_fast_config(
            faults=Faults(
                display_freeze=DisplayFreeze(
                    at_download_ms=1000, until_download_ms=3000, frozen_pct=50
                )
            )
        ),
        expected_state={"stage": OtaStage.COMPLETED},
    ),
}


def _assert_simulation_state_equal(
    engine: SimulationEngine,
    sequencer: ObservationSequencer,
    config: SimulationConfig,
    transitions: list[StageTransition],
    reports: list[ObservedSnapshot],
) -> tuple[SimulationEngine, ObservationSequencer]:
    memory = engine.export_memory()
    delivery = sequencer.export_memory()
    restored = SimulationEngine.restore(
        config,
        memory.model_dump(mode="json"),
        transitions=transitions,
        reports=reports,
    )
    restored_sequencer = ObservationSequencer.restore(delivery.model_dump(mode="json"))
    assert set(vars(engine)) == set(SIMULATION_ATTRIBUTE_SOURCES)
    assert vars(engine) == vars(restored)
    assert engine.export_memory() == restored.export_memory()
    assert memory.model_dump(mode="json") == restored.export_memory().model_dump(mode="json")
    assert set(vars(sequencer)) == set(SEQUENCER_ATTRIBUTE_SOURCES)
    assert vars(sequencer) == vars(restored_sequencer)
    assert sequencer.export_memory() == restored_sequencer.export_memory()
    assert delivery.model_dump(mode="json") == restored_sequencer.export_memory().model_dump(
        mode="json"
    )
    return restored, restored_sequencer


def _drive_simulation(
    config: SimulationConfig, *, max_ticks: int = 500
) -> tuple[
    SimulationEngine,
    ObservationSequencer,
    list[StageTransition],
    list[ObservedSnapshot],
]:
    engine = SimulationEngine(config)
    sequencer = _sequencer_for(config)
    reports: list[ObservedSnapshot] = []
    transitions: list[StageTransition] = []
    initial = engine.initial_candidate()
    snapshot = sequencer.register(
        initial.payload, sim_ms=0, heartbeat=True, download_started_sim_ms=None
    )
    if snapshot is not None:
        reports.append(snapshot)

    while True:
        restored_engine, restored_sequencer = _assert_simulation_state_equal(
            engine, sequencer, config, transitions, reports
        )
        if engine.state.terminal:
            return engine, sequencer, transitions, reports
        if engine.state.ticks >= max_ticks:
            pytest.fail("simulation did not reach a terminal state")

        expected_step = engine.step()
        actual_step = restored_engine.step()
        assert actual_step == expected_step
        assert vars(engine) == vars(restored_engine)
        candidate = expected_step.candidate
        if candidate is not None:
            download_started = engine.state.download_started_sim_ms
            expected_snapshot = sequencer.register(
                candidate.payload,
                sim_ms=candidate.sim_ms,
                heartbeat=candidate.heartbeat,
                download_started_sim_ms=download_started,
            )
            actual_snapshot = restored_sequencer.register(
                candidate.payload,
                sim_ms=candidate.sim_ms,
                heartbeat=candidate.heartbeat,
                download_started_sim_ms=download_started,
            )
            assert actual_snapshot == expected_snapshot
            assert vars(sequencer) == vars(restored_sequencer)
            if expected_snapshot is not None:
                reports.append(expected_snapshot)
        transitions.extend(expected_step.transitions)


@pytest.mark.parametrize(
    "case_name", list(SIMULATION_STATE_CASES), ids=list(SIMULATION_STATE_CASES)
)
def test_simulation_state_restores_completely_after_every_tick(case_name: str):
    case = SIMULATION_STATE_CASES[case_name]
    engine, sequencer, transitions, reports = _drive_simulation(case.config)
    assert {
        name: getattr(engine.state, name) for name in case.expected_state
    } == case.expected_state
    assert {
        name: getattr(sequencer, name) for name in case.expected_sequencer
    } == case.expected_sequencer
    restored = SimulationEngine.restore(
        case.config,
        engine.export_memory().model_dump(mode="json"),
        transitions=transitions,
        reports=reports,
    )
    assert restored._initial_candidate == engine._initial_candidate


def test_simulation_restore_before_start_keeps_a_fresh_engine():
    config = _fast_config()
    engine = SimulationEngine(config)
    memory = engine.export_memory()
    assert memory.started is False
    assert "initial_candidate" not in memory.model_dump()
    restored = SimulationEngine.restore(
        config, memory.model_dump(mode="json"), transitions=[], reports=[]
    )
    assert vars(restored) == vars(engine)

    expected = engine.initial_candidate()
    actual = restored.initial_candidate()
    assert actual == expected
    assert vars(restored) == vars(engine)


def test_simulation_restore_rebuilds_initial_candidate_from_accepted_report_rows():
    config = _fast_config()
    engine = SimulationEngine(config)
    sequencer = _sequencer_for(config)
    initial = engine.initial_candidate()
    snapshot = sequencer.register(
        initial.payload, sim_ms=0, heartbeat=True, download_started_sim_ms=None
    )
    assert snapshot is not None
    reports = [snapshot]
    for _ in range(3):
        step = engine.step()
        if step.candidate is not None:
            next_snapshot = sequencer.register(
                step.candidate.payload,
                sim_ms=step.sim_ms,
                heartbeat=step.candidate.heartbeat,
                download_started_sim_ms=engine.state.download_started_sim_ms,
            )
            if next_snapshot is not None:
                reports.append(next_snapshot)

    memory = engine.export_memory()
    detailed = SimulationEngine.restore(
        config, memory, transitions=engine.transitions, reports=reports
    )
    assert detailed._initial_candidate == engine._initial_candidate
    assert vars(detailed) == vars(engine)

    without_reports = SimulationEngine.restore(config, memory, transitions=engine.transitions)
    assert without_reports._started is True
    assert without_reports._initial_candidate is None
    with pytest.raises(RuntimeError, match="already started"):
        without_reports.initial_candidate()
    expected_step = SimulationEngine.restore(
        config, memory, transitions=engine.transitions, reports=reports
    ).step()
    actual_step = without_reports.step()
    assert actual_step == expected_step


def test_simulation_restore_accepts_transition_rows_with_event_ids_and_mapping_reports():
    case = SIMULATION_STATE_CASES["network_outage_recovery"]
    engine, _sequencer, transitions, reports = _drive_simulation(case.config)
    transition_rows = [
        {
            "event_id": index + 1,
            "sim_ms": transition.sim_ms,
            "from_stage": transition.from_stage.value,
            "to_stage": transition.to_stage.value,
            "reason": transition.reason,
        }
        for index, transition in enumerate(transitions)
    ]
    report_rows = [
        {**report.model_dump(mode="json"), "session_id": "session-a"} for report in reports
    ]
    restored = SimulationEngine.restore(
        case.config,
        engine.export_memory().model_dump(mode="json"),
        transitions=transition_rows,
        reports=report_rows,
    )
    assert vars(restored) == vars(engine)


def test_observation_sequencer_roundtrips_after_each_registration():
    payload = _observation_payload()
    windows = [
        SuppressionWindow(),
        SuppressionWindow(after_download_ms=1000, resume_at_download_ms=4000),
    ]
    sim_times = [0, 500, 1000, 2000, 3000, 4000, 5000]
    for window in windows:
        sequencer = ObservationSequencer(delivery_window=window)
        restored = ObservationSequencer.restore(sequencer.export_memory().model_dump(mode="json"))
        assert vars(restored) == vars(sequencer)
        for sim_ms in sim_times:
            expected = sequencer.register(
                payload,
                sim_ms=sim_ms,
                heartbeat=True,
                download_started_sim_ms=0,
            )
            actual = restored.register(
                payload,
                sim_ms=sim_ms,
                heartbeat=True,
                download_started_sim_ms=0,
            )
            assert actual == expected
            assert vars(restored) == vars(sequencer)
            restored = ObservationSequencer.restore(
                sequencer.export_memory().model_dump(mode="json")
            )
            assert vars(restored) == vars(sequencer)
        assert sequencer.last_sequence == len(sim_times)
        assert sequencer.delivered_count + sequencer.suppressed_count == sequencer.last_sequence
    suppressed = ObservationSequencer(
        delivery_window=SuppressionWindow(after_download_ms=1000, resume_at_download_ms=4000)
    )
    for sim_ms in sim_times:
        suppressed.register(payload, sim_ms=sim_ms, heartbeat=True, download_started_sim_ms=0)
    assert suppressed.suppressed_count == 2
    assert suppressed.delivered_count == 5


def test_state_cases_exercise_every_diagnostic_memory_field():
    activated: set[str] = set()
    for case in DIAGNOSTIC_STATE_CASES.values():
        engine = DiagnosticEngine(POLICY)
        for now in range(0, case.horizon_ms + 1, 1000):
            engine.evaluate(case.observations, now)
            for attribute in DIAGNOSTIC_MEMORY_FIELD_ATTRIBUTES.values():
                value = getattr(engine, attribute)
                if value not in (None, [], {}, 0):
                    activated.add(attribute)
    assert activated == set(DIAGNOSTIC_MEMORY_FIELD_ATTRIBUTES.values())


def _observation_payload() -> ObservationPayload:
    return ObservationPayload.model_validate(
        snap(1, 0, retained=0, displayed=0, throughput=0).model_dump(
            include=set(ObservationPayload.model_fields)
        )
    )
