"""Technician routes: diagnostics, events, telemetry and the live stream.

One shared reader per watched session polls the technician view at most ten times
per second and builds a Snapshot only when a value that is not part of ``clock``
changed. Numbered events are read through shared pages of 200 and are never left
out or joined. The stream is validated by the contract models before anything is
sent; a state that cannot be read or is refused ends every open stream without
sending an old state.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import signal
import threading
import time
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import text

from ota_sim.api import contract_models as contract
from ota_sim.api import technician_views as views
from ota_sim.api.errors import ApiError
from ota_sim.api.shutdown import ConnectionRegistry
from ota_sim.api.telemetry_csv import render_telemetry_csv
from ota_sim.persistence.pools import TechnicianPool

logger = logging.getLogger("ota_sim.api.technician")

PAGE = 200
PAGE_CACHE_SIZE = 32
POLL_SECONDS = 0.1
PAGE_WAIT_STEP_SECONDS = 0.2
KEEPALIVE_SECONDS = 15.0
SEND_TIMEOUT_SECONDS = 10.0
# A refresh that has not finished after this many seconds means the database is
# blocked; the stream then ends instead of sending keepalives from a frozen picture.
REFRESH_TIMEOUT_SECONDS = 4.0
CURSOR_PATTERN = re.compile(r"^[0-9]{1,10}$")

STREAM_HEADERS = {"Cache-Control": "no-store", "X-Accel-Buffering": "no"}
STREAM_MEDIA_TYPE = "text/event-stream; charset=utf-8"


def _sse(name: str, data: str) -> str:
    return f"event: {name}\ndata: {data}\n\n"


class ServerStopping(Exception):
    """A new stream was asked for while the server is stopping."""


class _Stopped(Exception):
    """The stream was stopped while it waited for a shared event page."""


def _stopping_error() -> ApiError:
    return ApiError(
        503,
        "DATABASE_UNAVAILABLE",
        message="The server is shutting down; no new stream is opened.",
    )


def _event_message(event: contract.Event) -> str:
    return f"id: {event.event_id}\nevent: session_event\ndata: {event.model_dump_json()}\n\n"


def max_streams() -> int:
    """The configured open-stream limit of this process (default 32)."""

    raw = os.environ.get("OTA_MAX_STREAMS", "32")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 32
    return value if value >= 0 else 32


@dataclass(frozen=True)
class _View:
    """One immutable moment of a watched session."""

    version: int
    last_event_id: int
    sim_ms: int
    state_json: str
    clock_json: str | None
    runner_state: str
    over: bool


class StreamRegistry:
    """Open stream places, shared readers per session and the shared page cache."""

    def __init__(self, pool: TechnicianPool) -> None:
        self.pool = pool
        self.open = 0
        self.max_page = 0
        self.stopping = False
        self._heads: dict[Any, _Head] = {}
        self._pages: OrderedDict[tuple[Any, int, int], asyncio.Task[tuple[str, int]]] = (
            OrderedDict()
        )

    # -- heads -------------------------------------------------------------
    def head_for(self, session_id: Any) -> _Head | None:
        return self._heads.get(session_id)

    def forget(self, head: _Head) -> None:
        if self._heads.get(head.sid) is head:
            self._heads.pop(head.sid, None)

    async def join(self, session_id: Any) -> _Head:
        if self.stopping:
            raise ServerStopping()
        head = self._heads.get(session_id)
        if head is None or head.stopped:
            head = _Head(self, session_id)
            self._heads[session_id] = head
        head.users += 1
        try:
            if head.view is None:
                try:
                    await asyncio.wait_for(head.refresh(), REFRESH_TIMEOUT_SECONDS)
                except TimeoutError:
                    error = TimeoutError("stream initial state timed out")
                    head.fail(error)
                    raise error from None
            if self.stopping:
                raise ServerStopping()
            if head.stopped or head.view is None:
                # The reader may have failed for another caller waiting on the same
                # lock; give that caller the same answer instead of a second 500.
                if head.error is not None:
                    raise head.error
                raise views.ContractRefused("stream initial state")
            if head.task is None:
                head.task = asyncio.create_task(
                    head.loop(), name=f"technician-stream-reader-{session_id}"
                )
        except BaseException as exc:
            head.fail(exc)
            head.release()
            raise
        return head

    # -- shared pages ------------------------------------------------------
    def page_task(self, session_id: Any, after: int, up_to: int) -> asyncio.Task[tuple[str, int]]:
        key = (session_id, after, up_to)
        task = self._pages.get(key)
        if task is None:
            task = asyncio.create_task(
                self._read_page(session_id, after, up_to),
                name=f"technician-stream-page-{session_id}-{after}",
            )
            task.add_done_callback(lambda finished: self._page_done(key, finished))
            self._pages[key] = task
            while len(self._pages) > PAGE_CACHE_SIZE:
                self._pages.popitem(last=False)
        else:
            self._pages.move_to_end(key)
        return task

    def drop_page(self, key: tuple[Any, int, int], task: asyncio.Task[Any]) -> None:
        if self._pages.get(key) is task:
            self._pages.pop(key, None)

    def _page_done(self, key: tuple[Any, int, int], task: asyncio.Task[Any]) -> None:
        """Consume the page's result; a failed/cancelled page must not stay cached."""

        if task.cancelled():
            self.drop_page(key, task)
            return
        if task.exception() is not None:
            self.drop_page(key, task)

    async def _read_page(self, session_id: Any, after: int, up_to: int) -> tuple[str, int]:
        async with self.pool.connect() as conn:
            rows = await views.select_events(conn, session_id, after=after, up_to=up_to, limit=PAGE)
        events = [views.event_from_row(row) for row in rows]
        numbers = [event.event_id for event in events]
        if numbers != list(range(after + 1, after + 1 + len(numbers))):
            raise views.ContractRefused("event page numbers")
        if not events:
            raise views.ContractRefused("event page empty before its bound")
        self.max_page = max(self.max_page, len(events))
        return "".join(_event_message(event) for event in events), events[-1].event_id

    # -- shutdown ----------------------------------------------------------
    def stop_all(self) -> None:
        """End every open stream (used by SIGTERM/SIGINT and lifespan shutdown)."""

        self.stopping = True
        for head in list(self._heads.values()):
            head.stop()


