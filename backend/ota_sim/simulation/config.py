"""Validated, JSON-serializable input to the private simulation."""

from __future__ import annotations

import itertools
from decimal import Decimal
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ota_sim.observation.contracts import (
    MAX_BYTES,
    MAX_LATENCY_MS,
    MAX_SEQUENCE,
    MAX_THROUGHPUT_MBPS,
    MAX_TIME_MS,
    Identifier,
)

TICK_MS = 1000
DEFAULT_HEARTBEAT_MS = 5000
DEFAULT_WATCHDOG_MS = 14_400_000


def _require_tick_multiple(value: int, name: str) -> None:
    if value % TICK_MS:
        raise ValueError(f"{name} must be a multiple of {TICK_MS} ms")


class TransferFreeze(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    at_download_ms: int = Field(ge=0, le=MAX_TIME_MS)
    timeout_ms: int = Field(default=300_000, ge=130_000, le=1_800_000)

    @model_validator(mode="after")
    def validate_ticks(self) -> Self:
        _require_tick_multiple(self.at_download_ms, "transfer_freeze.at_download_ms")
        _require_tick_multiple(self.timeout_ms, "transfer_freeze.timeout_ms")
        return self


class DisplayFreeze(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    at_download_ms: int = Field(ge=0, le=MAX_TIME_MS)
    until_download_ms: int = Field(gt=0, le=MAX_TIME_MS)
    frozen_pct: Decimal = Field(ge=0, le=100, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_window(self) -> Self:
        _require_tick_multiple(self.at_download_ms, "display_freeze.at_download_ms")
        _require_tick_multiple(self.until_download_ms, "display_freeze.until_download_ms")
        if self.until_download_ms <= self.at_download_ms:
            raise ValueError("display freeze must end after it starts")
        return self


class TelemetrySuppression(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    after_download_ms: int = Field(ge=0, le=MAX_TIME_MS)
    resume_at_download_ms: int | None = Field(default=None, gt=0, le=MAX_TIME_MS)

    @model_validator(mode="after")
    def validate_window(self) -> Self:
        _require_tick_multiple(self.after_download_ms, "telemetry_suppression.after_download_ms")
        if self.resume_at_download_ms is not None:
            _require_tick_multiple(
                self.resume_at_download_ms,
                "telemetry_suppression.resume_at_download_ms",
            )
            if self.resume_at_download_ms <= self.after_download_ms:
                raise ValueError("telemetry delivery must resume after suppression begins")
        return self


class NetworkOutage(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    at_download_ms: int = Field(ge=0, le=MAX_TIME_MS)
    duration_ms: int = Field(gt=0, le=MAX_TIME_MS)

    @model_validator(mode="after")
    def validate_ticks(self) -> Self:
        _require_tick_multiple(self.at_download_ms, "network_outage.at_download_ms")
        _require_tick_multiple(self.duration_ms, "network_outage.duration_ms")
        return self


class CheckpointLoss(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    at_retained_bytes: int = Field(gt=0, le=MAX_BYTES)
    rollback_bytes: int = Field(ge=0, le=MAX_BYTES)
    wait_ms: int = Field(ge=0, le=MAX_TIME_MS)

    @model_validator(mode="after")
    def validate_loss(self) -> Self:
        if self.rollback_bytes > self.at_retained_bytes:
            raise ValueError("rollback_bytes cannot exceed at_retained_bytes")
        _require_tick_multiple(self.wait_ms, "checkpoint_loss.wait_ms")
        return self


class Faults(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    transfer_freeze: TransferFreeze | None = None
    display_freeze: DisplayFreeze | None = None
    telemetry_suppression: TelemetrySuppression | None = None
    network_outages: tuple[NetworkOutage, ...] = ()
    checkpoint_losses: tuple[CheckpointLoss, ...] = ()
    verification_failure: bool = False
    post_install_check_failure: bool = False

    @model_validator(mode="after")
    def validate_schedules(self) -> Self:
        ordered = sorted(self.network_outages, key=lambda item: item.at_download_ms)
        for earlier, later in itertools.pairwise(ordered):
            if earlier.at_download_ms + earlier.duration_ms > later.at_download_ms:
                raise ValueError("network outages must not overlap")
        if (
            self.telemetry_suppression
            and self.telemetry_suppression.resume_at_download_ms is not None
        ) and self.telemetry_suppression.resume_at_download_ms <= (
            self.telemetry_suppression.after_download_ms
        ):
            raise ValueError("resume must follow suppression")
        triggers = [item.at_retained_bytes for item in self.checkpoint_losses]
        if len(triggers) != len(set(triggers)):
            raise ValueError("checkpoint loss triggers must be unique")
        return self


class SimulationConfig(BaseModel):
    """Complete private configuration for one synthetic session."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    seed: int = Field(default=42, ge=0, le=MAX_SEQUENCE)
    jitter_ms: Literal[0] = 0
    vehicle_id: Identifier = "SYN-VEH-001"
    vehicle_profile: Identifier = "synthetic-sedan-lr-v1"
    initial_version: Identifier = "SYN-1.4.0"
    target_version: Identifier = "SYN-1.5.0"
    package_size_bytes: int = Field(default=1_000_000_000, gt=0, le=MAX_BYTES)
    bandwidth_mbps: Decimal = Field(
        default=Decimal("10"), ge=0, le=MAX_THROUGHPUT_MBPS, allow_inf_nan=False
    )
    heartbeat_ms: int = Field(default=DEFAULT_HEARTBEAT_MS, ge=TICK_MS, le=MAX_TIME_MS)
    storage_available_bytes: int = Field(default=64_000_000_000, ge=0, le=MAX_BYTES)
    latency_ms: int = Field(default=35, ge=0, le=MAX_LATENCY_MS)

    idle_ms: int = Field(default=1_000, ge=TICK_MS, le=MAX_TIME_MS)
    update_available_ms: int = Field(default=4_000, ge=TICK_MS, le=MAX_TIME_MS)
    precheck_ms: int = Field(default=20_000, ge=TICK_MS, le=MAX_TIME_MS)
    connecting_ms: int = Field(default=15_000, ge=TICK_MS, le=MAX_TIME_MS)
    reconnect_ms: int = Field(default=1_000, ge=TICK_MS, le=MAX_TIME_MS)
    verification_ms: int = Field(default=60_000, ge=TICK_MS, le=MAX_TIME_MS)
    ready_hold_ms: int = Field(default=5_000, ge=TICK_MS, le=MAX_TIME_MS)
    installation_ms: int = Field(default=180_000, ge=TICK_MS, le=MAX_TIME_MS)
    post_install_check_ms: int = Field(default=10_000, ge=TICK_MS, le=MAX_TIME_MS)
    watchdog_ms: int = Field(default=DEFAULT_WATCHDOG_MS, ge=TICK_MS, le=MAX_TIME_MS)
    faults: Faults = Field(default_factory=Faults)

    @model_validator(mode="after")
    def validate_configuration(self) -> Self:
        for name in (
            "heartbeat_ms",
            "idle_ms",
            "update_available_ms",
            "precheck_ms",
            "connecting_ms",
            "reconnect_ms",
            "verification_ms",
            "ready_hold_ms",
            "installation_ms",
            "post_install_check_ms",
            "watchdog_ms",
        ):
            _require_tick_multiple(getattr(self, name), name)
        if self.initial_version == self.target_version:
            raise ValueError("initial_version and target_version must differ")
        if not self.bandwidth_mbps.is_finite():
            raise ValueError("bandwidth_mbps must be finite")
        for loss in self.faults.checkpoint_losses:
            if loss.at_retained_bytes >= self.package_size_bytes:
                raise ValueError("checkpoint loss must trigger before package completion")
        if (
            self.faults.display_freeze
            and self.faults.display_freeze.until_download_ms > self.watchdog_ms
        ):
            raise ValueError("display freeze must end inside the watchdog horizon")
        return self

    def download_start_sim_ms(self) -> int:
        return self.idle_ms + self.update_available_ms + self.precheck_ms + self.connecting_ms


PLAYBACK_SPEEDS: tuple[int, ...] = (1, 5, 10, 30, 60, 120)
ALLOWED_PLAYBACK_SPEEDS: frozenset[int | str] = frozenset({*PLAYBACK_SPEEDS, "instant"})


def validate_playback_speed(speed: object) -> int | str:
    """Reject negative, fractional and unlisted playback speeds."""

    if isinstance(speed, bool):
        raise ValueError("unsupported playback speed")
    if speed == "instant":
        return "instant"
    if isinstance(speed, int) and speed in PLAYBACK_SPEEDS:
        return speed
    raise ValueError("unsupported playback speed")
