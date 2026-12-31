"""Stream and page edges: a shared view one poll old, slow readers, SIGTERM, blocked DB.

The rules here are the ones a calm run can hide: a cursor that is not ahead only in
the shared memory, a client that stops reading while the server is asked to stop, a
replay that must look at the stop flag between pages, a stream asked for while the
server is stopping, a page query that must not read every later event, one numeric
bound for every cursor, and refresh() bounded in time so keepalives cannot outlive a
blocked database. Two joins racing a database failure, the five rules no test
protected before (state without an event, a real resync, all streams at SIGTERM, the
10 s slow-reader limit, keepalive) and a page limited to its own range are checked
the same way. Each test cleans up the sessions it leaves alive.
"""

from __future__ import annotations

import asyncio
import base64
import concurrent.futures
import contextlib
import http.client
import itertools
import json
import re
import signal
import socket
import threading
import time
import tracemalloc
from collections.abc import Callable, Iterator
from typing import Any
from uuid import UUID

import httpx
import pytest
import uvicorn

from ota_sim.api import contract_models as contract
from ota_sim.api import technician_routes as routes
from ota_sim.api import technician_views as views
from ota_sim.api.technician_routes import StreamRegistry

from . import support
from .support import DatabaseUrls, assert_error, connected

pytestmark = pytest.mark.integration

TERMINAL = ("FINISHED", "CANCELLED")


# --------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------


def _new_session(
    client: httpx.Client, *, speed: int | str = "instant", scenario: str = "healthy"
) -> dict:
    vehicle = support.create_vehicle(client)
    scenario_id = support.scenario_id_by_slug(client, scenario)
    return support.create_session(client, vehicle["id"], scenario_id, speed=speed)


def _start(client: httpx.Client, session_id: str) -> None:
    response = client.post(f"/sessions/{session_id}/start")
    assert response.status_code == 200, response.text[:500]


def _snapshot(client: httpx.Client, session_id: str) -> contract.Snapshot:
    response = client.get(f"/sessions/{session_id}/diagnostics")
    assert response.status_code == 200, response.text[:500]
    return contract.Snapshot.model_validate(response.json())


def _wait_for(
    predicate: Callable[[], Any], *, timeout: float = 20.0, what: str = "condition"
) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def _finished_snapshot(client: httpx.Client, session_id: str) -> contract.Snapshot:
    def done() -> contract.Snapshot | None:
        snapshot = _snapshot(client, session_id)
        if snapshot.session.runner_state in TERMINAL:
            return snapshot
        return None

    return _wait_for(done, timeout=90.0, what="the session to end")


def _paused_session(client: httpx.Client, *, minimum_events: int = 4) -> tuple[str, int]:
    """A paused session whose public head stands still; returns (id, head)."""

    created = _new_session(client, speed=60)
    session_id = created["id"]
    _start(client, session_id)
    _wait_for(
        lambda: _snapshot(client, session_id).last_event_id >= minimum_events,
        what="a running session with events",
    )
    assert client.post(f"/sessions/{session_id}/pause").status_code == 200

    def paused() -> contract.Snapshot | None:
        snapshot = _snapshot(client, session_id)
        if snapshot.session.runner_state == "OPERATOR_PAUSED":
            return snapshot
        return None

    standing = _wait_for(paused, what="the session to pause")
    # The paused head must stand still before its number is used as a cursor.
    _wait_for(
        lambda: _snapshot(client, session_id).last_event_id == standing.last_event_id,
        timeout=5.0,
        what="the paused head to stand still",
    )
    return session_id, standing.last_event_id


def _append_filler_events(urls: DatabaseUrls, session_id: str, count: int) -> None:
    """Repeat the last stored event ``count`` times, with the next public numbers.

    This is test data for size and timing: every repeated row is a valid event of
    the session's last type (an ended run ends with SESSION_FINISHED) and the
    public-id trigger numbers it in order. The simulation is over, so nothing else
    writes to the session.
    """

    async def scenario() -> None:
        async with connected(urls.owner_dsn) as connection:
            await connection.execute(
                """
                INSERT INTO runner.session_events
                  (session_id, event_id, sim_ms, recorded_at, event_type, visibility,
                   schema_version, payload)
                SELECT $1, e.event_id + gs, e.sim_ms, e.recorded_at, e.event_type,
                       e.visibility, e.schema_version, e.payload
                FROM (
                    SELECT * FROM runner.session_events
                    WHERE session_id = $1 ORDER BY event_id DESC LIMIT 1
                ) AS e,
                generate_series(1, $2::int) AS gs
                """,
                UUID(session_id),
                count,
            )

    asyncio.run(scenario())


class _TableLock:
    """Hold ``ACCESS EXCLUSIVE`` on one table from a background thread."""

    def __init__(self, dsn: str, table: str) -> None:
        self._dsn = dsn
        self._table = table
        self._ready = threading.Event()
        self._release = threading.Event()
        self._error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, daemon=True)

    def __enter__(self) -> _TableLock:
        self._thread.start()
        assert self._ready.wait(20.0), f"the lock on {self._table} was not taken"
        if self._error is not None:
            raise self._error
        return self

    def _run(self) -> None:
        async def scenario() -> None:
            async with connected(self._dsn) as connection:
                try:
                    await connection.execute("BEGIN")
                    await connection.execute(f"LOCK TABLE {self._table} IN ACCESS EXCLUSIVE MODE")
                    self._ready.set()
                    await asyncio.to_thread(self._release.wait, 40.0)
                    await connection.execute("ROLLBACK")
                except BaseException as exc:
                    self._error = exc
                    self._ready.set()

        asyncio.run(scenario())

    def unlock(self) -> None:
        self._release.set()
        self._thread.join(timeout=20.0)
        if self._error is not None:
            raise self._error

    def __exit__(self, *exc: object) -> None:
        self.unlock()


def _open_stream(
    server: support.ApiServer,
    session_id: str,
    *,
    after: int | None,
    timeout: float,
    last_event_id: int | None = None,
) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
    connection = http.client.HTTPConnection("127.0.0.1", server.port, timeout=timeout)
    query = "" if after is None else f"?after={after}"
    headers = {} if last_event_id is None else {"Last-Event-ID": str(last_event_id)}
    connection.request("GET", f"/api/v1/sessions/{session_id}/stream{query}", headers=headers)
    return connection, connection.getresponse()