class _Head:
    """One reader per watched session, shared by all streams of that session."""

    def __init__(self, registry: StreamRegistry, session_id: Any) -> None:
        self.registry = registry
        self.sid = session_id
        self.users = 0
        self.version = 0
        self.view: _View | None = None
        self.body: dict[str, Any] | None = None
        self.state_json = ""
        self.key: Any = None
        self.lock = asyncio.Lock()
        self.changed = asyncio.Event()
        self.stopped = False
        self.error: BaseException | None = None
        self.last_ok = time.monotonic()
        self.task: asyncio.Task[None] | None = None

    # -- key of the values outside ``clock`` --------------------------------
    def _key_from_row(self, row: dict[str, Any]) -> Any:
        achieved = views.achieved_speed_for(self.sid) if row["runner_state"] == "RUNNING" else None
        return (
            row["sim_ms"],
            row["runner_state"],
            views._speed_value(row["speed"]),
            row["pause_reason"],
            row["last_event_id"],
            row["observed_outcome"],
            row["duplicate_count"],
            row["late_count"],
            row["started_at"] is not None,
            row["finished_at"] is not None,
            achieved,
        )

    def _key_from_snapshot(self, snapshot: contract.Snapshot) -> Any:
        session = snapshot.session
        return (
            session.sim_ms,
            session.runner_state,
            session.speed,
            session.pause_reason,
            session.last_event_id,
            session.observed_outcome,
            session.duplicate_count,
            session.late_count,
            session.started_at is not None,
            session.finished_at is not None,
            session.achieved_speed,
        )

    async def _small(self) -> dict[str, Any] | None:
        query = text(
            "SELECT sim_ms, runner_state, speed, pause_reason, last_event_id, "
            "observed_outcome, duplicate_count, late_count, started_at, finished_at "
            "FROM technician.sessions WHERE id = :session_id"
        )
        async with self.registry.pool.connect() as conn:
            row = (await conn.execute(query, {"session_id": self.sid})).mappings().first()
        return dict(row) if row is not None else None

    async def read_head(self) -> int | None:
        """The public position in the database now, or None when the session is gone."""

        query = text("SELECT last_event_id FROM technician.sessions WHERE id = :session_id")
        async with self.registry.pool.connect() as conn:
            row = (await conn.execute(query, {"session_id": self.sid})).mappings().first()
        return None if row is None else int(row["last_event_id"])

    # -- refresh -----------------------------------------------------------
    async def refresh(self) -> None:
        async with self.lock:
            if self.stopped:
                return
            row = await self._small()
            if row is None:
                raise views.SessionAbsent(str(self.sid))
            key = self._key_from_row(row)
            if self.view is not None and key == self.key:
                self.last_ok = time.monotonic()
                return
            async with views.read_moment(self.registry.pool) as conn:
                snapshot = await views.build_snapshot(conn, self.sid)
            key = self._key_from_snapshot(snapshot)
            body = snapshot.clock_free()
            over = snapshot.session.runner_state in ("FINISHED", "CANCELLED")
            if self.body is None or body != self.body:
                self.version += 1
                self.body = body
                self.state_json = snapshot.model_dump_json()
                self.view = _View(
                    version=self.version,
                    last_event_id=snapshot.last_event_id,
                    sim_ms=snapshot.evaluated_sim_ms,
                    state_json=self.state_json,
                    clock_json=None,
                    runner_state=snapshot.session.runner_state,
                    over=over,
                )
            else:
                clock = contract.Clock(
                    session_id=snapshot.session.id,
                    sim_ms=snapshot.evaluated_sim_ms,
                    last_event_id=snapshot.last_event_id,
                    age_ms=snapshot.evidence.age_ms,
                    achieved_speed=snapshot.session.achieved_speed,
                )
                self.view = _View(
                    version=self.version,
                    last_event_id=snapshot.last_event_id,
                    sim_ms=snapshot.evaluated_sim_ms,
                    state_json=self.state_json,
                    clock_json=clock.model_dump_json(),
                    runner_state=snapshot.session.runner_state,
                    over=over,
                )
            self.key = key
            self.last_ok = time.monotonic()
            self.changed.set()

    async def loop(self) -> None:
        try:
            while not self.stopped:
                await asyncio.sleep(POLL_SECONDS)
                if self.stopped:
                    return
                try:
                    await asyncio.wait_for(self.refresh(), REFRESH_TIMEOUT_SECONDS)
                except TimeoutError:
                    logger.error("technician stream reader timed out session=%s", self.sid)
                    self.fail()
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error(
                        "technician stream reader ended session=%s reason=%s",
                        self.sid,
                        type(exc).__name__,
                    )
                    self.fail()
                    return
        except asyncio.CancelledError:
            return

    # -- life cycle --------------------------------------------------------
    def fail(self, error: BaseException | None = None) -> None:
        """End every stream of this session and stop the reader."""

        if (
            error is not None
            and not isinstance(error, asyncio.CancelledError)
            and self.error is None
        ):
            self.error = error
        self.stopped = True
        self.changed.set()
        self.registry.forget(self)

    def stop(self) -> None:
        self.fail()

    def release(self) -> None:
        self.users -= 1
        if self.users <= 0:
            self.stopped = True
            self.changed.set()
            if self.task is not None and self.task is not asyncio.current_task():
                self.task.cancel()
            self.registry.forget(self)


