"""The only vehicle-report vocabulary that crosses into diagnostics.

The models are deliberately strict: unexpected fields fail validation instead of becoming
ambient metadata. There is no reference to a session, scenario, fault, seed, or database.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class OtaStage(StrEnum):
    IDLE = "IDLE"
    UPDATE_AVAILABLE = "UPDATE_AVAILABLE"
    PRECHECK = "PRECHECK"
    CONNECTING = "CONNECTING"
    DOWNLOADING = "DOWNLOADING"
    TRANSFER_PAUSED = "TRANSFER_PAUSED"
    RETRY_WAIT = "RETRY_WAIT"
    VERIFYING = "VERIFYING"
    READY_TO_INSTALL = "READY_TO_INSTALL"
    INSTALLING = "INSTALLING"
    POST_INSTALL_CHECK = "POST_INSTALL_CHECK"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


TERMINAL_STAGES = frozenset({OtaStage.COMPLETED, OtaStage.FAILED, OtaStage.CANCELLED})


class ObservationPayload(BaseModel):
    """Allowlisted fields a vehicle report may carry."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    vehicle_id: str = Field(min_length=1, max_length=64)
    vehicle_profile: str = Field(min_length=1, max_length=64)
    reported_stage: OtaStage
    retained_bytes: int = Field(ge=0)
    package_size_bytes: int = Field(gt=0)
    displayed_progress_pct: Decimal = Field(ge=0, le=100)
    throughput_mbps: Decimal = Field(ge=0)
    connected: bool
    retries: int = Field(ge=0)
    storage_available_bytes: int = Field(ge=0)
    latency_ms: int | None = Field(default=None, ge=0)
    reported_version: str = Field(min_length=1, max_length=64)
    target_version: str = Field(min_length=1, max_length=64)
    failure_code: str | None = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def validate_stage_fields(self) -> Self:
        if self.retained_bytes > self.package_size_bytes:
            raise ValueError("retained_bytes cannot exceed package_size_bytes")
        if self.failure_code is not None and self.reported_stage is not OtaStage.FAILED:
            raise ValueError("failure_code is only valid for a FAILED report")
        if self.reported_stage is OtaStage.FAILED and not self.failure_code:
            raise ValueError("a FAILED report must carry a failure_code")
        return self


class ObservedSnapshot(ObservationPayload):
    """A delivered, sequenced vehicle report and its virtual-time stamps."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    source_sequence: int = Field(ge=1)
    source_sim_ms: int = Field(ge=0)
    delivered_sim_ms: int = Field(ge=0)
    heartbeat: bool
    terminal_report: bool

    @model_validator(mode="after")
    def validate_delivery(self) -> Self:
        if self.delivered_sim_ms < self.source_sim_ms:
            raise ValueError("a report cannot be delivered before its source timestamp")
        if self.terminal_report != (self.reported_stage in TERMINAL_STAGES):
            raise ValueError("terminal_report must match a terminal reported_stage")
        return self

    @property
    def retained_progress_pct(self) -> Decimal:
        """Useful progress reconstructed from delivered bytes, not the owner display."""

        return Decimal(self.retained_bytes) * Decimal(100) / Decimal(self.package_size_bytes)


def parse_delivered_report(raw: object) -> ObservedSnapshot:
    """Strictly admit a delivered snapshot at the observation boundary.

    Any unexpected key, missing field, invalid range, or non-finite value is rejected.
    """

    return ObservedSnapshot.model_validate(raw)


def admit_observation_payload(raw: dict[str, object]) -> ObservationPayload:
    """Strictly admit an in-flight report payload before sequencing and delivery."""

    return ObservationPayload.model_validate(raw)
