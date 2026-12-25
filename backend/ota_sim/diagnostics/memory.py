"""Strict, versioned checkpoint model for diagnostic rule memory.

The diagnostic checkpoint stores only state that rules and timers derived from
delivered reports. Delivered reports, findings and diagnostic events are
reloaded from their own stored rows by ``DiagnosticEngine.restore`` and are
never copied into this model.
"""

from __future__ import annotations

from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StrictInt, model_validator

NonNegativeInt = Annotated[StrictInt, Field(ge=0)]
SequenceNumber = Annotated[StrictInt, Field(ge=1)]


class DiagnosticMemory(BaseModel):
    """Rule and timing state needed to continue diagnostic evaluation.

    Every field mirrors one private attribute of ``DiagnosticEngine``; the
    mapping is asserted by the engine state tests. A new rule-memory attribute
    must be added here and loaded by ``restore`` or the engine state comparison
    fails.
    """

    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        strict=True,
        validate_default=True,
        allow_inf_nan=False,
    )

    memory_version: Literal[1, 2] = 2

    # Evaluation clock and gap markers accepted from the report stream.
    last_evaluated_sim_ms: NonNegativeInt | None
    heartbeat_gap_sequences: list[SequenceNumber]
    source_gap_sequences: list[SequenceNumber]

    # Telemetry-stale generation and fresh-epoch bookkeeping.
    stale_generation: NonNegativeInt
    last_accepted_stale_generation: NonNegativeInt
    fresh_epoch_start_sim_ms: NonNegativeInt | None
    fresh_epoch_start_delivered_sim_ms: NonNegativeInt | None

    # Telemetry-stale recovery sample counter and the three sample stamps.
    stale_recovery_count: NonNegativeInt
    stale_recovery_last_source_ms: NonNegativeInt | None
    stale_recovery_first_source_ms: NonNegativeInt | None
    stale_recovery_first_delivered_sim_ms: NonNegativeInt | None

    # Per-rule timers and bookkeeping.
    cooldown_until: dict[str, NonNegativeInt]
    evidence_reset_sim_ms: dict[str, NonNegativeInt]
    pending_start: dict[str, NonNegativeInt]
    low_recovery_start: NonNegativeInt | None
    low_pattern_start_sim_ms: NonNegativeInt | None = None
    mismatch_clear_start: NonNegativeInt | None
    retry_quiet_reset_sim_ms: NonNegativeInt | None

    # Retry increments counted since the fresh epoch, as three parallel lists.
    retry_events: list[NonNegativeInt]
    retry_event_sequences: list[SequenceNumber]
    retry_event_source_sims: list[NonNegativeInt]

    @model_validator(mode="after")
    def validate_memory_consistency(self) -> Self:
        if self.last_accepted_stale_generation > self.stale_generation:
            raise ValueError("last accepted stale generation cannot exceed the stale generation")
        if (self.fresh_epoch_start_sim_ms is None) != (
            self.fresh_epoch_start_delivered_sim_ms is None
        ):
            raise ValueError("both fresh-epoch start stamps must be set or both absent")
        recovery_stamps = (
            self.stale_recovery_last_source_ms,
            self.stale_recovery_first_source_ms,
            self.stale_recovery_first_delivered_sim_ms,
        )
        if self.stale_recovery_count == 0 and any(stamp is not None for stamp in recovery_stamps):
            raise ValueError("a zero recovery count requires absent recovery stamps")
        if self.stale_recovery_count > 0 and any(stamp is None for stamp in recovery_stamps):
            raise ValueError("a positive recovery count requires every recovery stamp")
        if not (
            len(self.retry_events)
            == len(self.retry_event_sequences)
            == len(self.retry_event_source_sims)
        ):
            raise ValueError("the three retry lists must have equal lengths")
        if len(set(self.heartbeat_gap_sequences)) != len(self.heartbeat_gap_sequences):
            raise ValueError("heartbeat gap sequences must be unique")
        if len(set(self.source_gap_sequences)) != len(self.source_gap_sequences):
            raise ValueError("source gap sequences must be unique")
        return self