def _read_block(response: http.client.HTTPResponse) -> dict[str, str] | None:
    """Read one SSE block from an ``http.client`` response; None at EOF."""

    block: dict[str, str] = {}
    while True:
        raw = response.readline()
        if raw == b"":
            return block or None
        line = raw.decode("utf-8").rstrip("\r\n")
        if line == "":
            if block:
                return block
            continue
        field, _, value = line.partition(": ")
        block[field] = value


class _StreamThread(threading.Thread):
    """Read one SSE stream in the background and let the test wait on its blocks."""

    def __init__(
        self,
        server: support.ApiServer,
        session_id: str,
        *,
        after: int | None = None,
        last_event_id: int | None = None,
        timeout: float = 30.0,
    ) -> None:
        super().__init__(daemon=True)
        self._server = server
        self._session_id = session_id
        self._after = after
        self._last_event_id = last_event_id
        self._timeout = timeout
        self.status: int | None = None
        self.blocks: list[dict[str, str]] = []
        self.error: BaseException | None = None
        self._done = False
        self._changed = threading.Condition()
        self._connection: http.client.HTTPConnection | None = None

    def run(self) -> None:
        try:
            connection, response = _open_stream(
                self._server,
                self._session_id,
                after=self._after,
                timeout=self._timeout,
                last_event_id=self._last_event_id,
            )
            self._connection = connection
            self.status = response.status
            if response.status == 200:
                while True:
                    block = _read_block(response)
                    if block is None:
                        break
                    with self._changed:
                        self.blocks.append(block)
                        self._changed.notify_all()
        except BaseException as exc:
            self.error = exc
        finally:
            with self._changed:
                self._done = True
                self._changed.notify_all()

    def close(self) -> None:
        connection, self._connection = self._connection, None
        if connection is not None:
            sock = connection.sock
            if sock is not None:
                with contextlib.suppress(OSError):
                    sock.shutdown(socket.SHUT_RDWR)
            with contextlib.suppress(Exception):
                connection.close()
        if self.is_alive():
            self.join(timeout=5.0)

    def _seen(self) -> int:
        return getattr(self, "_scanned", 0)

    def wait_until(
        self,
        predicate: Callable[[dict[str, str]], bool],
        *,
        timeout: float = 20.0,
        what: str = "a stream block",
    ) -> dict[str, str]:
        """Wait for the next block, from the last returned one on, that matches."""

        deadline = time.monotonic() + timeout
        scanned = self._seen()
        with self._changed:
            while True:
                while scanned < len(self.blocks):
                    block = self.blocks[scanned]
                    scanned += 1
                    self._scanned = scanned
                    if predicate(block):
                        return block
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(
                        f"timed out waiting for {what}; status={self.status} "
                        f"kinds={[b.get('event') for b in self.blocks]}"
                    )
                if self._done:
                    raise AssertionError(
                        f"the stream ended before {what}; error={self.error!r}; "
                        f"kinds={[b.get('event') for b in self.blocks]}"
                    )
                self._changed.wait(remaining)

    def wait_done(self, *, timeout: float = 20.0, what: str = "the stream to end") -> None:
        deadline = time.monotonic() + timeout
        with self._changed:
            while not self._done:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise AssertionError(f"timed out waiting for {what}")
                self._changed.wait(remaining)

    def event_names(self) -> list[str | None]:
        return [block.get("event") for block in self.blocks]


def _stream_status(
    server: support.ApiServer, session_id: str, *, after: int = 0, timeout: float = 10.0
) -> int:
    """The status of a stream request, closing it as soon as the headers are read."""

    with (
        httpx.Client(base_url=server.api_url, timeout=httpx.Timeout(timeout)) as client,
        client.stream("GET", f"/sessions/{session_id}/stream", params={"after": after}) as response,
    ):
        return response.status_code


def _wait_for_http(predicate: Callable[[], bool], *, timeout: float, what: str) -> float:
    """Wait for a HTTP condition, returning how long it took in seconds."""

    started = time.monotonic()
    deadline = started + timeout
    while time.monotonic() < deadline:
        if predicate():
            return time.monotonic() - started
        time.sleep(0.2)
    raise AssertionError(f"timed out waiting for {what}")


def _cancel_living_sessions(client: httpx.Client) -> None:
    """Cancel every session that is not terminal and wait for it to be so.

    The next test empties the tables; a runner task that is still ticking would then
    advance a session whose rows are being truncated.
    """

    deadline = time.monotonic() + 25.0
    while time.monotonic() < deadline:
        items = support.list_items(client, "/sessions", limit=200)
        living = [item["id"] for item in items if item["runner_state"] not in TERMINAL]
        if not living:
            time.sleep(0.2)
            return
        for session_id in living:
            with contextlib.suppress(httpx.HTTPError):
                client.post(f"/sessions/{session_id}/cancel")
        time.sleep(0.1)
    raise AssertionError("a session was still living at the end of the test")


@pytest.fixture(autouse=True)
def _end_living_sessions(api_server: support.ApiServer) -> Iterator[None]:
    yield
    with httpx.Client(base_url=api_server.api_url, timeout=30.0) as client:
        _cancel_living_sessions(client)


@pytest.fixture(scope="module")
def stream_urls(db_urls: DatabaseUrls, database_ready: DatabaseUrls) -> Iterator[DatabaseUrls]:
    """A database of its own for the real-server tests that need their own process."""

    database = support.derived_database_name(db_urls, "technician_stream_edges")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        support.bootstrap_session_database(urls)
        yield urls
    finally:
        support.drop_database(db_urls, database)


# --------------------------------------------------------------------------------------
# A1: the database, not the shared one-poll-old view, decides CURSOR_AHEAD
# --------------------------------------------------------------------------------------


def _session_head(client: httpx.Client, session_id: str) -> int:
    response = client.get(f"/sessions/{session_id}")
    assert response.status_code == 200, response.text[:300]
    return int(response.json()["last_event_id"])


