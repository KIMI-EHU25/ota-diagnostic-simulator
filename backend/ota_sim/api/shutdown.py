"""Abort connections that are still open ten seconds after SIGTERM.

A response can be larger than the socket buffers: the route function has returned,
but Uvicorn is still waiting to write the bytes.  A polite close waits for a client
that may never read.  Every HTTP connection is tracked here so the signal handler can
abort the remaining transports after the same ten-second limit, whatever the route
was asked for.  A slow client that finishes inside the limit still gets its answer.
"""

from __future__ import annotations

import asyncio
import contextlib
from typing import Any

ABORT_AFTER_SIGTERM_SECONDS = 10.0


def transport_of(send: Any) -> Any | None:
    """The asyncio transport under an ASGI ``send`` callable, when it can be found."""

    seen: set[int] = set()
    pending: list[Any] = [send]
    while pending:
        candidate = pending.pop()
        if id(candidate) in seen:
            continue
        seen.add(id(candidate))
        owner = getattr(candidate, "__self__", None)
        transport = getattr(owner, "transport", None)
        if transport is not None and callable(getattr(transport, "abort", None)):
            return transport
        try:
            closure = getattr(candidate, "__closure__", None)
        except Exception:  # pragma: no cover - defensive only
            closure = None
        for cell in closure or ():
            try:
                value = cell.cell_contents
            except ValueError:
                continue
            if callable(value):
                pending.append(value)
        func = getattr(candidate, "func", None)
        if callable(func):
            pending.append(func)
    return None


class ConnectionRegistry:
    """Open HTTP transports and the one ten-second abort timer after a signal."""

    def __init__(self) -> None:
        self._transports: dict[int, Any] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._timer: asyncio.TimerHandle | None = None

    def remember(self, send: Any) -> Any | None:
        transport = transport_of(send)
        # Remove transports whose connection has already closed; an open transport
        # stays here after the response function has returned, because Uvicorn may
        # still be writing its bytes when SIGTERM arrives.
        for key, known in list(self._transports.items()):
            with contextlib.suppress(Exception):
                if known.is_closing():
                    self._transports.pop(key, None)
        if transport is not None:
            self._transports[id(transport)] = transport
        return transport

    def forget(self, transport: Any | None) -> None:
        if transport is not None:
            self._transports.pop(id(transport), None)

    def abort_all(self) -> None:
        for transport in list(self._transports.values()):
            with contextlib.suppress(Exception):
                transport.abort()
        self._transports.clear()

    def schedule_abort(self, loop: asyncio.AbstractEventLoop | None = None) -> None:
        """Arrange one abort pass ten seconds after the signal (idempotent)."""

        target = loop or self._loop
        if target is None:
            return
        self._loop = target
        if self._timer is not None and not self._timer.cancelled():
            return
        with contextlib.suppress(RuntimeError):
            self._timer = target.call_later(ABORT_AFTER_SIGTERM_SECONDS, self.abort_all)


class ConnectionAbortMiddleware:
    """Remember each HTTP request's transport until its bytes have been sent."""

    def __init__(self, app: Any, connections: ConnectionRegistry) -> None:
        self.app = app
        self.connections = connections

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        self.connections.remember(send)
        await self.app(scope, receive, send)


__all__ = [
    "ABORT_AFTER_SIGTERM_SECONDS",
    "ConnectionAbortMiddleware",
    "ConnectionRegistry",
    "transport_of",
]
