"""Injectable monotonic clock used for runner waiting.

The runner does not call ``time.monotonic`` or ``asyncio.sleep`` directly for
its tick cadence: it asks a :class:`Clock`. Production uses :class:`SystemClock`;
tests can use :class:`ManualClock`, so a simulated day of pause costs no real
time.
"""

from __future__ import annotations

import asyncio
import time
from typing import Protocol, runtime_checkable

__all__ = ["Clock", "ManualClock", "SystemClock"]


@runtime_checkable
class Clock(Protocol):
    """The two clock operations the runner needs."""

    def monotonic(self) -> float:
        """Seconds on a monotonic clock; only differences are meaningful."""
        ...

    async def sleep(self, seconds: float) -> None:
        """Wait for ``seconds`` of this clock's time."""
        ...


class SystemClock:
    """Wall-clock implementation backed by ``time.monotonic`` and ``asyncio.sleep``."""

    __slots__ = ()

    def monotonic(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class ManualClock:
    """Deterministic clock for tests; time moves only through :meth:`advance`.

    A positive sleep registers a waiter and resumes once :meth:`advance` has
    moved the clock to or past its deadline. A non-positive sleep yields once
    instead, so an ``instant`` playback loop still gives other tasks a turn.
    """

    __slots__ = ("_now", "_waiters", "sleeps")

    def __init__(self, start: float = 0.0) -> None:
        self._now = float(start)
        self._waiters: list[tuple[float, asyncio.Future[None]]] = []
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self._now

    async def sleep(self, seconds: float) -> None:
        requested = max(0.0, float(seconds))
        self.sleeps.append(requested)
        if requested == 0.0:
            await asyncio.sleep(0)
            return
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[None] = loop.create_future()
        self._waiters.append((self._now + requested, waiter))
        try:
            await waiter
        finally:
            self._waiters = [
                (deadline, pending) for deadline, pending in self._waiters if pending is not waiter
            ]

    @property
    def pending_sleeps(self) -> int:
        """How many sleepers are still waiting."""
        return len(self._waiters)

    def advance(self, seconds: float) -> None:
        """Move the clock forward and wake every sleeper whose deadline has passed."""
        if seconds < 0:
            raise ValueError("cannot move a monotonic clock backwards")
        self._now += float(seconds)
        remaining: list[tuple[float, asyncio.Future[None]]] = []
        for deadline, waiter in self._waiters:
            if deadline <= self._now:
                if not waiter.done():
                    waiter.set_result(None)
            else:
                remaining.append((deadline, waiter))
        self._waiters = remaining