def test_stream_does_not_resync_when_only_the_shared_view_lags(
    api_server: support.ApiServer, api_client: httpx.Client, db_urls: DatabaseUrls
) -> None:
    created = _new_session(api_client, speed=10)
    session_id = created["id"]
    _start(api_client, session_id)
    _wait_for(
        lambda: _session_head(api_client, session_id) >= 6, what="a running session with events"
    )
    viewer = _StreamThread(api_server, session_id, after=0)
    viewer.start()
    reader: _StreamThread | None = None
    try:
        state = viewer.wait_until(lambda b: b.get("event") == "state", timeout=15.0)
        seen = contract.Snapshot.model_validate(json.loads(state["data"])).last_event_id

        # Hold the shared reader in its snapshot read. The runner still writes events,
        # so the database head moves on while the shared view stays behind.
        with _TableLock(db_urls.owner_dsn, "observed.diagnostic_policies"):
            _wait_for(
                lambda: _blocked_policy_readers(db_urls) > 0,
                timeout=10.0,
                what="the shared reader to wait on the policy lock",
            )
            # The waiting reader cannot know more than this. The change of speed writes
            # the next event at once: the reader gives up after 4 s, and a busy computer
            # may need longer than that for the ticks up to the next report.
            behind = _session_head(api_client, session_id)
            changed = api_client.patch(f"/sessions/{session_id}/speed", json={"speed": 5})
            assert changed.status_code == 200, changed.text[:300]
            cursor = _session_head(api_client, session_id)
            assert cursor > behind >= seen

            reader = _StreamThread(api_server, session_id, after=cursor)
            reader.start()
            assert reader.wait_until(lambda b: "retry" in b) == {"retry": "2000"}
            # The shared view is still behind the cursor. A resync decided from it
            # would arrive now, without asking the database again.
            with pytest.raises(AssertionError, match="timed out"):
                reader.wait_until(lambda b: b.get("event") == "resync", timeout=0.7)

        # The database head is not behind the cursor: the stream goes on and sends
        # the state at that number instead of a resync.
        state = reader.wait_until(
            lambda b: b.get("event") == "state", timeout=15.0, what="the state at the cursor"
        )
        newer = contract.Snapshot.model_validate(json.loads(state["data"]))
        assert newer.last_event_id >= cursor
        assert "resync" not in reader.event_names()
    finally:
        if reader is not None:
            reader.close()
        viewer.close()


# --------------------------------------------------------------------------------------
# A2 / B4: the 10 s send limit aborts a stuck reader and SIGTERM still ends the server
# --------------------------------------------------------------------------------------


def _big_ended_session(server: support.ApiServer, urls: DatabaseUrls) -> tuple[str, int]:
    """An ended session whose replay/report is larger than Linux's grown send buffer."""

    with httpx.Client(base_url=server.api_url, timeout=120.0) as client:
        created = _new_session(client, speed="instant")
        session_id = created["id"]
        _start(client, session_id)
        ended = _finished_snapshot(client, session_id)
        _append_filler_events(urls, session_id, 40000)
        total = ended.last_event_id + 40000
        assert _snapshot(client, session_id).last_event_id == total
    return session_id, total


def _big_paused_report_session(server: support.ApiServer, urls: DatabaseUrls) -> tuple[str, int]:
    """A paused session with 40,000 valid repeated pause events for a large report.

    Pausing first stops the runner from writing rows while the report is requested.
    The filler copies the real SESSION_PAUSED event, so the timeline still matches
    the session state (a repeated SESSION_FINISHED filler would not be a report).
    """

    with httpx.Client(base_url=server.api_url, timeout=120.0) as client:
        created = _new_session(client, speed=1)
        session_id = created["id"]
        _start(client, session_id)
        paused = client.post(f"/sessions/{session_id}/pause")
        assert paused.status_code == 200, paused.text[:500]
        _append_filler_events(urls, session_id, 40000)
        total = _snapshot(client, session_id).last_event_id
    return session_id, total


def _stuck_connection(
    server: support.ApiServer, target: str, *, taken: bytearray | None = None
) -> socket.socket:
    """Open a GET with a 4096-byte receive buffer, read headers, then stop reading.

    ``taken`` receives the bytes that were read, for a test that needs them.

    Set before connect: the small buffer must exist for the handshake, otherwise the
    kernel auto-tunes the receive window and several Linux megabytes fit in the socket.
    """

    stuck = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    stuck.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    stuck.settimeout(20.0)
    stuck.connect(("127.0.0.1", server.port))
    stuck.sendall(
        f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n".encode("ascii")
    )
    first = stuck.recv(4096)
    assert first.startswith(b"HTTP/1.1 200")
    if taken is not None:
        taken.extend(first)
    return stuck


def _stuck_stream(
    server: support.ApiServer, session_id: str, *, taken: bytearray | None = None
) -> socket.socket:
    """Open a stream, read its headers once, then stop reading."""

    return _stuck_connection(server, f"/api/v1/sessions/{session_id}/stream?after=0", taken=taken)


def _whole_event_ids(raw: bytes) -> list[int]:
    """The numbers of the events that arrived whole; a cut last one does not count."""

    # The chunk sizes of HTTP stand between two messages, never inside an "id" line that
    # is followed by its event line.
    whole = raw[: raw.rfind(b"\n\n") + 2]
    return [int(number) for number in re.findall(rb"id: (\d+)\nevent: session_event\n", whole)]


def test_a_stuck_reader_is_aborted_at_the_send_limit_so_sigterm_ends_the_server(
    stream_urls: DatabaseUrls, tmp_path: Any
) -> None:
    support.reset_database(stream_urls)
    server = support.start_api_server(stream_urls, tmp_path / "stream-slow-reader-sigterm.log")
    stuck: socket.socket | None = None
    try:
        session_id, _ = _big_ended_session(server, stream_urls)
        stuck = _stuck_stream(server, session_id)
        time.sleep(1.0)  # the transport is full and the 10 s send wait has begun
        process = server.process
        assert process is not None and process.poll() is None
        started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=15.0)
        except Exception:
            process.kill()
            process.wait(timeout=5.0)
            raise AssertionError("SIGTERM did not end the server within 15 s") from None
        # The polite close this used to be would wait forever for the unsent bytes.
        assert time.monotonic() - started < 15.0
    finally:
        if stuck is not None:
            stuck.close()
        server.stop()


