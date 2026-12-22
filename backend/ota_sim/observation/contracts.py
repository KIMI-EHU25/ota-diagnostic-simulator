"""The only vehicle-report vocabulary that crosses into diagnostics.

The models are deliberately strict: unexpected fields fail validation instead of becoming
ambient metadata. There is no reference to a session, scenario, fault, seed, or database.
"""

from __future__ import annotations

from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StringConstraints,
    model_validator,
)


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

MAX_BYTES = 1_000_000_000_000_000
MAX_THROUGHPUT_MBPS = Decimal("100000")
MAX_RETRIES = 1_000_000
MAX_LATENCY_MS = 86_400_000
MAX_SEQUENCE = 2_147_483_647
MAX_TIME_MS = 2_147_483_647

Identifier = Annotated[
    str,
    StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"),
]


class ReportableFailureCode(StrEnum):
    """Closed set of failure codes a vehicle report may carry.

    ``SIM_TIMEOUT`` is a private simulator control and is intentionally absent: a
    watchdog stop must not create a vehicle failure report.
    """

    PRECHECK_FAILED = "PRECHECK_FAILED"
    STORAGE_INSUFFICIENT = "STORAGE_INSUFFICIENT"
    TRANSFER_TIMEOUT = "TRANSFER_TIMEOUT"
    RETRY_EXHAUSTED = "RETRY_EXHAUSTED"
    VERIFICATION_FAILED = "VERIFICATION_FAILED"
    INSTALLATION_FAILED = "INSTALLATION_FAILED"
    POST_INSTALL_CHECK_FAILED = "POST_INSTALL_CHECK_FAILED"


class ObservationPayload(BaseModel):
    """Allowlisted fields a vehicle report may carry."""

    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)

    vehicle_id: Identifier
    vehicle_profile: Identifier
    reported_stage: OtaStage
    retained_bytes: StrictInt = Field(ge=0, le=MAX_BYTES)
    package_size_bytes: StrictInt = Field(gt=0, le=MAX_BYTES)
    displayed_progress_pct: Decimal = Field(ge=0, le=100)
    throughput_mbps: Decimal = Field(ge=0, le=MAX_THROUGHPUT_MBPS)
    connected: StrictBool
    retries: StrictInt = Field(ge=0, le=MAX_RETRIES)
    storage_available_bytes: StrictInt = Field(ge=0, le=MAX_BYTES)
    latency_ms: StrictInt | None = Field(default=None, ge=0, le=MAX_LATENCY_MS)
    reported_version: Identifier
    target_version: Identifier
    failure_code: ReportableFailureCode | None = None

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

    source_sequence: StrictInt = Field(ge=1, le=MAX_SEQUENCE)
    source_sim_ms: StrictInt = Field(ge=0, le=MAX_TIME_MS)
    delivered_sim_ms: StrictInt = Field(ge=0, le=MAX_TIME_MS)
    heartbeat: StrictBool
    terminal_report: StrictBool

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
