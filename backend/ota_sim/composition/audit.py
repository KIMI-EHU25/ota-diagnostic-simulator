"""UTC audit records kept apart from deterministic core calculations."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime


@dataclass(frozen=True)
class AuditRecord:
    """A per-session ordered audit entry with a separately sourced UTC time."""

    session_sequence: int
    sim_ms: int
    recorded_at_utc: datetime
    event_type: str
    detail: str


class AuditJournal:
    """Assigns one monotonic session sequence across simultaneous event kinds."""

    def __init__(self, clock: Callable[[], datetime] | None = None) -> None:
        self._clock = clock or (lambda: datetime.now(UTC))
        self._next_sequence = 1
        self._records: list[AuditRecord] = []

    def record(self, *, sim_ms: int, event_type: str, detail: str) -> AuditRecord:
        timestamp = self._clock()
        if timestamp.tzinfo is None:
            raise ValueError("audit clock must return a timezone-aware datetime")
        record = AuditRecord(
            session_sequence=self._next_sequence,
            sim_ms=sim_ms,
            recorded_at_utc=timestamp.astimezone(UTC),
            event_type=event_type,
            detail=detail,
        )
        self._next_sequence += 1
        self._records.append(record)
        return record

    @property
    def records(self) -> tuple[AuditRecord, ...]:
        return tuple(self._records)
