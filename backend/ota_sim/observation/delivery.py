"""Sequencing, suppression and freshness helpers for delivered observations."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

from ota_sim.observation.contracts import (
    TERMINAL_STAGES,
    ObservationPayload,
    ObservedSnapshot,
    parse_delivered_report,
)

NonNegativeInt = Annotated[StrictInt, Field(ge=0)]


class SuppressionWindowMemory(BaseModel):
    """Checkpoint form of the delivery suppression window."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    after_download_ms: NonNegativeInt | None
    resume_at_download_ms: NonNegativeInt | None


class DeliveryMemory(BaseModel):
    """Checkpoint form of ``ObservationSequencer``.

    The sequence cursor and the delivered/suppressed counters are stored
    explicitly. The delivery window is the only other field the sequencer
    keeps, and it is carried here rather than rebuilt from session config.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
    )

    memory_version: Literal[1] = 1
    last_sequence: NonNegativeInt
    delivered_count: NonNegativeInt
    suppressed_count: NonNegativeInt
    delivery_window: SuppressionWindowMemory

    @model_validator(mode="after")
    def validate_counter_sum(self) -> Self:
        if self.delivered_count + self.suppressed_count != self.last_sequence:
            raise ValueError("delivered and suppressed counts must sum to last_sequence")
        return self


@dataclass(frozen=True)
class SuppressionWindow:
    """Delivery-layer suppression expressed relative to first DOWNLOADING entry.

    This is a simulated delivery condition. It is intentionally not part of the
    diagnostic policy and is never handed to the diagnostic engine.
    """

    after_download_ms: int | None = None
    resume_at_download_ms: int | None = None

    def suppresses(self, sim_ms: int, download_started_sim_ms: int | None) -> bool:
        if self.after_download_ms is None:
            return False
        if download_started_sim_ms is None:
            return False
        elapsed = sim_ms - download_started_sim_ms
        if elapsed <= self.after_download_ms:
            return False
        return not (
            self.resume_at_download_ms is not None and elapsed >= self.resume_at_download_ms
        )


@dataclass
class ObservationSequencer:
    """Assigns monotonically increasing source sequences per session.

    A suppressed report still consumes a source sequence because it existed at the
    vehicle. This leaves a visible sequence gap when delivery later resumes.
    """

    last_sequence: int = 0
    delivered_count: int = 0
    suppressed_count: int = 0
    delivery_window: SuppressionWindow = field(default_factory=SuppressionWindow)

    def export_memory(self) -> DeliveryMemory:
        """Return the delivery checkpoint state; it needs no session object."""

        window = self.delivery_window
        return DeliveryMemory(
            last_sequence=self.last_sequence,
            delivered_count=self.delivered_count,
            suppressed_count=self.suppressed_count,
            delivery_window=SuppressionWindowMemory(
                after_download_ms=window.after_download_ms,
                resume_at_download_ms=window.resume_at_download_ms,
            ),
        )

    @classmethod
    def restore(cls, memory: DeliveryMemory | Mapping[str, Any]) -> ObservationSequencer:
        """Rebuild a sequencer from its memory alone (no session or config)."""

        if not isinstance(memory, DeliveryMemory):
            memory = DeliveryMemory.model_validate(memory)
        return cls(
            last_sequence=memory.last_sequence,
            delivered_count=memory.delivered_count,
            suppressed_count=memory.suppressed_count,
            delivery_window=SuppressionWindow(
                after_download_ms=memory.delivery_window.after_download_ms,
                resume_at_download_ms=memory.delivery_window.resume_at_download_ms,
            ),
        )

    def register(
        self,
        payload: ObservationPayload,
        *,
        sim_ms: int,
        heartbeat: bool,
        download_started_sim_ms: int | None,
    ) -> ObservedSnapshot | None:
        self.last_sequence += 1
        if self.delivery_window.suppresses(sim_ms, download_started_sim_ms):
            self.suppressed_count += 1
            return None
        snapshot = ObservedSnapshot(
            **payload.model_dump(),
            source_sequence=self.last_sequence,
            source_sim_ms=sim_ms,
            delivered_sim_ms=sim_ms,
            heartbeat=heartbeat,
            terminal_report=payload.reported_stage in TERMINAL_STAGES,
        )
        # Round-trip through the strict delivered-report boundary.
        snapshot = parse_delivered_report(snapshot.model_dump())
        self.delivered_count += 1
        return snapshot
