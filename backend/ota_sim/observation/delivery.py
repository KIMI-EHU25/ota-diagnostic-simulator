"""Sequencing, suppression and freshness helpers for delivered observations."""

from __future__ import annotations

from dataclasses import dataclass, field

from ota_sim.observation.contracts import (
    TERMINAL_STAGES,
    ObservationPayload,
    ObservedSnapshot,
    parse_delivered_report,
)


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
