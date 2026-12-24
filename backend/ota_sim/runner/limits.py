"""Runner control limits, configurable through the process settings."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

MAX_SESSIONS_ENV = "OTA_MAX_SESSIONS"
MAX_LIVE_SESSIONS_ENV = "OTA_MAX_LIVE_SESSIONS"
MAX_BATCH_SESSIONS_ENV = "OTA_MAX_BATCH_SESSIONS"
MAX_TELEMETRY_SAMPLES_ENV = "OTA_MAX_TELEMETRY_SAMPLES"
MAX_EVENT_ROWS_ENV = "OTA_MAX_EVENT_ROWS"


class LimitsError(RuntimeError):
    """A limit environment variable is malformed; the message names the variable."""


def _positive_int(environ: Mapping[str, str], name: str, default: int) -> int:
    raw = environ.get(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise LimitsError(f"{name} must be a positive integer") from None
    if value < 1:
        raise LimitsError(f"{name} must be a positive integer")
    return value


@dataclass(frozen=True, slots=True)
class Limits:
    """Per-session and global limits. Defaults are the published product defaults."""

    max_sessions: int = 1000
    max_live_sessions: int = 10
    max_batch_sessions: int = 500
    max_telemetry_samples: int = 20_000
    max_event_rows: int = 100_000

    @classmethod
    def from_environ(cls, environ: Mapping[str, str] | None = None) -> Limits:
        source = os.environ if environ is None else environ
        return cls(
            max_sessions=_positive_int(source, MAX_SESSIONS_ENV, 1000),
            max_live_sessions=_positive_int(source, MAX_LIVE_SESSIONS_ENV, 10),
            max_batch_sessions=_positive_int(source, MAX_BATCH_SESSIONS_ENV, 500),
            max_telemetry_samples=_positive_int(source, MAX_TELEMETRY_SAMPLES_ENV, 20_000),
            max_event_rows=_positive_int(source, MAX_EVENT_ROWS_ENV, 100_000),
        )
