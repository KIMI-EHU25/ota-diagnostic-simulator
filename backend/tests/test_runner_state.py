"""The administrative runner state is a separate, strict type and store vocabulary."""

from __future__ import annotations

import dataclasses
import inspect
from uuid import uuid4

import pytest
from pydantic import ValidationError

from ota_sim.observation.contracts import ObservedSnapshot
from ota_sim.runner import RunnerState, RunnerStatus
from ota_sim.simulation.engine import SimulationState


def test_runner_state_exposes_state_clock_speed_and_epoch_without_simulation_fields() -> None:
    session_id = uuid4()
    state = RunnerState(
        session_id=session_id,
        state=RunnerStatus.RESTART_PAUSED,
        sim_ms=123000,
        speed=60,
        owner_epoch=7,
        last_event_id=22,
        pause_reason="BACKEND_RESTART",
    )
    assert state.state is RunnerStatus.RESTART_PAUSED
    assert state.sim_ms == 123000
    assert state.speed == 60
    assert state.owner_epoch == 7
    assert state.last_event_id == 22
    assert set(RunnerState.model_fields) == {
        "session_id",
        "state",
        "sim_ms",
        "speed",
        "owner_epoch",
        "last_event_id",
        "pause_reason",
        "stop_reason",
        "started_at",
        "finished_at",
    }
    # The lifecycle vocabulary is closed and contains no OTA stage.
    assert {item.value for item in RunnerStatus} == {
        "CREATED",
        "RUNNING",
        "OPERATOR_PAUSED",
        "RESTART_PAUSED",
        "FINISHED",
        "CANCELLED",
    }
    assert not any(item.value in {"DOWNLOADING", "COMPLETED", "FAILED"} for item in RunnerStatus)


def test_runner_state_forbids_simulation_or_observation_fields_and_bad_speeds() -> None:
    base = {
        "session_id": uuid4(),
        "state": "RUNNING",
        "sim_ms": 0,
        "speed": "instant",
        "owner_epoch": 1,
        "last_event_id": 1,
    }
    for field, value in (
        ("stage", "DOWNLOADING"),
        ("downloaded_bytes", 1),
        ("seed", 42),
        ("faults", {}),
        ("observer", "anything"),
    ):
        with pytest.raises(ValidationError):
            RunnerState.model_validate({**base, field: value})
    for speed in (7, 0, True, "60", "fast"):
        with pytest.raises(ValidationError):
            RunnerState.model_validate({**base, "speed": speed})
    with pytest.raises(ValidationError):
        RunnerState.model_validate({**base, "state": "PAUSED"})
    with pytest.raises(ValidationError):
        RunnerState.model_validate({**base, "sim_ms": -1})
    with pytest.raises(ValidationError):
        RunnerState.model_validate({**base, "owner_epoch": -1})


def test_runner_state_is_not_simulation_or_observed_state_and_has_no_store_on_engines() -> None:
    simulation_fields = {field.name for field in dataclasses.fields(SimulationState)}
    observed_fields = set(ObservedSnapshot.model_fields)
    runner_fields = set(RunnerState.model_fields)
    # The only shared name is the virtual clock; no simulation, fault, counter or
    # observation value crosses into the administrative runner type.
    assert runner_fields & simulation_fields == {"sim_ms"}
    assert runner_fields.isdisjoint(observed_fields)
    # The engine APIs accept no RunnerState or session handle.
    from ota_sim.diagnostics.engine import DiagnosticEngine
    from ota_sim.simulation.engine import SimulationEngine

    assert "runner" not in inspect.signature(DiagnosticEngine.evaluate).parameters
    assert "runner" not in inspect.signature(SimulationEngine.step).parameters
    assert set(SimulationState.__dataclass_fields__) == simulation_fields