def _max_streams_error(limit: int, current: int) -> ApiError:
    return ApiError(
        429,
        "LIMIT_EXCEEDED",
        message="Too many open streams.",
        details={
            "limit": "open_streams",
            "limit_value": limit,
            "current": current,
            "action": "Close a stream or raise the configured limit.",
        },
    )


def _transport_of(send: Any) -> Any | None:
    """The asyncio transport under an ASGI ``send`` callable, when it can be found.

    ASGI has no "abort this connection" message. Uvicorn's HTTP cycle owns the
    connection transport, and this application's middleware wraps ``send`` in
    closures; walking the closure chain finds that cycle so a client that stops
    reading can be aborted. A polite close would wait for the unsent bytes and
    hold the end of the server until the client reads or leaves.
    """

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


def _abort_transport(transport: Any | None) -> None:
    """Drop a connection without waiting for the bytes still queued for its client."""

    if transport is None:  # pragma: no cover - a server that exposes no transport
        return
    with contextlib.suppress(Exception):
        transport.abort()


class _TechnicianStreamResponse(StreamingResponse):
    """Streams SSE with a 10 s send bound, always giving the stream place back."""

    def __init__(
        self,
        content: AsyncIterator[str],
        *,
        registry: StreamRegistry,
        head: _Head,
        headers: dict[str, str],
    ) -> None:
        super().__init__(
            content,
            status_code=200,
            media_type=STREAM_MEDIA_TYPE,
            headers=headers,
        )
        self.registry = registry
        self.head = head

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        transport = _transport_of(send)
        if transport is not None:
            # Report "writable" only when every byte has left the connection's buffer.
            transport.set_write_buffer_limits(high=0)

        async def send_and_drain(message: Any) -> None:
            """Return when the message has left the program, not when it is queued.

            The server waits for a full buffer before a write, not after it. An empty
            piece, which writes nothing, makes it wait here. So the next event page is
            read only after this one has left, and one page is the most that waits.
            """

            await send(message)
            if message.get("more_body") and message.get("body"):
                await send({"type": "http.response.body", "body": b"", "more_body": True})

        async def limited_send(message: Any) -> None:
            try:
                await asyncio.wait_for(send_and_drain(message), SEND_TIMEOUT_SECONDS)
            except TimeoutError:
                # The reader stopped taking bytes. Abort the connection: a polite
                # close waits for the unsent bytes and would hold SIGTERM.
                _abort_transport(transport)
                raise ConnectionResetError("slow client") from None

        try:
            await super().__call__(scope, receive, limited_send)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # A broken or slow connection, or the stream's own failure: the reader
            # has already been failed and the reason stays in the log.
            logger.error(
                "technician stream ended session=%s exception_type=%s",
                self.head.sid,
                type(exc).__name__,
            )
        finally:
            if transport is not None:
                # The connection may serve other requests after this one.
                transport.set_write_buffer_limits()
            self.registry.open = max(0, self.registry.open - 1)
            self.head.release()


