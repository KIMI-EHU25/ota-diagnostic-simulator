"""Technician views of paired sessions: equal reports, different hidden histories.

Two sessions receive the same reports and the same commands at the same simulated
seconds, but their private event rows differ: one pair has two more hidden events,
the other has other hidden event times.  At checkpoints from the first 100 s through
the silent period (the reports stop after 300 s) to the ended session, every answer a
technician can ask for is compared: the session answer, the diagnostics snapshot, all
event pages, all telemetry pages, the telemetry CSV and the live stream.

The control shows that the pair really would differ if a public answer carried the
internal event number or a hidden event time: from the second public event on the
internal numbers of the public events differ by two in the first pair while the public
event pages are equal, and a valid projected event list that exposes the internal
numbers differs.  The tests read a database owned by a server started with the lifespan
off, so the read server never ticks either session and both are frozen at the same
simulated second.
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import subprocess
import sys
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
import pytest

from ota_sim.api import contract_models as contract
from ota_sim.persistence.events import OwnerChangedPayload, append_event
from ota_sim.persistence.pools import ApplicationPool
from ota_sim.runner.controls import pause_session_transaction, set_speed_transaction
from ota_sim.runner.store import (
    commit_next_tick,
    load_runtime,
    resume_session_transaction,
    start_session_transaction,
)

from . import support
from .support import DatabaseUrls, connected

pytestmark = pytest.mark.integration

SPEED = 5
TELEMETRY_SUPPRESSION_MS = 300_000
EARLY_CHECKPOINT_MS = 100_000
SILENCE_CHECKPOINT_MS = 350_000
AFTER_COMMANDS_CHECKPOINT_MS = 360_000
HIDDEN_TIME_SHIFT_MS = 5_000

CLOCK_KEYS = frozenset({"created_at", "started_at", "finished_at", "recorded_at", "server_time_at"})


# --------------------------------------------------------------------------------------
# A read server: the real API and stream, but never the runner
# --------------------------------------------------------------------------------------


def _start_read_server(urls: DatabaseUrls, log_path: pathlib.Path) -> support.ApiServer:
    """Start ``uvicorn`` with its lifespan off so no runner takes over the sessions.

    The technician routes need only the pools and the stream registry.  Without the
    lifespan there is no ownership lock, no supervisor and no tick, so a session can
    be read while it is RUNNING at exactly the simulated second the pair was driven to.
    """

    port = support.free_port()
    server = support.ApiServer(urls=urls, port=port, log_path=log_path)
    log_path.parent.mkdir(parents=True, exist_ok=True)
    server.log_handle = log_path.open("a", encoding="utf-8")
    server.process = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-m",
            "uvicorn",
            "ota_sim.api.app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
            "--lifespan",
            "off",
        ],
        cwd=support.REPO_ROOT,
        env=support.manage_env(urls),
        stdout=server.log_handle,
        stderr=subprocess.STDOUT,
    )
    deadline = time.monotonic() + 40.0
    while time.monotonic() < deadline:
        process = server.process
        if process is not None and process.poll() is not None:
            tail = server.read_log()[-2500:]
            server.stop()
            raise AssertionError(f"read server exited with {process.returncode}:\n{tail}")
        try:
            live = httpx.get(server.api_url + "/health/live", timeout=2.0)
            if live.status_code == 200:
                return server
        except httpx.HTTPError:
            pass
        time.sleep(0.15)
    tail = server.read_log()[-2500:]
    server.stop()
    raise AssertionError(f"read server did not become live:\n{tail}")


@dataclass
class _Pair:
    first_id: str
    second_id: str
    first_vehicle_id: str
    second_vehicle_id: str
    first_code: str
    second_code: str


@pytest.fixture(scope="module")
def equivalence_urls(db_urls: DatabaseUrls, database_ready: DatabaseUrls) -> Iterator[DatabaseUrls]:
    """A database of its own: the read server never shares the configured runner lock."""

    database = support.derived_database_name(db_urls, "technician_equivalence")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        support.bootstrap_session_database(urls)
        yield urls
    finally:
        support.drop_database(db_urls, database)


@pytest.fixture
def equivalence_environment(
    equivalence_urls: DatabaseUrls, tmp_path: pathlib.Path
) -> Iterator[tuple[DatabaseUrls, httpx.Client, support.ApiServer]]:
    support.reset_database(equivalence_urls)
    server = _start_read_server(equivalence_urls, tmp_path / "read-server.log")
    try:
        with httpx.Client(base_url=server.api_url, timeout=30.0) as client:
            yield equivalence_urls, client, server
    finally:
        server.stop()


# --------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------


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


def _create_pair_session(client: httpx.Client) -> tuple[dict[str, Any], dict[str, Any]]:
    vehicle = support.create_vehicle(client)
    scenario_id = support.scenario_id_by_slug(client, "healthy")
    created = support.create_session(client, vehicle["id"], scenario_id, speed=SPEED)
    return vehicle, created


async def _suppress_telemetry(urls: DatabaseUrls, session_ids: Iterable[str]) -> None:
    """Suppress reports after 300 s of download for both sessions (the silent period)."""

    extra = json.dumps(
        {"faults": {"telemetry_suppression": {"after_download_ms": TELEMETRY_SUPPRESSION_MS}}}
    )
    async with connected(urls.owner_dsn) as connection:
        for session_id in session_ids:
            await connection.execute(
                "UPDATE private.simulation_configs SET config = config || $2::jsonb "
                "WHERE session_id = $1",
                UUID(session_id),
                extra,
            )


async def _current_epoch(urls: DatabaseUrls) -> int:
    async with connected(urls.owner_dsn) as connection:
        return int(await connection.fetchval("SELECT epoch FROM runner.runner_ownership"))


async def _raw_events(urls: DatabaseUrls, session_id: str) -> list[dict[str, Any]]:
    async with connected(urls.owner_dsn) as connection:
        rows = await connection.fetch(
            "SELECT event_id, public_id, sim_ms, event_type, visibility "
            "FROM runner.session_events WHERE session_id = $1 ORDER BY event_id",
            UUID(session_id),
        )
    return [dict(row) for row in rows]


async def _retime_hidden_events(urls: DatabaseUrls, session_id: str) -> None:
    """Give every hidden event of the second session another time (pair with other times)."""

    async with connected(urls.owner_dsn) as connection:
        await connection.execute(
            "UPDATE runner.session_events SET sim_ms = sim_ms + $2 "
            "WHERE session_id = $1 AND public_id IS NULL",
            UUID(session_id),
            HIDDEN_TIME_SHIFT_MS,
        )


# --------------------------------------------------------------------------------------
# Normalising identity and wall-clock fields; comparing all public views
# --------------------------------------------------------------------------------------


def _normalize(
    value: Any,
    *,
    session_id: str,
    vehicle_id: str,
    synthetic_code: str,
) -> Any:
    if isinstance(value, dict):
        return {
            key: (
                "<wall-clock>"
                if key in CLOCK_KEYS and item is not None
                else _normalize(
                    item,
                    session_id=session_id,
                    vehicle_id=vehicle_id,
                    synthetic_code=synthetic_code,
                )
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [
            _normalize(
                item,
                session_id=session_id,
                vehicle_id=vehicle_id,
                synthetic_code=synthetic_code,
            )
            for item in value
        ]
    if isinstance(value, str):
        if value == session_id:
            return "<session>"
        if value == vehicle_id:
            return "<vehicle>"
        if value == synthetic_code:
            return "<synthetic-code>"
    return value


def _normalize_for(pair: _Pair, first: bool, value: Any) -> Any:
    return _normalize(
        value,
        session_id=pair.first_id if first else pair.second_id,
        vehicle_id=pair.first_vehicle_id if first else pair.second_vehicle_id,
        synthetic_code=pair.first_code if first else pair.second_code,
    )


def _snapshot(client: httpx.Client, session_id: str) -> contract.Snapshot:
    response = client.get(f"/sessions/{session_id}/diagnostics")
    assert response.status_code == 200, response.text[:500]
    return contract.Snapshot.model_validate(response.json())


def _all_events(client: httpx.Client, session_id: str) -> list[contract.Event]:
    items: list[contract.Event] = []
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"limit": 200}
        if cursor is not None:
            params["cursor"] = cursor
        response = client.get(f"/sessions/{session_id}/events", params=params)
        assert response.status_code == 200, response.text[:500]
        page = contract.EventPage.model_validate(response.json())
        items.extend(page.items)
        cursor = page.next_cursor
        if cursor is None:
            return items


def _all_telemetry(client: httpx.Client, session_id: str) -> list[contract.Sample]:
    items: list[contract.Sample] = []
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"limit": 200}
        if cursor is not None:
            params["cursor"] = cursor
        response = client.get(f"/sessions/{session_id}/telemetry", params=params)
        assert response.status_code == 200, response.text[:500]
        page = contract.TelemetryPage.model_validate(response.json())
        items.extend(page.items)
        cursor = page.next_cursor
        if cursor is None:
            return items


def _csv(client: httpx.Client, session_id: str) -> str:
    response = client.get(f"/sessions/{session_id}/telemetry", params={"format": "csv"})
    assert response.status_code == 200, response.text[:500]
    assert response.headers["content-type"].startswith("text/csv")
    return response.text


def _read_stream(
    server: support.ApiServer, session_id: str, *, head: int, ended: bool
) -> tuple[list[contract.Event], contract.Snapshot, contract.End | None]:
    """Read the stream from cursor 0 up to its state at ``head`` (and ``end`` if ended)."""

    events: list[contract.Event] = []
    state: contract.Snapshot | None = None
    end: contract.End | None = None
    timeout = httpx.Timeout(20.0, read=20.0)
    with (
        httpx.Client(base_url=server.api_url, timeout=timeout) as stream_client,
        stream_client.stream(
            "GET", f"/sessions/{session_id}/stream", params={"after": 0}
        ) as response,
    ):
        assert response.status_code == 200, response.read()[:500]
        lines = response.iter_lines()
        assert next(lines) == "retry: 2000"
        for block in _sse_blocks(lines):
            kind = block.get("event")
            if kind == "session_event":
                events.append(contract.Event.model_validate(json.loads(block["data"])))
            elif kind == "state":
                candidate = contract.Snapshot.model_validate(json.loads(block["data"]))
                if candidate.last_event_id == head:
                    state = candidate
                    if not ended:
                        break
            elif kind == "end":
                end = contract.End.model_validate(json.loads(block["data"]))
                break
            elif kind in ("resync", "keepalive"):
                raise AssertionError(f"unexpected stream message {kind!r}")
    assert state is not None, "the stream delivered no state at the current public position"
    assert state.last_event_id == head
    if ended:
        assert end is not None and end.last_event_id == head
    else:
        assert end is None
    return events, state, end


def _assert_same(
    pair: _Pair,
    first: Any,
    second: Any,
    *,
    label: str,
    what: str,
) -> None:
    assert _normalize_for(pair, True, first) == _normalize_for(pair, False, second), (
        f"{label}: {what} differs between the paired sessions"
    )


def _assert_views_match(
    client: httpx.Client,
    server: support.ApiServer,
    pair: _Pair,
    *,
    expected_sim_ms: int,
    label: str,
    ended: bool,
) -> tuple[contract.Snapshot, contract.Snapshot]:
    """Every technician answer of both sessions, at the same simulated second."""

    first = _snapshot(client, pair.first_id)
    second = _snapshot(client, pair.second_id)
    assert first.evaluated_sim_ms == expected_sim_ms, label
    assert second.evaluated_sim_ms == expected_sim_ms, label
    assert first.last_event_id == second.last_event_id, f"{label}: event bound differs"
    head = first.last_event_id
    assert first.session.runner_state == second.session.runner_state, label

    # The session answer.
    answer_first = contract.Session.model_validate(client.get(f"/sessions/{pair.first_id}").json())
    answer_second = contract.Session.model_validate(
        client.get(f"/sessions/{pair.second_id}").json()
    )
    assert answer_first.sim_ms == answer_second.sim_ms == expected_sim_ms, label
    assert answer_first.last_event_id == answer_second.last_event_id == head, label
    _assert_same(
        pair,
        answer_first.model_dump(mode="json"),
        answer_second.model_dump(mode="json"),
        label=label,
        what="the session answer",
    )

    # The snapshot and the public history.
    _assert_same(
        pair,
        first.model_dump(mode="json"),
        second.model_dump(mode="json"),
        label=label,
        what="the diagnostics snapshot",
    )
    events_first = _all_events(client, pair.first_id)
    events_second = _all_events(client, pair.second_id)
    assert [event.event_id for event in events_first] == list(range(1, head + 1)), label
    assert [event.event_id for event in events_second] == list(range(1, head + 1)), label
    _assert_same(
        pair,
        [event.model_dump(mode="json") for event in events_first],
        [event.model_dump(mode="json") for event in events_second],
        label=label,
        what="the public events",
    )

    # Telemetry pages and the CSV export.
    telemetry_first = _all_telemetry(client, pair.first_id)
    telemetry_second = _all_telemetry(client, pair.second_id)
    assert [sample.source_sequence for sample in telemetry_first] == list(
        range(1, len(telemetry_first) + 1)
    ), label
    _assert_same(
        pair,
        [sample.model_dump(mode="json") for sample in telemetry_first],
        [sample.model_dump(mode="json") for sample in telemetry_second],
        label=label,
        what="the telemetry reports",
    )
    csv_first = _csv(client, pair.first_id)
    csv_second = _csv(client, pair.second_id)
    _assert_same(
        pair,
        csv_first.replace(pair.first_id, "<session>").replace(pair.first_code, "<synthetic-code>"),
        csv_second.replace(pair.second_id, "<session>").replace(
            pair.second_code, "<synthetic-code>"
        ),
        label=label,
        what="the telemetry CSV",
    )

    # The stream: all numbered events, the state of the same moment (and end if ended).
    stream_events_first, stream_state_first, stream_end_first = _read_stream(
        server, pair.first_id, head=head, ended=ended
    )
    stream_events_second, stream_state_second, stream_end_second = _read_stream(
        server, pair.second_id, head=head, ended=ended
    )
    _assert_same(
        pair,
        [event.model_dump(mode="json") for event in stream_events_first],
        [event.model_dump(mode="json") for event in stream_events_second],
        label=label,
        what="the stream's numbered events",
    )
    _assert_same(
        pair,
        stream_state_first.model_dump(mode="json"),
        stream_state_second.model_dump(mode="json"),
        label=label,
        what="the stream state",
    )
    assert stream_state_first.evaluated_sim_ms == expected_sim_ms, label
    assert stream_state_second.evaluated_sim_ms == expected_sim_ms, label
    assert stream_state_first == first
    assert stream_state_second == second
    if ended:
        assert stream_end_first is not None and stream_end_second is not None
        _assert_same(
            pair,
            stream_end_first.model_dump(mode="json"),
            stream_end_second.model_dump(mode="json"),
            label=label,
            what="the stream end",
        )
    return first, second


# --------------------------------------------------------------------------------------
# The controls: the hidden histories really differ, and an internal number would show
# --------------------------------------------------------------------------------------


def _hidden(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [row for row in rows if row["public_id"] is None]


def _public(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(
        (row for row in rows if row["public_id"] is not None),
        key=lambda row: row["public_id"],
    )


def _assert_hidden_number_control(
    rows_first: list[dict[str, Any]],
    rows_second: list[dict[str, Any]],
    events_first: list[contract.Event],
) -> None:
    """The pair has another NUMBER of hidden events, and an internal-number view differs.

    The second session carries two extra private events before its start.  Its public
    events from the second one on have internal numbers two ahead of the first session,
    while the public event pages (and numbers) are equal.  A valid event list that
    exposes the internal number where the public one belongs is equal in shape and type
    to the public one but differs between the two sessions: the control fails by a
    difference, not by a validation error.
    """

    hidden_first = _hidden(rows_first)
    hidden_second = _hidden(rows_second)
    assert len(hidden_second) == len(hidden_first) + 2
    assert [row["event_type"] for row in hidden_second[:2]] == ["OWNER_CHANGED"] * 2
    assert [row["visibility"] for row in hidden_second[:2]] == ["PRIVATE"] * 2

    public_first = _public(rows_first)
    public_second = _public(rows_second)
    assert [row["public_id"] for row in public_first] == [row["public_id"] for row in public_second]
    internal_first = [row["event_id"] for row in public_first]
    internal_second = [row["event_id"] for row in public_second]
    assert internal_first != internal_second
    # Event 1 (SESSION_CREATED) precedes the two extra hidden rows in both sessions;
    # every later public event has an internal number two ahead in the second session.
    assert internal_first[0] == internal_second[0] == 1
    assert internal_second[1:] == [number + 2 for number in internal_first[1:]]
    assert len(events_first) == len(internal_first)

    public_payloads = [event.model_dump(mode="json") for event in events_first]
    leaky_first = [
        contract.Event.model_validate({**payload, "event_id": internal})
        for payload, internal in zip(public_payloads, internal_first, strict=True)
    ]
    leaky_second = [
        contract.Event.model_validate({**payload, "event_id": internal})
        for payload, internal in zip(public_payloads, internal_second, strict=True)
    ]
    # Both projections pass the published Event model (no error answer) and differ.
    assert leaky_first != leaky_second
    assert [event.event_id for event in leaky_first] != [event.event_id for event in leaky_second]
    assert max(row["event_id"] for row in rows_first) != max(row["event_id"] for row in rows_second)


def _assert_hidden_time_control(
    rows_first: list[dict[str, Any]], rows_second: list[dict[str, Any]]
) -> None:
    """The pair has other TIMES for the same hidden events, so a hidden-time view differs.

    The hidden rows keep the same event ids and types; only the simulator's private
    time of each hidden event changes.  The public events keep their public numbers and
    their simulated times, while a view that read a hidden event time would differ.
    """

    hidden_first = _hidden(rows_first)
    hidden_second = _hidden(rows_second)
    assert len(hidden_first) == len(hidden_second) > 0
    assert [row["event_id"] for row in hidden_first] == [row["event_id"] for row in hidden_second]
    assert [row["event_type"] for row in hidden_first] == [
        row["event_type"] for row in hidden_second
    ]
    times_first = [row["sim_ms"] for row in hidden_first]
    times_second = [row["sim_ms"] for row in hidden_second]
    assert times_first != times_second
    assert all(first != second for first, second in zip(times_first, times_second, strict=True))
    public_first = _public(rows_first)
    public_second = _public(rows_second)
    assert [row["event_id"] for row in public_first] == [row["event_id"] for row in public_second]
    assert [row["sim_ms"] for row in public_first] == [row["sim_ms"] for row in public_second]


# --------------------------------------------------------------------------------------
# Driving the pair through the real store
# --------------------------------------------------------------------------------------


async def _exercise_pair(
    urls: DatabaseUrls,
    client: httpx.Client,
    server: support.ApiServer,
    *,
    mode: str,
) -> None:
    first_vehicle, first_created = _create_pair_session(client)
    second_vehicle, second_created = _create_pair_session(client)
    pair = _Pair(
        first_id=first_created["id"],
        second_id=second_created["id"],
        first_vehicle_id=first_vehicle["id"],
        second_vehicle_id=second_vehicle["id"],
        first_code=first_created["synthetic_code"],
        second_code=second_created["synthetic_code"],
    )
    await _suppress_telemetry(urls, (pair.first_id, pair.second_id))
    epoch = await _current_epoch(urls)
    pool = ApplicationPool(urls.raw_env()["OTA_DATABASE_URL"])
    try:
        if mode == "number":
            # Two private events before the start: same reports, a different hidden
            # count and internal numbers two ahead for every public event to come.
            async with pool.begin() as connection:
                await append_event(
                    connection,
                    UUID(pair.second_id),
                    OwnerChangedPayload(owner_epoch=epoch + 1, previous_epoch=epoch),
                    visibility="PRIVATE",
                    sim_ms=0,
                )
                await append_event(
                    connection,
                    UUID(pair.second_id),
                    OwnerChangedPayload(owner_epoch=epoch + 2, previous_epoch=epoch + 1),
                    visibility="PRIVATE",
                    sim_ms=0,
                )
        started_first = await start_session_transaction(
            pool, session_id=UUID(pair.first_id), owner_epoch=epoch
        )
        started_second = await start_session_transaction(
            pool, session_id=UUID(pair.second_id), owner_epoch=epoch
        )
        runtime_first = started_first.runtime
        runtime_second = started_second.runtime
        assert runtime_first is not None and runtime_second is not None

        async def tick_to(target_sim_ms: int) -> None:
            while runtime_first.runner.sim_ms < target_sim_ms:
                assert runtime_first.runner.sim_ms == runtime_second.runner.sim_ms
                written_first = await commit_next_tick(pool, runtime_first)
                written_second = await commit_next_tick(pool, runtime_second)
                assert written_first.finished == written_second.finished
                if written_first.finished:
                    raise AssertionError(
                        f"the pair ended at {runtime_first.runner.sim_ms} ms before "
                        f"the {target_sim_ms} ms checkpoint"
                    )
            assert runtime_first.runner.sim_ms == runtime_second.runner.sim_ms == target_sim_ms

        async def checkpoint(label: str, *, ended: bool = False) -> None:
            if mode == "times":
                await _retime_hidden_events(urls, pair.second_id)
            rows_first = await _raw_events(urls, pair.first_id)
            rows_second = await _raw_events(urls, pair.second_id)
            _assert_views_match(
                client,
                server,
                pair,
                expected_sim_ms=runtime_first.runner.sim_ms,
                label=label,
                ended=ended,
            )
            if mode == "number":
                events_first = _all_events(client, pair.first_id)
                _assert_hidden_number_control(rows_first, rows_second, events_first)
            else:
                _assert_hidden_time_control(rows_first, rows_second)

        await tick_to(EARLY_CHECKPOINT_MS)
        await checkpoint("running at 100 s, reports flowing")

        await tick_to(SILENCE_CHECKPOINT_MS)
        await checkpoint("running at 350 s, in the silent period and before commands")

        # Commands during the silence: pause, change the speed, resume.  Every command
        # is issued to both sessions at the same simulated second.
        for session_id in (pair.first_id, pair.second_id):
            paused = await pause_session_transaction(
                pool, session_id=UUID(session_id), owner_epoch=epoch
            )
            assert paused.changed is True
        await checkpoint("operator paused at 350 s, in the silent period")

        for session_id in (pair.first_id, pair.second_id):
            changed = await set_speed_transaction(
                pool, session_id=UUID(session_id), owner_epoch=epoch, speed=60
            )
            assert changed.changed is True
        for session_id in (pair.first_id, pair.second_id):
            resumed = await resume_session_transaction(
                pool, session_id=UUID(session_id), owner_epoch=epoch
            )
            assert resumed.state.value == "RUNNING"
        reloaded_first = await load_runtime(pool, UUID(pair.first_id), expected_epoch=epoch)
        reloaded_second = await load_runtime(pool, UUID(pair.second_id), expected_epoch=epoch)
        runtime_first = reloaded_first.runtime
        runtime_second = reloaded_second.runtime
        assert runtime_first is not None and runtime_second is not None
        assert runtime_first.runner.sim_ms == runtime_second.runner.sim_ms == SILENCE_CHECKPOINT_MS

        await checkpoint("running at 350 s, after the silent-period commands")
        await tick_to(AFTER_COMMANDS_CHECKPOINT_MS)
        await checkpoint("running at 360 s, after the silent-period commands")

        while True:
            assert runtime_first.runner.sim_ms == runtime_second.runner.sim_ms
            written_first = await commit_next_tick(pool, runtime_first)
            written_second = await commit_next_tick(pool, runtime_second)
            assert written_first.finished == written_second.finished
            if written_first.finished:
                break
        await checkpoint("ended after the silent-period commands", ended=True)

        # Evidence that the commands really fell into the silence: no telemetry report
        # ever follows them, and the three command events are public and numbered.
        final_events = _all_events(client, pair.first_id)
        last_report = max(
            event.sim_ms for event in final_events if event.event_type == "TELEMETRY_RECEIVED"
        )
        command_types = [
            event.event_type
            for event in final_events
            if event.sim_ms == SILENCE_CHECKPOINT_MS
            and event.event_type in {"SESSION_PAUSED", "SPEED_CHANGED", "SESSION_RESUMED"}
        ]
        assert command_types == ["SESSION_PAUSED", "SPEED_CHANGED", "SESSION_RESUMED"]
        assert last_report < SILENCE_CHECKPOINT_MS
        assert SILENCE_CHECKPOINT_MS - last_report >= 5_000
    finally:
        await pool.dispose()


def test_paired_histories_with_different_hidden_event_counts_answer_alike(
    equivalence_environment: tuple[DatabaseUrls, httpx.Client, support.ApiServer],
) -> None:
    urls, client, server = equivalence_environment
    _run(_exercise_pair(urls, client, server, mode="number"))


def test_paired_histories_with_different_hidden_event_times_answer_alike(
    equivalence_environment: tuple[DatabaseUrls, httpx.Client, support.ApiServer],
) -> None:
    urls, client, server = equivalence_environment
    _run(_exercise_pair(urls, client, server, mode="times"))
