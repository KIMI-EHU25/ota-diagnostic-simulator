"""Rolling achieved-speed measurement for runner sessions.

The runner records one sample after every committed tick. :meth:`SpeedMeter.achieved`
then answers over the most recent ``window_seconds`` of real time only: an old
fast phase must not keep the number high after the runner slows down, and the
runner never uses the number to catch up.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right, insort_right
from collections.abc import Hashable
from dataclasses import dataclass

__all__ = ["DEFAULT_WINDOW_SECONDS", "SpeedMeter"]

DEFAULT_WINDOW_SECONDS = 10.0
# Keep two windows: the anchor for the current window plus a full previous one,
# so a short gap between ticks does not erase the only usable anchor.
_RETAINED_WINDOWS = 2


@dataclass(frozen=True, slots=True)
class _Sample:
    at: float
    sim_ms: int


def _sample_at(sample: _Sample) -> float:
    return sample.at


class SpeedMeter:
    """Per-session rate of simulated seconds per real second over a rolling window."""

    __slots__ = ("_samples", "_window_seconds")

    def __init__(self, window_seconds: float = DEFAULT_WINDOW_SECONDS) -> None:
        if window_seconds <= 0:
            raise ValueError("window_seconds must be positive")
        self._window_seconds = float(window_seconds)
        self._samples: dict[Hashable, list[_Sample]] = {}

    @property
    def window_seconds(self) -> float:
        return self._window_seconds

    def reset(self, session_id: Hashable) -> None:
        """Forget a session: on pause, on a speed change and when it ends."""
        self._samples.pop(session_id, None)

    def clear(self) -> None:
        self._samples.clear()

    def sample_count(self, session_id: Hashable) -> int:
        """Number of retained samples; exposed so tests can see pruning."""
        samples = self._samples.get(session_id)
        return 0 if samples is None else len(samples)

    def record(self, session_id: Hashable, at: float, sim_ms: int) -> None:
        """Remember simulated time ``sim_ms`` observed at real time ``at``."""
        samples = self._samples.setdefault(session_id, [])
        insort_right(samples, _Sample(at=float(at), sim_ms=int(sim_ms)), key=_sample_at)
        # Samples earlier than the latest one by more than two windows cannot be
        # the anchor of any future window and are dropped.
        keep_from = samples[-1].at - self._window_seconds * _RETAINED_WINDOWS
        drop = bisect_left(samples, keep_from, key=_sample_at)
        if drop:
            del samples[:drop]

    def achieved(self, session_id: Hashable, now: float) -> float | None:
        """Return achieved speed at ``now``, or ``None`` while there is not enough data.

        A result needs one sample at or before ``now - window_seconds`` and at
        least one later sample. The anchor is the latest such old sample and the
        latest sample closes the interval. The rate is simulated seconds (not
        milliseconds) per real second, clamped to zero and rounded to 3 decimals.
        """
        samples = self._samples.get(session_id)
        if not samples:
            return None
        cutoff = float(now) - self._window_seconds
        anchor_index = bisect_right(samples, cutoff, key=_sample_at) - 1
        if anchor_index < 0 or anchor_index >= len(samples) - 1:
            return None
        anchor = samples[anchor_index]
        latest = samples[-1]
        elapsed = latest.at - anchor.at
        if elapsed <= 0:
            return None
        rate = (latest.sim_ms - anchor.sim_ms) / 1000.0 / elapsed
        return round(max(0.0, rate), 3)