async def _wait_for_page(task: asyncio.Task[tuple[str, int]], head: _Head) -> tuple[str, int]:
    """Await one shared page, but end the wait when the stream is stopped."""

    while True:
        done, _ = await asyncio.wait({task}, timeout=PAGE_WAIT_STEP_SECONDS)
        if task in done:
            return task.result()
        if head.stopped:
            raise _Stopped


async def _stream_generator(
    registry: StreamRegistry, head: _Head, position: int
) -> AsyncIterator[str]:
    """Yield the SSE messages of one connection, in contract order."""

    beat = time.monotonic()
    version = 0
    sent_clock: str | None = None
    try:
        yield "retry: 2000\n\n"

        while True:
            view = head.view
            if head.stopped or view is None:
                return
            if position > view.last_event_id:
                # Another viewer shares this reader, so the shared view can be one
                # poll behind the snapshot the client has just read. The database,
                # not the shared view, decides whether the cursor is really ahead.
                try:
                    ahead_of = await asyncio.wait_for(head.read_head(), REFRESH_TIMEOUT_SECONDS)
                except TimeoutError:
                    head.fail()
                    logger.error("technician stream head read timed out session=%s", head.sid)
                    return
                if ahead_of is None or head.stopped:
                    return
                if position > ahead_of:
                    resync = contract.Resync(reason="CURSOR_AHEAD", last_event_id=ahead_of)
                    yield _sse("resync", resync.model_dump_json())
                    return
                # Only the shared view was behind. Bring it to the database moment
                # and go on: the client's number is not ahead.
                try:
                    await asyncio.wait_for(head.refresh(), REFRESH_TIMEOUT_SECONDS)
                except TimeoutError:
                    head.fail()
                    logger.error("technician stream refresh timed out session=%s", head.sid)
                    return
                view = head.view
                if head.stopped or view is None:
                    return
                if position > view.last_event_id:
                    # The fresh head said otherwise; wait a poll instead of spinning.
                    await asyncio.sleep(POLL_SECONDS)
                continue

            # All numbered events up to the position of this state, never joined.
            while position < view.last_event_id:
                if head.stopped:
                    return
                key = (head.sid, position, view.last_event_id)
                task = registry.page_task(head.sid, position, view.last_event_id)
                try:
                    text_out, new_position = await _wait_for_page(task, head)
                except _Stopped:
                    registry.drop_page(key, task)
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    registry.drop_page(key, task)
                    head.fail()
                    logger.error(
                        "technician stream page failed session=%s reason=%s",
                        head.sid,
                        type(exc).__name__,
                    )
                    return
                if head.stopped:
                    return
                if new_position <= position:
                    head.fail()
                    logger.error("technician stream page did not advance session=%s", head.sid)
                    return
                position = new_position
                yield text_out
                beat = time.monotonic()

            if head.stopped:
                return
            messaged = False
            if view.version != version:
                yield _sse("state", view.state_json)
                version = view.version
                sent_clock = None
                messaged = True
            if view.clock_json is not None and view.clock_json != sent_clock:
                yield _sse("clock", view.clock_json)
                sent_clock = view.clock_json
                messaged = True
            if messaged:
                beat = time.monotonic()

            if view.over:
                if view.version != version:  # pragma: no cover - order safety only
                    yield _sse("state", view.state_json)
                    version = view.version
                end = contract.End(runner_state=view.runner_state, last_event_id=view.last_event_id)
                yield _sse("end", end.model_dump_json())
                return

            # Wait for a new moment, or keep the connection alive after 15 s.
            while True:
                if head.stopped:
                    return
                if head.view is not view:
                    break
                remaining = beat + KEEPALIVE_SECONDS - time.monotonic()
                if remaining <= 0:
                    if time.monotonic() - head.last_ok > REFRESH_TIMEOUT_SECONDS:
                        # The reader has not completed a refresh for longer than its
                        # limit: the picture is frozen. End instead of keeping it alive.
                        return
                    keepalive = contract.Keepalive(server_time_at=datetime.now(UTC))
                    yield _sse("keepalive", keepalive.model_dump_json())
                    beat = time.monotonic()
                    continue
                head.changed.clear()
                if head.stopped:
                    return
                if head.view is not view:
                    break
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(head.changed.wait(), timeout=remaining)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        head.fail(exc)
        logger.error(
            "technician stream failed session=%s exception_type=%s",
            head.sid,
            type(exc).__name__,
        )
        return


