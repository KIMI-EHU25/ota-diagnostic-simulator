"""The stream's state and GET diagnostics agree at every simulated second of a live run.

A session is started at speed 1 with an early end of reports, so a TELEMETRY_STALE
finding opens after 15 s and its running values (last seen second and observed age)
change every simulated second without any new event.  A reader records the stream
from the first second; a poller records GET diagnostics at each simulated second.
For a stretch of consecutive seconds with an open finding, no event and the runner
still RUNNING, every second must carry a ``state`` whose snapshot is the diagnostics
snapshot of that same second, up to the four clock fields.  The control shows why a
``clock`` in place of such a ``state`` would be wrong: the clock-free snapshot is not
the previous state anymore (the open finding's running values moved), while at an
earlier quiet second where it did not move a ``clock`` was enough.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import threading
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import httpx
import pytest

from ota_sim.api import contract_models as contract

from . import support
from .support import DatabaseUrls, connected

pytestmark = pytest.mark.integration

SPEED = 1
OBSERVATION_SECONDS = 8
POLL_SECONDS = 0.02
DEADLINE_SECONDS = 50.0
# Short pre-download stages and no reports after the download starts: the last report
# is delivered before the download, and TELEMETRY_STALE opens at 15 s.
FAST_SILENCE_CONFIG = {
    "faults": {"telemetry_suppression": {"after_download_ms": 0}},
    "idle_ms": 1000,
    "update_available_ms": 1000,
    "precheck_ms": 1000,
    "connecting_ms": 1000,
}


def _run(coroutine: Any) -> Any:
    return asyncio.run(coroutine)


def _sse_blocks(lines: Iterable[str]) -> Iterator[dict[str, str]]:
    current: dict[str, str] = {}
    for line in lines:
        if line == "":
            if current:
                yield current
                current = {}
            continue
        field, _, value = line.partition(": ")
        current[field] = value
    if current:
        yield current


@dataclass
class _Recording:
    """What the one stream reader saw, guarded because the poller reads snapshots of it."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    states: list[dict[str, Any]] = field(default_factory=list)
    clocks: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    ends: list[dict[str, Any]] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def add(self, kind: str, value: Any) -> None:
        with self.lock:
            getattr(self, kind).append(value)

    def error(self, message: str) -> None:
        with self.lock:
            self.errors.append(message)

    def snapshot(self) -> dict[str, list[Any]]:
        with self.lock:
            return {
                "states": list(self.states),
                "clocks": list(self.clocks),
                "events": list(self.events),
                "ends": list(self.ends),
                "errors": list(self.errors),
            }


def _read_stream(
    server: support.ApiServer,
    session_id: str,
    recording: _Recording,
    stop: threading.Event,
) -> None:
    """Read the live stream from cursor 0 until the test stops the reader."""

    try:
        with (
            httpx.Client(base_url=server.api_url, timeout=httpx.Timeout(30.0, read=10.0)) as client,
            client.stream("GET", f"/sessions/{session_id}/stream", params={"after": 0}) as response,
        ):
            if response.status_code != 200:
                recording.error(f"stream status {response.status_code}")
                return
            lines = response.iter_lines()
            first = next(lines, None)
            if first != "retry: 2000":
                recording.error(f"stream first line {first!r}")
                return
            for block in _sse_blocks(lines):
                if stop.is_set():
                    return
                kind = block.get("event")
                if kind == "state":
                    recording.add("states", json.loads(block["data"]))
                elif kind == "clock":
                    recording.add("clocks", json.loads(block["data"]))
                elif kind == "session_event":
                    recording.add("events", json.loads(block["data"]))
                elif kind == "end":
                    recording.add("ends", json.loads(block["data"]))
                    return
                elif kind == "resync":
                    recording.error("unexpected resync")
                    return
                elif kind != "keepalive":
                    recording.error(f"unexpected stream message {kind!r}")
                    return
    except Exception as exc:  # the client is closed when the test ends the reader
        if not stop.is_set():
            recording.error(f"{type(exc).__name__}: {exc}")


@pytest.fixture(scope="module")
def stream_urls(db_urls: DatabaseUrls, database_ready: DatabaseUrls) -> Iterator[DatabaseUrls]:
    """A database and a server of their own, so the reset and the runner are ours."""

    database = support.derived_database_name(db_urls, "technician_stream_consistency")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        support.bootstrap_session_database(urls)
        yield urls
    finally:
        support.drop_database(db_urls, database)


@pytest.fixture
def stream_environment(
    stream_urls: DatabaseUrls, tmp_path: pathlib.Path
) -> Iterator[tuple[DatabaseUrls, support.ApiServer, httpx.Client]]:
    support.reset_database(stream_urls)
    server = support.start_api_server(stream_urls, tmp_path / "stream-server.log")
    try:
        with httpx.Client(base_url=server.api_url, timeout=30.0) as client:
            yield stream_urls, server, client
    finally:
        server.stop()


