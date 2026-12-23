"""Typed administrative runner state, separate from simulation and observed data."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StrictInt

from ota_sim.persistence.events import PlaybackSpeed


class RunnerStatus(StrEnum):
    CREATED = "CREATED"
    RUNNING = "RUNNING"
    OPERATOR_PAUSED = "OPERATOR_PAUSED"
    RESTART_PAUSED = "RESTART_PAUSED"
    FINISHED = "FINISHED"
    CANCELLED = "CANCELLED"


class RunnerState(BaseModel):
    """The administrative lifecycle row for one simulation session.

    ``sim_ms`` is the virtual clock, ``speed`` is the playback speed chosen at
    creation and ``owner_epoch`` names the runner owner that last started or
    resumed the session. None of these fields belongs to the simulation or to the
    delivered observation vocabulary.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: UUID
    state: RunnerStatus
    sim_ms: StrictInt = Field(ge=0)
    speed: PlaybackSpeed
    owner_epoch: StrictInt = Field(ge=0)
    last_event_id: StrictInt = Field(ge=0)
    pause_reason: str | None = None
    stop_reason: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None

    @classmethod
    def from_row(cls, row: object) -> RunnerState:
        mapping = dict(row)  # type: ignore[arg-type]
        speed = mapping["speed"]
        if isinstance(speed, str) and speed != "instant":
            speed = int(speed)
        return cls(
            session_id=mapping["session_id"],
            state=RunnerStatus(mapping["runner_state"]),
            sim_ms=int(mapping["sim_ms"]),
            speed=speed,
            owner_epoch=int(mapping["owner_epoch"]),
            last_event_id=int(mapping["last_event_id"]),
            pause_reason=mapping["pause_reason"],
            stop_reason=mapping["stop_reason"],
            started_at=mapping["started_at"],
            finished_at=mapping["finished_at"],
        )