def install_signal_stop(
    streams: StreamRegistry, connections: ConnectionRegistry | None = None
) -> Callable[[], None]:
    """End open streams on SIGTERM (and SIGINT) before Uvicorn waits on them.

    Uvicorn installed its own handlers before the lifespan started; this wraps
    them: the streams are stopped first and the previous handler is then called so
    the normal graceful shutdown still runs. Returns a function that restores the
    previous handlers.
    """

    if threading.current_thread() is not threading.main_thread():
        return lambda: None
    previous: dict[int, Any] = {}
    loop: asyncio.AbstractEventLoop | None = None
    with contextlib.suppress(RuntimeError):
        loop = asyncio.get_running_loop()

    def handler(signum: int, frame: Any) -> None:
        streams.stop_all()
        if connections is not None:
            connections.schedule_abort(loop)
        prior = previous.get(signum)
        if callable(prior):
            with contextlib.suppress(Exception):
                prior(signum, frame)

    for signum in (signal.SIGTERM, signal.SIGINT):
        with contextlib.suppress(ValueError, OSError):
            previous[signum] = signal.getsignal(signum)
            signal.signal(signum, handler)
        if signum not in previous:  # pragma: no cover - non-main thread
            previous.pop(signum, None)

    def restore() -> None:
        for signum, prior in previous.items():
            with contextlib.suppress(ValueError, OSError):
                signal.signal(signum, prior)

    return restore


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def _check_query(request: Request, allowed: frozenset[str]) -> None:
    """Refuse unknown or repeated query parameters without echoing their names."""

    seen: set[str] = set()
    for key, _value in request.query_params.multi_items():
        if key not in allowed:
            raise ApiError.validation("query", "unknown_parameter")
        if key in seen:
            raise ApiError.validation("query", "duplicate_parameter")
        seen.add(key)