def _fast_silence(urls: DatabaseUrls, session_id: str) -> None:
    async def update() -> None:
        async with connected(urls.owner_dsn) as connection:
            await connection.execute(
                "UPDATE private.simulation_configs SET config = config || $2::jsonb "
                "WHERE session_id = $1",
                UUID(session_id),
                json.dumps(FAST_SILENCE_CONFIG),
            )

    _run(update())


def _open_stale(snapshot: contract.Snapshot) -> contract.Finding | None:
    for finding in snapshot.findings:
        if finding.code == "TELEMETRY_STALE" and finding.status == "OPEN":
            return finding
    return None


def _find_open_state_window(
    diagnostics: dict[int, contract.Snapshot],
    state_sims: set[int],
    *,
    need: int,
) -> list[int] | None:
    """Consecutive seconds, each with no new event, an open finding and a stream state."""

    candidates: list[int] = []
    for sim_ms in sorted(diagnostics):
        snapshot = diagnostics[sim_ms]
        previous = diagnostics.get(sim_ms - 1000)
        if previous is None:
            continue
        if snapshot.session.runner_state != "RUNNING":
            continue
        if snapshot.last_event_id != previous.last_event_id:
            continue
        if _open_stale(snapshot) is None:
            continue
        if sim_ms not in state_sims:
            continue
        candidates.append(sim_ms)
    run: list[int] = []
    for sim_ms in candidates:
        if run and sim_ms == run[-1] + 1000:
            run.append(sim_ms)
        else:
            run = [sim_ms]
        if len(run) >= need:
            return run[:need]
    return None


