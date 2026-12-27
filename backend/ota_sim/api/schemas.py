"""Typed request and response bodies for the first API slice.

Response models mirror the technician views and the Lab scenario columns exactly.
Request models forbid unknown fields and validate speed, seed and identifiers
strictly (no bools, no numeric strings, no fractions).
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt, StringConstraints, field_validator

from ota_sim.composition.headless import ObservedOutcome
from ota_sim.observation.contracts import MAX_SEQUENCE, Identifier
from ota_sim.persistence.events import PlaybackSpeed

# A synthetic vehicle code starts with SYN- and stays inside the 64 character identifier
# limit. "SYN-" itself is the shortest code that satisfies the database prefix check.
SyntheticCode = Annotated[str, StringConstraints(pattern=r"^SYN-[A-Za-z0-9._-]{0,60}$")]

RunnerState = Literal[
    "CREATED",
    "RUNNING",
    "OPERATOR_PAUSED",
    "RESTART_PAUSED",
    "FINISHED",
    "CANCELLED",
]


class VehicleCreate(BaseModel):
    """POST /vehicles body."""

    model_config = ConfigDict(extra="forbid")

    synthetic_code: SyntheticCode
    profile: Identifier
    last_confirmed_version: Identifier


class SpeedUpdate(BaseModel):
    """PATCH /sessions/{id}/speed body; an unsupported value is a 422 everywhere."""

    model_config = ConfigDict(extra="forbid")

    speed: PlaybackSpeed


class SessionCreate(BaseModel):
    """POST /sessions body. Nothing starts a runner."""

    model_config = ConfigDict(extra="forbid")

    vehicle_id: UUID
    scenario_id: UUID
    target_version: Identifier
    seed: StrictInt = Field(default=42, ge=0, le=MAX_SEQUENCE)
    speed: PlaybackSpeed = 1


class VehicleOut(BaseModel):
    """The columns of technician.vehicles."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    synthetic_code: str
    profile: str
    last_confirmed_version: str
    created_at: datetime


class VehicleList(BaseModel):
    items: list[VehicleOut]
    next_cursor: str | None


class ScenarioOut(BaseModel):
    """The columns of private.scenario_presets exposed to the Lab."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    slug: str
    version: int
    title: str
    config: dict[str, Any]


class ScenarioList(BaseModel):
    items: list[ScenarioOut]
    next_cursor: str | None


class SessionOut(BaseModel):
    """The columns of technician.sessions, including the technician-visible state."""

    model_config = ConfigDict(extra="forbid")

    id: UUID
    vehicle_id: UUID
    synthetic_code: str
    vehicle_profile: str
    starting_version: str
    target_version: str
    runner_state: RunnerState
    pause_reason: str | None
    speed: PlaybackSpeed
    requested_speed: PlaybackSpeed
    achieved_speed: float | None = None
    sim_ms: int
    last_event_id: int
    event_numbering: Literal["public-1"]
    observed_outcome: ObservedOutcome
    duplicate_count: int
    late_count: int
    policy_hash: str
    engine_version: str
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None

    @field_validator("speed", "requested_speed", mode="before")
    @classmethod
    def decode_speed_text(cls, value: object) -> object:
        """The view stores speed as text; JSON carries a number unless it is instant."""

        if isinstance(value, str) and value != "instant":
            try:
                return int(value)
            except ValueError:
                raise ValueError("invalid playback speed") from None
        return value


class SessionList(BaseModel):
    items: list[SessionOut]
    next_cursor: str | None


class LiveOut(BaseModel):
    status: Literal["alive"]


class ReadyOut(BaseModel):
    status: Literal["ready"]


class ErrorEnvelope(BaseModel):
    """The only error body shape; documented on every non-health route."""

    code: str
    message: str
    request_id: str
    details: dict[str, Any]