def test_the_send_limit_gives_the_slow_reader_place_back_after_ten_seconds(
    stream_urls: DatabaseUrls, tmp_path: Any
) -> None:
    support.reset_database(stream_urls)
    server = support.start_api_server(
        stream_urls,
        tmp_path / "stream-slow-reader-limit.log",
        extra_env={"OTA_MAX_STREAMS": "1"},
    )
    stuck: socket.socket | None = None
    back: _StreamThread | None = None
    taken = bytearray()
    try:
        session_id, total = _big_ended_session(server, stream_urls)
        # The only stream place (OTA_MAX_STREAMS=1) is held until the 10 s send
        # limit ends the response, and not a moment before.
        opened = time.monotonic()
        stuck = _stuck_stream(server, session_id, taken=taken)
        while len(_whole_event_ids(bytes(taken))) < 20:
            taken.extend(stuck.recv(4096))
        time.sleep(1.0)
        assert _stream_status(server, session_id, after=0) == 429
        released = _wait_for_http(
            lambda: _stream_status(server, session_id, after=0) == 200,
            timeout=15.0,
            what="the 10 s slow-reader limit to give the place back",
        )
        # Counted from before the stream was opened: the limit cannot have begun earlier,
        # and what this test itself needed until here does not shorten it.
        assert time.monotonic() - opened >= 10.0
        assert released <= 15.0, released
        # Only what was already buffered for the client is readable; the rest of
        # the replay is not sent after the limit.
        stuck.settimeout(5.0)
        got = 0
        with contextlib.suppress(OSError):
            while chunk := stuck.recv(65536):
                got += len(chunk)
        assert got < 3_000_000, got

        # The client comes back with the number of the last event it has. It gets every
        # later event exactly once and in order, up to the end of the session.
        have = _whole_event_ids(bytes(taken))
        assert have == list(range(1, len(have) + 1))
        back = _StreamThread(server, session_id, last_event_id=have[-1], timeout=60.0)
        back.start()
        back.wait_done(timeout=120.0)
        assert back.error is None and back.status == 200
        missed = [int(block["id"]) for block in back.blocks if "id" in block]
        assert have + missed == list(range(1, total + 1))
        assert back.blocks[-1]["event"] == "end"
    finally:
        if back is not None:
            back.close()
        if stuck is not None:
            stuck.close()
        server.stop()


# --------------------------------------------------------------------------------------
# A2b: never more than 256 events wait for one client inside the program
# --------------------------------------------------------------------------------------

MOST_WAITING_EVENTS = 256


def _append_reports(urls: DatabaseUrls, session_id: str, count: int) -> None:
    """Like ``_append_filler_events``, but with the largest usual event, a report."""

    async def scenario() -> None:
        async with connected(urls.owner_dsn) as connection:
            await connection.execute(
                """
                INSERT INTO runner.session_events
                  (session_id, event_id, sim_ms, recorded_at, event_type, visibility,
                   schema_version, payload)
                SELECT $1, last.event_id + gs, e.sim_ms, e.recorded_at, e.event_type,
                       e.visibility, e.schema_version, e.payload
                FROM (SELECT max(event_id) AS event_id FROM runner.session_events
                      WHERE session_id = $1) AS last,
                     (SELECT * FROM runner.session_events
                      WHERE session_id = $1 AND event_type LIKE 'TELEMETRY%'
                      ORDER BY event_id DESC LIMIT 1) AS e,
                     generate_series(1, $2::int) AS gs
                """,
                UUID(session_id),
                count,
            )

    asyncio.run(scenario())


async def _held_for_a_client_that_never_reads(
    session_id: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[int, int, int]:
    """Stream to a client that never reads, until the server gives it up.

    The real server runs in this process, so that its connection can be measured.
    Whenever a page has been read from the database, the events that wait inside the
    program are counted: this page, and what has not left the connection's buffer.
    Returns the most that ever waited, the last event read, and the peak of memory.
    """

    from ota_sim.api.app import create_app
    from ota_sim.persistence.pools import ApplicationPool, TechnicianPool
    from ota_sim.persistence.settings import load_settings

    settings = load_settings()
    app_pool = ApplicationPool(settings.app_database_url)
    tech_pool = TechnicianPool(settings.technician_database_url)
    app = create_app(app_pool, tech_pool, settings)
    registry: StreamRegistry = app.state.streams
    transports: list[Any] = []
    find_transport = routes._transport_of
    read_page = registry._read_page
    sent = ""
    most = last = 0

    def transport_of(send: Any) -> Any:
        transports.append(find_transport(send))
        return transports[-1]

    async def counted_page(session: Any, after: int, up_to: int) -> tuple[str, int]:
        nonlocal sent, most, last
        page, last = await read_page(session, after, up_to)
        in_buffer = transports[-1].get_write_buffer_size()
        # An event waits while its end, an empty line, has not left the buffer.
        waiting = sent[len(sent) - in_buffer :].count("\n\n") if in_buffer else 0
        most = max(most, waiting + page.count("\n\n"))
        # More than a connection's buffer holds; older text has left it for certain.
        sent = (sent + page)[-600_000:]
        return page, last

    monkeypatch.setattr(routes, "_transport_of", transport_of)
    monkeypatch.setattr(registry, "_read_page", counted_page)
    # The limit itself has its own test; here the client may be given up sooner.
    monkeypatch.setattr(routes, "SEND_TIMEOUT_SECONDS", 1.0)
    listener = socket.socket()
    # A fixed size, which connections inherit: Linux would let it grow by megabytes, and a
    # whole session could leave the program although the client reads nothing.
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 65536)
    listener.bind(("127.0.0.1", 0))
    config = uvicorn.Config(app, log_level="critical", lifespan="off")
    server = uvicorn.Server(config)
    client = socket.socket()
    client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
    client.setblocking(False)
    tracemalloc.start()
    serving = asyncio.create_task(server._serve([listener]))
    try:
        loop = asyncio.get_running_loop()
        while not server.started:
            await asyncio.sleep(0.02)
        await loop.sock_connect(client, listener.getsockname())
        target = f"/api/v1/sessions/{session_id}/stream?after=0"
        await loop.sock_sendall(
            client, f"GET {target} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode("ascii")
        )
        async with asyncio.timeout(60.0):
            while not transports or registry.open:
                await asyncio.sleep(0.02)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
        client.close()
        server.should_exit = True
        await serving
        listener.close()
        await app_pool.dispose()
        await tech_pool.dispose()
    return most, last, peak