def test_stream_state_is_diagnostics_at_every_quiet_open_finding_second(
    stream_environment: tuple[DatabaseUrls, support.ApiServer, httpx.Client],
) -> None:
    urls, server, client = stream_environment
    vehicle = support.create_vehicle(client)
    scenario_id = support.scenario_id_by_slug(client, "healthy")
    created = support.create_session(client, vehicle["id"], scenario_id, speed=SPEED)
    session_id = created["id"]
    _fast_silence(urls, session_id)
    started = client.post(f"/sessions/{session_id}/start")
    assert started.status_code == 200, started.text[:500]
    assert started.json()["runner_state"] == "RUNNING"

    recording = _Recording()
    stop = threading.Event()
    reader = threading.Thread(
        target=_read_stream, args=(server, session_id, recording, stop), daemon=True
    )
    reader.start()
    diagnostics: dict[int, contract.Snapshot] = {}
    window: list[int] | None = None
    deadline = time.monotonic() + DEADLINE_SECONDS

    def look() -> contract.Snapshot | None:
        """Read diagnostics once and look for the window in everything seen so far."""

        nonlocal window
        response = client.get(f"/sessions/{session_id}/diagnostics")
        if response.status_code != 200:
            return None
        snapshot = contract.Snapshot.model_validate(response.json())
        diagnostics[snapshot.evaluated_sim_ms] = snapshot
        recorded = recording.snapshot()
        state_sims = {int(item["evaluated_sim_ms"]) for item in recorded["states"]}
        window = _find_open_state_window(diagnostics, state_sims, need=OBSERVATION_SECONDS)
        return snapshot

    def told(sim_ms: int) -> bool:
        states = recording.snapshot()["states"]
        return any(int(item["evaluated_sim_ms"]) == sim_ms for item in states)

    try:
        while time.monotonic() < deadline:
            seen = look()
            if seen is not None and _open_stale(seen) is not None:
                break
            time.sleep(POLL_SECONDS)
        # Now every second is needed, and a busy computer may take longer than one to look.
        # So the session waits at each second until it was read and the stream has told it.
        with support.SecondsByHand(urls, session_id) as seconds:
            while window is None and time.monotonic() < deadline:
                now = seconds.next(timeout=max(0.1, deadline - time.monotonic()))
                while not told(now) and time.monotonic() < deadline:
                    time.sleep(POLL_SECONDS)
                look()
        if window is None:
            recorded = recording.snapshot()
            raise AssertionError(
                "no run of "
                f"{OBSERVATION_SECONDS} quiet open-finding seconds was captured: "
                f"diagnostics={sorted(diagnostics)[-10:]}, "
                f"states={len(recorded['states'])}, clocks={len(recorded['clocks'])}, "
                f"errors={recorded['errors']}"
            )
        assert client.post(f"/sessions/{session_id}/cancel").status_code == 200
    finally:
        stop.set()
        reader.join(timeout=15.0)
        if reader.is_alive():  # pragma: no cover - a stuck reader would be a real bug
            client.post(f"/sessions/{session_id}/cancel")
            reader.join(timeout=5.0)

    recorded = recording.snapshot()
    assert recorded["errors"] == [], recorded["errors"]
    assert not reader.is_alive()

    state_by_sim: dict[int, list[dict[str, Any]]] = {}
    for item in recorded["states"]:
        state_by_sim.setdefault(int(item["evaluated_sim_ms"]), []).append(item)
    clock_by_sim: dict[int, list[dict[str, Any]]] = {}
    for item in recorded["clocks"]:
        clock_by_sim.setdefault(int(item["sim_ms"]), []).append(item)

    # 0. Every captured second of the run that carried a state agrees with the
    #    diagnostics of that same second, whether or not an event was written then.
    common = sorted(set(state_by_sim) & set(diagnostics))
    assert len(common) >= OBSERVATION_SECONDS, common
    for sim_ms in common:
        state = contract.Snapshot.model_validate(state_by_sim[sim_ms][-1])
        diag = diagnostics[sim_ms]
        assert state.evaluated_sim_ms == diag.evaluated_sim_ms == sim_ms
        assert state.session.sim_ms == sim_ms
        assert state.last_event_id == diag.last_event_id
        assert state.session.runner_state == diag.session.runner_state
        assert state.clock_free() == diag.clock_free()
        assert state.evidence.age_ms == diag.evidence.age_ms

    # 1. The chosen seconds are consecutive, carry no new event, keep the runner
    #    RUNNING and open the stale finding; the stream delivered a state each second.
    assert window == list(range(window[0], window[0] + OBSERVATION_SECONDS * 1000, 1000))
    first_event_id = diagnostics[window[0]].last_event_id
    assert first_event_id == diagnostics[window[-1]].last_event_id
    for sim_ms in window:
        diag = diagnostics[sim_ms]
        assert diag.session.runner_state == "RUNNING"
        assert diag.last_event_id == first_event_id
        open_finding = _open_stale(diag)
        assert open_finding is not None
        assert open_finding.status == "OPEN"
        assert open_finding.last_seen_sim_ms == sim_ms

        states = state_by_sim.get(sim_ms)
        assert states, f"no stream state at quiet open-finding second {sim_ms}"
        assert len(states) == 1, f"more than one stream state at second {sim_ms}"
        state = contract.Snapshot.model_validate(states[0])
        assert state.evaluated_sim_ms == sim_ms
        assert state.session.sim_ms == sim_ms
        assert state.session.runner_state == "RUNNING"
        assert state.last_event_id == diag.last_event_id == first_event_id
        assert state.findings == diag.findings
        assert _open_stale(state) == open_finding
        # The same moment and the same fields up to the four clock values.
        assert state.clock_free() == diag.clock_free()
        assert state.evidence.age_ms == diag.evidence.age_ms
        # The finding's running values really moved this second without an event:
        # the observed age and the last-seen second both grew by exactly one second.
        prior = _open_stale(diagnostics.get(sim_ms - 1000, diag))
        if prior is not None and prior.code == "TELEMETRY_STALE":
            assert int(open_finding.compared_values["age_ms"]) == (
                int(prior.compared_values["age_ms"]) + 1000
            )
            assert open_finding.last_seen_sim_ms == prior.last_seen_sim_ms + 1000
        # A bug that sent a clock instead of this state would leave the previous
        # state's clock-free body in the view, and that body is not this moment's.
        previous_states = state_by_sim.get(sim_ms - 1000)
        assert previous_states, f"no previous stream state before {sim_ms}"
        before = contract.Snapshot.model_validate(previous_states[-1])
        assert before.clock_free() != diag.clock_free(), (
            f"a clock in place of the state at {sim_ms} would have matched; "
            "the control cannot be shown"
        )
        previous_body = before.clock_free()
        current_body = diag.clock_free()
        previous_open = _open_stale(before)
        assert previous_open is not None
        assert (
            previous_open.last_seen_sim_ms != open_finding.last_seen_sim_ms
            or previous_open.compared_values["age_ms"] != open_finding.compared_values["age_ms"]
        ), "the state difference is not in the open finding's running values"
        assert previous_body != current_body

    # 2. At a quiet second where only the clock moved, a clock was enough and its
    #    fields are the diagnostics clock fields (body equal to the previous state).
    clock_only = [
        sim_ms
        for sim_ms in sorted(clock_by_sim)
        if sim_ms in diagnostics and sim_ms not in state_by_sim and sim_ms > min(state_by_sim)
    ]
    assert clock_only, "no quiet clock-only second was captured"
    for sim_ms in clock_only:
        diag = diagnostics[sim_ms]
        previous_sims = [t for t in state_by_sim if t < sim_ms]
        if not previous_sims:
            continue
        previous = contract.Snapshot.model_validate(state_by_sim[max(previous_sims)][-1])
        clocks = [contract.Clock.model_validate(item) for item in clock_by_sim[sim_ms]]
        clock = clocks[-1]
        assert clock.sim_ms == sim_ms
        assert clock.last_event_id == diag.last_event_id
        assert clock.age_ms == diag.evidence.age_ms
        assert previous.clock_free() == diag.clock_free(), (
            f"a clock-only second at {sim_ms} changed the snapshot outside the clock"
        )