# The new routes document the published Problem shape and the contract descriptions.
_CONTRACT_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    408: {
        "model": contract.Problem,
        "description": "The body was not complete within 10 s; nothing was done.",
    },
    413: {"model": contract.Problem, "description": "Body above 64 KiB."},
    422: {"model": contract.Problem, "description": "Malformed input."},
    500: {"model": contract.Problem, "description": "Unexpected error."},
    503: {
        "model": contract.Problem,
        "description": (
            "The database or the ownership is not available; for a command the change "
            "may have been stored, repeating is safe."
        ),
    },
}


def _responses(
    *,
    not_found: bool = False,
    extra: dict[int | str, dict[str, Any]] | None = None,
) -> dict[int | str, dict[str, Any]]:
    responses: dict[int | str, dict[str, Any]] = dict(_CONTRACT_ERROR_RESPONSES)
    if not_found:
        responses[404] = {"model": contract.Problem, "description": "Unknown id."}
    if extra:
        responses.update(extra)
    return responses


def _raise_for(exc: BaseException) -> None:
    if isinstance(exc, views.SessionAbsent):
        raise ApiError.not_found() from None
    if isinstance(exc, views.BadQuery):
        raise ApiError.validation(exc.location, exc.reason) from None
    if isinstance(exc, views.ContractRefused):
        raise ApiError(500, "INTERNAL_ERROR") from None
    raise exc