def test_at_most_256_events_wait_for_a_client_that_does_not_read(
    api_client: httpx.Client, db_urls: DatabaseUrls, monkeypatch: pytest.MonkeyPatch
) -> None:
    peaks: list[int] = []
    # Small events fill the connection's buffer with the most of them, reports are the
    # largest; the last session is eight times as long as the one before.
    for append, count in (
        (_append_filler_events, 5000),
        (_append_reports, 5000),
        (_append_reports, 40000),
    ):
        created = _new_session(api_client, speed="instant")
        _start(api_client, created["id"])
        ended = _finished_snapshot(api_client, created["id"])
        append(db_urls, created["id"], count)
        with monkeypatch.context() as patch:
            most, last, peak = asyncio.run(
                _held_for_a_client_that_never_reads(created["id"], patch)
            )
        # The client was really behind: the server stopped long before the last event.
        assert 0 < last < ended.last_event_id + count
        assert 0 < most <= MOST_WAITING_EVENTS, (count, most)
        peaks.append(peak)
    # 35,000 more events are more than 20 MB of text; none of that is held.
    assert peaks[2] - peaks[1] < 5_000_000, peaks


# --------------------------------------------------------------------------------------
# A3: SIGTERM ends a replay between its pages
# --------------------------------------------------------------------------------------


def test_sigterm_ends_a_long_replay_between_pages(stream_urls: DatabaseUrls, tmp_path: Any) -> None:
    support.reset_database(stream_urls)
    server = support.start_api_server(stream_urls, tmp_path / "stream-replay-sigterm.log")
    reader: _StreamThread | None = None
    try:
        with httpx.Client(base_url=server.api_url, timeout=120.0) as client:
            created = _new_session(client, speed="instant")
            session_id = created["id"]
            _start(client, session_id)
            ended = _finished_snapshot(client, session_id)
            _append_filler_events(stream_urls, session_id, 5000)
            total = ended.last_event_id + 5000
            assert _snapshot(client, session_id).last_event_id == total

        reader = _StreamThread(server, session_id, after=0, timeout=30.0)
        reader.start()
        reader.wait_until(
            lambda b: b.get("id") is not None and int(b["id"]) >= 800,
            timeout=20.0,
            what="800 replayed events",
        )
        process = server.process
        assert process is not None and process.poll() is None
        started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=15.0)
        exit_took = time.monotonic() - started
        reader.wait_done(timeout=10.0)
        assert reader.error is None

        # Which numbered events were read after the signal was sent? A page in
        # flight may still arrive; the whole rest of the replay may not.
        received = [int(b["id"]) for b in reader.blocks if "id" in b]
        assert received == list(range(1, len(received) + 1))
        assert len(received) < total, "the replay ran to its end after SIGTERM"
        after_signal = [n for n in received if n > 800]
        assert len(after_signal) <= 800, f"{len(after_signal)} events after SIGTERM"
        assert exit_took < 15.0
    finally:
        if reader is not None:
            reader.close()
        server.stop()


# --------------------------------------------------------------------------------------
# A4: a stream asked for while the server is stopping is refused with 503
# --------------------------------------------------------------------------------------


def test_a_new_stream_is_503_while_the_server_is_stopping(
    api_server: support.ApiServer, api_client: httpx.Client
) -> None:
    from ota_sim.api.app import create_app
    from ota_sim.persistence.pools import ApplicationPool, TechnicianPool
    from ota_sim.persistence.settings import load_settings

    created = _new_session(api_client, speed=1)
    session_id = created["id"]
    _start(api_client, session_id)

    async def scenario() -> None:
        settings = load_settings()
        app_pool = ApplicationPool(settings.app_database_url)
        tech_pool = TechnicianPool(settings.technician_database_url)
        try:
            app = create_app(app_pool, tech_pool, settings)
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                timeout=15.0,
            ) as client:
                app.state.streams.stop_all()
                # A stream opened while stopping must answer; without the refusal it
                # would stay open, so the wait is bounded here instead of hanging.
                try:
                    response = await asyncio.wait_for(
                        client.get(f"/api/v1/sessions/{session_id}/stream", params={"after": 0}),
                        timeout=6.0,
                    )
                except TimeoutError:
                    raise AssertionError(
                        "a stream was opened while the server is stopping"
                    ) from None
                assert response.status_code == 503, response.text[:300]
                assert_error(response, 503, "DATABASE_UNAVAILABLE")
        finally:
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())


# --------------------------------------------------------------------------------------
# A5: an event page only reads the rows of its own range
# --------------------------------------------------------------------------------------


def test_event_pages_read_only_their_own_range(
    api_client: httpx.Client, db_urls: DatabaseUrls
) -> None:
    created = _new_session(api_client, speed="instant")
    session_id = created["id"]
    _start(api_client, session_id)
    ended = _finished_snapshot(api_client, session_id)
    real_head = ended.last_event_id
    _append_filler_events(db_urls, session_id, 20000)
    total = real_head + 20000

    # The first page has 20,000 rows after it; it must still answer only its range.
    first_response = api_client.get(f"/sessions/{session_id}/events", params={"limit": 200})
    assert first_response.status_code == 200
    first = contract.EventPage.model_validate(first_response.json())
    assert [event.event_id for event in first.items] == list(range(1, 201))
    assert first.up_to_event_id == total
    assert first.next_cursor is not None

    last_response = api_client.get(
        f"/sessions/{session_id}/events",
        params={"after_event_id": total - 200, "limit": 200},
    )
    assert last_response.status_code == 200
    last = contract.EventPage.model_validate(last_response.json())
    assert [event.event_id for event in last.items] == list(range(total - 199, total + 1))

    # "limit + 1" tells a full page apart from the last one without reading on.
    partial = api_client.get(
        f"/sessions/{session_id}/events",
        params={"after_event_id": total - 5, "limit": 5},
    )
    page = contract.EventPage.model_validate(partial.json())
    assert [event.event_id for event in page.items] == list(range(total - 4, total + 1))
    assert page.next_cursor is None


