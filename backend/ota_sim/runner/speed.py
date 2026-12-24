"""Rolling achieved-speed measurement for runner sessions.

The runner records one sample after every committed tick together with the real
seconds until the next tick is expected (``1 / speed``, or zero for ``instant``).
:meth:`SpeedMeter.achieved` then answers simulated seconds per real second over
the most recent ``window_seconds`` of real time only: an old fast phase must not
keep the number high after the runner slows down, and a runner that stops
committing ticks must not keep showing its last achieved rate.

The window is measured on the real clock, so a stall shows up while it happens.
At most one expected tick interval of simulated progress is credited after the
latest sample: waiting for the next tick does not lower the rate (no flicker at
1x between ticks), while a longer stall does. Once a whole window has passed
without a committed tick the meter reports ``0.0``: it looked and nothing moved.
Before a full window of running data exists it reports ``None``. The runner
never uses the number to catch up.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right, insort_right
from collections.abc import Hashable
from dataclasses import dataclass

from ota_sim.simulation.config import TICK_MS

__all__ = ["DEFAULT_WINDOW_SECONDS", "SpeedMeter", "tick_interval"]

DEFAULT_WINDOW_SECONDS = 10.0
# Keep two windows: the anchor for the current window plus a full previous one,
# so a short gap between ticks does not erase the only usable anchor.
_RETAINED_WINDOWS = 2


def tick_interval(speed: int | str) -> float:
    """Real seconds a tick is expected to wait at ``speed``; zero for ``instant``."""

    return 0.0 if speed == "instant" else 1.0 / int(speed)


@dataclass(frozen=True, slots=True)
class _Sample:
    at: float
    sim_ms: int
    interval: float = 0.0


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

    def record(self, session_id: Hashable, at: float, sim_ms: int, interval: float = 0.0) -> None:
        """Remember simulated time ``sim_ms`` observed at real time ``at``.

        ``interval`` is the expected real time in seconds until the next tick at the
        current speed (``1 / speed``); zero means no expected cadence, as for
        ``instant``. A sample recorded without an interval earns no extrapolated
        progress between samples.
        """
        interval = float(interval)
        if interval < 0.0:
            raise ValueError("interval must not be negative")
        samples = self._samples.setdefault(session_id, [])
        insort_right(
            samples,
            _Sample(at=float(at), sim_ms=int(sim_ms), interval=interval),
            key=_sample_at,
        )
        # Samples earlier than the latest one by more than two windows cannot be
        # the anchor of any future window and are dropped.
        keep_from = samples[-1].at - self._window_seconds * _RETAINED_WINDOWS
        drop = bisect_left(samples, keep_from, key=_sample_at)
        if drop:
            del samples[:drop]

    def achieved(self, session_id: Hashable, now: float) -> float | None:
        """Return achieved speed at ``now``, or ``None`` while there is not enough data.

        A non-zero result needs one sample at or before ``now - window_seconds``
        and at least one later sample. The anchor is the latest such old sample; the
        window ends at ``now`` (or at the latest sample if that is later), not at
        the latest sample, so real time without a committed tick counts against
        the rate. The latest sample credits at most one expected tick interval of
        simulated progress, measured from its ``interval``, so waiting for the
        next tick keeps the rate steady while a longer stall lowers it.

        When a whole window has passed without a tick there is no later sample:
        the anchor is the latest sample, the measured rate is ``0.0``, not
        ``None``. ``None`` is returned only before any sample or before a full
        window of data exists (the time since start, resume, speed change or
        restart); the supervisor and the API also answer ``None`` for every state
        other than running and while this process has lost ownership.

        The rate is simulated seconds (not milliseconds) per real second, clamped
        to zero and rounded to 3 decimals.
        """
        samples = self._samples.get(session_id)
        if not samples:
            return None
        cutoff = float(now) - self._window_seconds
        anchor_index = bisect_right(samples, cutoff, key=_sample_at) - 1
        if anchor_index < 0:
            return None
        if anchor_index >= len(samples) - 1:
            # Every sample is at or before the window start: a whole window has
            # passed without a committed tick. We looked and nothing moved; the
            # rate is zero, not unknown.
            return 0.0
        anchor = samples[anchor_index]
        latest = samples[-1]
        end = max(float(now), latest.at)
        elapsed = end - anchor.at
        if elapsed <= 0:
            return None
        sim_ms = latest.sim_ms - anchor.sim_ms
        if latest.interval > 0.0:
            # Credit the expected progress of the tick that is still to come, but
            # never more than one interval: after that the stall is visible.
            since_latest = min(end - latest.at, latest.interval)
            sim_ms += since_latest / latest.interval * TICK_MS
        rate = sim_ms / 1000.0 / elapsed
        return round(max(0.0, rate), 3)