def build_router(technician_pool: TechnicianPool, streams: StreamRegistry) -> APIRouter:
    """Build the router for technician reads around one pool and stream registry."""

    router = APIRouter(prefix="/api/v1")

    @router.get(
        "/sessions/{session_id}/diagnostics",
        response_model=contract.Snapshot,
        responses=_responses(not_found=True),
        tags=["diagnosis"],
    )
    async def diagnostics(session_id: UUID, request: Request) -> contract.Snapshot:
        _check_query(request, frozenset())
        try:
            snapshot = await views.read_diagnostics(technician_pool, session_id)
        except (views.SessionAbsent, views.BadQuery, views.ContractRefused) as exc:
            _raise_for(exc)
        return Response(snapshot.model_dump_json(), media_type="application/json")

    @router.get(
        "/sessions/{session_id}/events",
        response_model=contract.EventPage,
        responses=_responses(not_found=True),
        tags=["diagnosis"],
    )
    async def events(
        session_id: UUID,
        request: Request,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        cursor: str | None = None,
        up_to_event_id: Annotated[int | None, Query(ge=0)] = None,
        after_event_id: Annotated[
            int | None, Query(ge=0, description="first page only: begin after this public number")
        ] = None,
    ) -> contract.EventPage:
        _check_query(
            request,
            frozenset({"limit", "cursor", "up_to_event_id", "after_event_id"}),
        )
        try:
            page = await views.read_events(
                technician_pool,
                session_id,
                limit=limit,
                cursor=cursor,
                up_to_event_id=up_to_event_id,
                after_event_id=after_event_id,
            )
        except (views.SessionAbsent, views.BadQuery, views.ContractRefused) as exc:
            _raise_for(exc)
        return Response(page.model_dump_json(), media_type="application/json")

    @router.get(
        "/sessions/{session_id}/telemetry",
        response_model=contract.TelemetryPage,
        responses=_responses(
            not_found=True,
            extra={
                200: {
                    "content": {
                        "application/json": {
                            "schema": {"$ref": "#/components/schemas/TelemetryPage"}
                        },
                        "text/csv": {"schema": {"type": "string"}},
                    },
                    "description": ("JSON page, or with format=csv the whole history as UTF-8 CSV"),
                }
            },
        ),
        tags=["diagnosis"],
    )
    async def telemetry(
        session_id: UUID,
        request: Request,
        format: Literal["json", "csv"] = "json",
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        cursor: str | None = None,
        up_to_sim_ms: Annotated[int | None, Query(ge=0)] = None,
    ) -> contract.TelemetryPage:
        _check_query(request, frozenset({"format", "limit", "cursor", "up_to_sim_ms"}))
        try:
            if format == "csv":
                (
                    synthetic_code,
                    policy_version,
                    policy_hash,
                    rows,
                ) = await views.read_telemetry_csv_rows(
                    technician_pool,
                    session_id,
                    cursor=cursor,
                    up_to_sim_ms=up_to_sim_ms,
                )
                text_csv = render_telemetry_csv(
                    session_id=session_id,
                    synthetic_code=synthetic_code,
                    policy_version=policy_version,
                    policy_hash=policy_hash,
                    rows=rows,
                )
                return Response(
                    text_csv,
                    media_type="text/csv; charset=utf-8",
                    headers={
                        "Content-Disposition": (
                            f'attachment; filename="telemetry-{session_id}.csv"'
                        )
                    },
                )
            page = await views.read_telemetry(
                technician_pool,
                session_id,
                limit=limit,
                cursor=cursor,
                up_to_sim_ms=up_to_sim_ms,
            )
        except (views.SessionAbsent, views.BadQuery, views.ContractRefused) as exc:
            _raise_for(exc)
        return Response(page.model_dump_json(), media_type="application/json")

    @router.get(
        "/sessions/{session_id}/stream",
        response_class=Response,
        responses=_responses(
            not_found=True,
            extra={
                200: {
                    "content": {"text/event-stream": {"schema": {"type": "string"}}},
                    "description": (
                        "Messages session_event, state, clock, keepalive, resync, end."
                    ),
                },
                204: {
                    "description": ("The session has ended and nothing is left after the cursor.")
                },
                429: {
                    "model": contract.Problem,
                    "description": (
                        "A limit is reached; details name limit, value, current number "
                        "and what to do."
                    ),
                },
            },
        ),
        tags=["diagnosis"],
    )
    async def stream(
        session_id: UUID,
        request: Request,
        after: Annotated[
            int | None,
            Query(
                ge=0,
                description="public event number; the applied position of the client",
            ),
        ] = None,
        numbering: Annotated[
            Literal["public-1"] | None,
            Query(description="optional check: another value than public-1 is refused"),
        ] = None,
        last_event_id: Annotated[str | None, Header()] = None,
    ) -> Response:
        _check_query(request, frozenset({"after", "numbering"}))
        if streams.stopping:
            # A stream opened after stop_all() would never be ended by that stop.
            raise _stopping_error()
        raw: str | None = last_event_id
        if raw is not None:
            if not CURSOR_PATTERN.fullmatch(raw):
                raise ApiError.validation("header.last_event_id", "invalid_cursor")
        elif after is not None:
            if after > views.MAX_PUBLIC_NUMBER:
                raise ApiError.validation("query.after", "out_of_range")
            raw = str(after)
        position = int(raw) if raw is not None else 0

        # Existence and the ended-at-cursor case are known before a stream place is
        # taken; both use the technician view only.
        query = text(
            "SELECT last_event_id, runner_state FROM technician.sessions WHERE id = :session_id"
        )
        async with technician_pool.connect() as conn:
            row = (await conn.execute(query, {"session_id": session_id})).mappings().first()
        if row is None:
            raise ApiError.not_found()
        head_now = int(row["last_event_id"])
        if (
            row["runner_state"] in ("FINISHED", "CANCELLED")
            and raw is not None
            and position == head_now
        ):
            return Response(status_code=204)

        limit = max_streams()
        if streams.open >= limit:
            raise _max_streams_error(limit, streams.open)

        # The place is taken before the first wait and always given back.
        streams.open += 1
        try:
            head = await streams.join(session_id)
        except views.SessionAbsent:
            streams.open -= 1
            raise ApiError.not_found() from None
        except views.ContractRefused:
            streams.open -= 1
            raise ApiError(500, "INTERNAL_ERROR") from None
        except ServerStopping:
            streams.open -= 1
            raise _stopping_error() from None
        except TimeoutError:
            streams.open -= 1
            raise ApiError(503, "DATABASE_UNAVAILABLE") from None
        except BaseException:
            streams.open -= 1
            raise

        body = _stream_generator(streams, head, position)
        return _TechnicianStreamResponse(body, registry=streams, head=head, headers=STREAM_HEADERS)

    return router