def test_event_page_sql_upper_bound_is_the_page_end(
    api_client: httpx.Client, db_urls: DatabaseUrls, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The SQL itself, not a wall-clock threshold, carries the page's upper bound."""

    created = _new_session(api_client, speed="instant")
    session_id = created["id"]
    _start(api_client, session_id)
    ended = _finished_snapshot(api_client, session_id)
    _append_filler_events(db_urls, session_id, 300)
    total = ended.last_event_id + 300
    assert total > 200

    from ota_sim.persistence.pools import TechnicianPool
    from ota_sim.persistence.settings import load_settings

    original = views._all
    seen: list[dict[str, Any]] = []

    async def capture(conn: Any, sql: str, params: Any = None) -> list[dict[str, Any]]:
        seen.append(dict(params or {}))
        return await original(conn, sql, params)

    monkeypatch.setattr(views, "_all", capture)

    async def scenario() -> int:
        pool = TechnicianPool(load_settings().technician_database_url)
        try:
            async with pool.connect() as conn:
                rows = await views.select_events(
                    conn, UUID(session_id), after=0, up_to=total, limit=200
                )
                return len(rows)
        finally:
            await pool.dispose()

    assert asyncio.run(scenario()) == 200
    assert seen, "the page query was not observed"
    # Without the cut this is `total` (320+) and PostgreSQL reads every later row.
    assert seen[0]["up_to"] == 200, seen[0]


# --------------------------------------------------------------------------------------
# A6: one numeric bound for every public number in queries and cursors
# --------------------------------------------------------------------------------------


def _raw_cursor(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return base64.urlsafe_b64encode(raw.encode("ascii")).decode("ascii").rstrip("=")


def test_public_number_bounds_are_the_same_for_every_cursor_and_answer_422(
    api_client: httpx.Client,
) -> None:
    created = _new_session(api_client)
    session_id = created["id"]
    limit = views.MAX_PUBLIC_NUMBER
    assert limit == 9_999_999_999
    over = limit + 1
    huge = 2**63

    for path, params in (
        ("/events", {"after_event_id": over}),
        ("/events", {"after_event_id": huge}),
        ("/events", {"up_to_event_id": over}),
        ("/events", {"up_to_event_id": huge}),
        ("/stream", {"after": over}),
        ("/stream", {"after": huge}),
        ("/telemetry", {"up_to_sim_ms": huge}),
    ):
        response = api_client.get(f"/sessions/{session_id}{path}", params=params)
        assert response.status_code == 422, (
            path,
            params,
            response.status_code,
            response.text[:200],
        )
        assert_error(response, 422, "VALIDATION_ERROR")

    for value in (str(over), str(huge), "9" * 20):
        response = api_client.get(
            f"/sessions/{session_id}/stream", headers={"Last-Event-ID": value}
        )
        assert response.status_code == 422, value
        assert_error(response, 422, "VALIDATION_ERROR")

    # A self-made cursor is held to the same bound, in both of its numbers.
    for field in ("e", "u"):
        payload = {"v": 1, "k": "events", "s": session_id, "e": 1, "u": 1, field: huge}
        response = api_client.get(
            f"/sessions/{session_id}/events", params={"cursor": _raw_cursor(payload)}
        )
        assert response.status_code == 422, (field, response.status_code)
        assert_error(response, 422, "VALIDATION_ERROR")
    for field in ("q", "u"):
        payload = {"v": 1, "k": "telemetry", "s": session_id, "q": 1, "u": 1, field: huge}
        response = api_client.get(
            f"/sessions/{session_id}/telemetry", params={"cursor": _raw_cursor(payload)}
        )
        assert response.status_code == 422, (field, response.status_code)

    # The bound itself is accepted, not refused: a cursor at 9,999,999,999 is
    # simply ahead of this session and resyncs instead of failing.
    at_limit = api_client.get(f"/sessions/{session_id}/events", params={"after_event_id": limit})
    assert at_limit.status_code == 200
    assert at_limit.json()["items"] == []


# --------------------------------------------------------------------------------------
# A7: a blocked refresh ends the stream in a few seconds, without keepalives
# --------------------------------------------------------------------------------------


def test_stream_ends_when_the_database_blocks_refresh_without_keepalives(
    api_server: support.ApiServer, api_client: httpx.Client, db_urls: DatabaseUrls
) -> None:
    session_id, head = _paused_session(api_client)
    reader = _StreamThread(api_server, session_id, after=head, timeout=25.0)
    reader.start()
    try:
        reader.wait_until(lambda b: b.get("event") == "state", timeout=10.0)
        # Block every read of the technician session view: the reader's refresh
        # now waits, and no new moment can arrive.
        with _TableLock(db_urls.owner_dsn, "runner.runner_states"):
            started = time.monotonic()
            reader.wait_done(timeout=12.0, what="the stream to end after a blocked refresh")
            ended_after = time.monotonic() - started
        assert reader.error is None
        assert 2.5 <= ended_after < 10.0, ended_after
        assert "keepalive" not in reader.event_names()
        # No old state and no clock while the database was blocked: only the end.
        assert [name for name in reader.event_names() if name] == ["state"]
    finally:
        reader.close()


# --------------------------------------------------------------------------------------
# B4: state when the snapshot changes without an event; a real resync
# --------------------------------------------------------------------------------------


def test_stream_sends_state_when_the_snapshot_changes_without_an_event(
    api_server: support.ApiServer, api_client: httpx.Client
) -> None:
    created = _new_session(api_client, speed=120, scenario="missing_telemetry")
    session_id = created["id"]
    reader = _StreamThread(api_server, session_id, after=0, timeout=40.0)
    reader.start()
    try:
        _start(api_client, session_id)
        reader.wait_done(timeout=35.0, what="the ended missing_telemetry stream")
        assert reader.error is None
        assert reader.blocks[-1].get("event") == "end"
        states = [
            contract.Snapshot.model_validate(json.loads(block["data"]))
            for block in reader.blocks
            if block.get("event") == "state"
        ]
        assert len(states) >= 5
        # A single state may have the same public number as its predecessor. The
        # body (an open finding's evidence) changed while no event was written, so
        # the server must send a state and not only a clock.
        silent_changes = [
            (before, after)
            for before, after in itertools.pairwise(states)
            if before.last_event_id == after.last_event_id
            and before.clock_free() != after.clock_free()
        ]
        assert silent_changes, "no state changed without a new numbered event"
        assert any(before.findings != after.findings for before, after in silent_changes), (
            "the silent change was not in the open finding"
        )
    finally:
        reader.close()


def test_stream_resyncs_when_the_database_head_is_really_behind_the_cursor(
    api_server: support.ApiServer, api_client: httpx.Client
) -> None:
    session_id, head = _paused_session(api_client)
    reader = _StreamThread(api_server, session_id, after=head + 5)
    reader.start()
    try:
        reader.wait_done(timeout=10.0, what="the resync stream to close")
        assert reader.error is None
        resyncs = [block for block in reader.blocks if block.get("event") == "resync"]
        assert len(resyncs) == 1
        message = contract.Resync.model_validate(json.loads(resyncs[0]["data"]))
        assert message.reason == "CURSOR_AHEAD"
        assert message.last_event_id == head
        assert "state" not in reader.event_names()
        assert "end" not in reader.event_names()
        assert not [block for block in reader.blocks if "id" in block]
    finally:
        reader.close()


# --------------------------------------------------------------------------------------
# B4: every open stream ends at SIGTERM
# --------------------------------------------------------------------------------------


def test_every_open_stream_ends_at_sigterm(stream_urls: DatabaseUrls, tmp_path: Any) -> None:
    support.reset_database(stream_urls)
    server = support.start_api_server(stream_urls, tmp_path / "stream-sigterm-streams.log")
    readers: list[_StreamThread] = []
    try:
        with httpx.Client(base_url=server.api_url, timeout=30.0) as client:
            first_id, first_head = _paused_session(client)
            second_id, second_head = _paused_session(client)

        for session_id, head in (
            (first_id, first_head),
            (first_id, first_head),
            (second_id, second_head),
        ):
            reader = _StreamThread(server, session_id, after=head, timeout=30.0)
            reader.start()
            readers.append(reader)
        for reader in readers:
            reader.wait_until(lambda b: b.get("event") == "state", timeout=10.0)

        process = server.process
        assert process is not None and process.poll() is None
        started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        process.wait(timeout=15.0)
        assert time.monotonic() - started < 15.0
        for reader in readers:
            reader.wait_done(timeout=5.0, what="the stream to end at SIGTERM")
            assert reader.error is None
            assert "end" not in reader.event_names()
    finally:
        for reader in readers:
            reader.close()
        server.stop()


# --------------------------------------------------------------------------------------
# B4: a keepalive after 15 s of silence
# --------------------------------------------------------------------------------------


def test_keepalive_follows_fifteen_seconds_of_silence(
    api_server: support.ApiServer, api_client: httpx.Client
) -> None:
    session_id, head = _paused_session(api_client)
    reader = _StreamThread(api_server, session_id, after=head, timeout=25.0)
    reader.start()
    try:
        reader.wait_until(lambda b: b.get("event") == "state", timeout=10.0)
        started = time.monotonic()
        keepalive = reader.wait_until(
            lambda b: b.get("event") == "keepalive", timeout=20.0, what="a keepalive"
        )
        elapsed = time.monotonic() - started
        assert 13.5 <= elapsed <= 19.0, elapsed
        message = contract.Keepalive.model_validate(json.loads(keepalive["data"]))
        assert message.server_time_at.tzinfo is not None
        # Silence means silence: only the keepalive follows the state, no clock.
        assert [name for name in reader.event_names() if name] == ["state", "keepalive"]
    finally:
        reader.close()


# --------------------------------------------------------------------------------------
# D: two joins while the database fails answer the same 503
# --------------------------------------------------------------------------------------


def _blocked_policy_readers(urls: DatabaseUrls) -> int:
    async def scenario() -> int:
        async with connected(urls.admin_dsn) as connection:
            return int(
                await connection.fetchval(
                    "SELECT count(*) FROM pg_stat_activity WHERE usename = $1 "
                    "AND wait_event_type = 'Lock' AND query LIKE '%diagnostic_policies%' "
                    "AND pid <> pg_backend_pid()",
                    urls.technician.username,
                )
            )

    return asyncio.run(scenario())


def _terminate_blocked_policy_readers(urls: DatabaseUrls) -> int:
    async def scenario() -> int:
        async with connected(urls.admin_dsn) as connection:
            rows = await connection.fetch(
                "SELECT pid FROM pg_stat_activity WHERE usename = $1 "
                "AND wait_event_type = 'Lock' AND query LIKE '%diagnostic_policies%' "
                "AND pid <> pg_backend_pid()",
                urls.technician.username,
            )
            for row in rows:
                await connection.execute("SELECT pg_terminate_backend($1)", row["pid"])
            return len(rows)

    return asyncio.run(scenario())


def test_two_clients_joining_while_the_database_fails_both_get_503(
    api_server: support.ApiServer, api_client: httpx.Client, db_urls: DatabaseUrls
) -> None:
    vehicle = support.create_vehicle(api_client)
    scenario_id = support.scenario_id_by_slug(api_client, "healthy")
    created = support.create_session(api_client, vehicle["id"], scenario_id, speed=1)
    session_id = created["id"]

    def ask() -> httpx.Response:
        with httpx.Client(base_url=api_server.api_url, timeout=25.0) as client:
            return client.get(f"/sessions/{session_id}/stream", params={"after": 0})

    with (
        _TableLock(db_urls.owner_dsn, "observed.diagnostic_policies"),
        concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool,
    ):
        first = pool.submit(ask)
        # The first join has the shared head and waits in the snapshot read.
        _wait_for(
            lambda: _blocked_policy_readers(db_urls) > 0,
            timeout=10.0,
            what="the first join to wait on the policy lock",
        )
        second = pool.submit(ask)
        time.sleep(0.5)  # the second join now waits on the shared reader's lock
        assert _terminate_blocked_policy_readers(db_urls) >= 1
        first_response = first.result(timeout=25.0)
        second_response = second.result(timeout=25.0)

    assert_error(first_response, 503, "DATABASE_UNAVAILABLE")
    assert_error(second_response, 503, "DATABASE_UNAVAILABLE")


# --------------------------------------------------------------------------------------
# Shutdown with a large answer nobody reads (every route, not only the stream)
# --------------------------------------------------------------------------------------


def _read_until_close(sock: socket.socket, first: bytes, *, pause: float) -> tuple[bytes, float]:
    """Read an HTTP response slowly but steadily to EOF; return header/body and time."""

    chunks = [first]
    started = time.monotonic()
    with contextlib.suppress(socket.timeout):
        while True:
            chunk = sock.recv(65536)
            if not chunk:
                break
            chunks.append(chunk)
            if pause:
                time.sleep(pause)
    return b"".join(chunks), time.monotonic() - started


def test_unread_large_report_is_aborted_and_sigterm_ends_the_server(
    stream_urls: DatabaseUrls, tmp_path: Any
) -> None:
    """A report nobody reads is not allowed to hold shutdown past 10 s."""

    support.reset_database(stream_urls)
    server = support.start_api_server(stream_urls, tmp_path / "report-unread.log")
    stuck: socket.socket | None = None
    try:
        session_id, _ = _big_paused_report_session(server, stream_urls)
        with httpx.Client(base_url=server.api_url, timeout=30.0) as client:
            running = _new_session(client, speed=1)
            _start(client, running["id"])
        # The report is many megabytes; the client reads only the response headers.
        stuck = _stuck_connection(server, f"/api/v1/sessions/{session_id}/report?format=html")
        # One other request must not prune a connection whose bytes are still queued.
        with httpx.Client(base_url=server.api_url, timeout=30.0) as other:
            assert other.get("/health/live").status_code == 200
        time.sleep(1.0)
        process = server.process
        assert process is not None and process.poll() is None
        started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        try:
            process.wait(timeout=15.0)
        except Exception:
            process.kill()
            process.wait(timeout=5.0)
            raise AssertionError("SIGTERM did not end the server within 15 s") from None
        assert time.monotonic() - started < 15.0

        async def running_row() -> dict[str, Any]:
            async with connected(stream_urls.owner_dsn) as owner:
                row = await owner.fetchrow(
                    "SELECT runner_state, sim_ms FROM runner.runner_states WHERE session_id = $1",
                    UUID(running["id"]),
                )
                assert row is not None
                return dict(row)

        row = asyncio.run(running_row())
        # A normal graceful end never cancels the running session; the next takeover
        # pauses it. It is still a live session here, not a failed or finished one.
        assert row["runner_state"] in ("RUNNING", "RESTART_PAUSED"), row
    finally:
        if stuck is not None:
            stuck.close()
        server.stop()


def test_a_slow_reader_that_finishes_within_ten_seconds_gets_the_whole_report(
    stream_urls: DatabaseUrls, tmp_path: Any
) -> None:
    """The ten-second abort is for a connection still open at the limit, not a slow one."""

    support.reset_database(stream_urls)
    server = support.start_api_server(stream_urls, tmp_path / "report-slow-reader.log")
    reader: socket.socket | None = None
    try:
        session_id, _ = _big_paused_report_session(server, stream_urls)
        reader = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        # A larger buffer than the stuck clients: this reader really drains 14.6 MB.
        reader.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
        reader.settimeout(20.0)
        reader.connect(("127.0.0.1", server.port))
        reader.sendall(
            f"GET /api/v1/sessions/{session_id}/report?format=html HTTP/1.1\r\n"
            "Host: 127.0.0.1\r\nConnection: close\r\n\r\n".encode("ascii")
        )
        first = reader.recv(4096)
        assert first.startswith(b"HTTP/1.1 200"), first[:80]
        process = server.process
        assert process is not None and process.poll() is None
        process.send_signal(signal.SIGTERM)
        data, elapsed = _read_until_close(reader, first, pause=0.01)
        assert elapsed < 10.0, elapsed
        header, body = data.split(b"\r\n\r\n", 1)
        content_length = next(
            int(line.split(b":", 1)[1].strip())
            for line in header.split(b"\r\n")
            if line.lower().startswith(b"content-length:")
        )
        assert len(body) == content_length, (len(body), content_length)
        assert len(body) > 8_000_000, len(body)
        assert b"<!doctype html>" in body[:200]
        process.wait(timeout=15.0)
    finally:
        if reader is not None:
            reader.close()
        server.stop()


# --------------------------------------------------------------------------------------
# A failed page task must not stay in the shared cache after its last client left
# --------------------------------------------------------------------------------------


def test_a_failed_page_task_is_removed_from_the_shared_cache() -> None:
    async def scenario() -> None:
        registry = StreamRegistry(None)  # type: ignore[arg-type]
        session_id = UUID(int=1)
        key = (session_id, 0, 2)

        async def failing(*_: Any) -> tuple[str, int]:
            raise views.ContractRefused("page failed for the test")

        registry._read_page = failing  # type: ignore[method-assign]
        task = registry.page_task(*key)
        with pytest.raises(views.ContractRefused):
            await task
        await asyncio.sleep(0)
        assert key not in registry._pages, "a failed page task stayed cached"

        async def succeeding(*_: Any) -> tuple[str, int]:
            return "ok", 2

        registry._read_page = succeeding  # type: ignore[method-assign]
        again = registry.page_task(*key)
        assert await again == ("ok", 2)
        assert key in registry._pages

    asyncio.run(scenario())
