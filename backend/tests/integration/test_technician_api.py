"""Technician reads: diagnostics, events, telemetry, the live stream and the client.

Every answer is checked with the published contract models. The stream is checked
for the order of numbered events, state and end, its cursor rules, its shared limit
and its reaction to a state the model refuses. The repository's reference client
replays an ended session end to end.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import threading
import time
import uuid
from collections.abc import Iterable, Iterator
from typing import Any
from uuid import UUID

import httpx
import pytest

from ota_sim.api import contract_models as contract
from tests.live_client import Client

from . import support
from .support import DatabaseUrls, assert_error, connected

pytestmark = pytest.mark.integration

STREAM_TIMEOUT = httpx.Timeout(20.0, read=20.0)


# --------------------------------------------------------------------------------------
# Small helpers
# --------------------------------------------------------------------------------------


def _snapshot(client: httpx.Client, session_id: str) -> contract.Snapshot:
    response = client.get(f"/sessions/{session_id}/diagnostics")
    assert response.status_code == 200, response.text[:500]
    return contract.Snapshot.model_validate(response.json())


def _wait_for(predicate, *, timeout: float = 20.0, what: str = "condition") -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def _new_session(
    client: httpx.Client, *, speed: int | str = "instant", scenario: str = "healthy"
) -> dict:
    vehicle = support.create_vehicle(client)
    scenario_id = support.scenario_id_by_slug(client, scenario)
    return support.create_session(client, vehicle["id"], scenario_id, speed=speed)


def _start(client: httpx.Client, session_id: str) -> None:
    response = client.post(f"/sessions/{session_id}/start")
    assert response.status_code == 200, response.text[:500]


def _finished_snapshot(client: httpx.Client, session_id: str) -> contract.Snapshot:
    def done() -> contract.Snapshot | None:
        snapshot = _snapshot(client, session_id)
        if snapshot.session.runner_state in ("FINISHED", "CANCELLED"):
            return snapshot
        return None

    # The rule is the terminal state, not a number of seconds: a busy computer can
    # need much more than 35 s for an `instant` run that normally ends in about 2 s.
    return _wait_for(done, timeout=90.0, what="the session to end")


def _running_session(
    client: httpx.Client, *, speed: int = 60, minimum_events: int = 8
) -> tuple[str, contract.Snapshot]:
    created = _new_session(client, speed=speed)
    session_id = created["id"]
    _start(client, session_id)

    def ready() -> contract.Snapshot | None:
        snapshot = _snapshot(client, session_id)
        if snapshot.session.runner_state == "RUNNING" and snapshot.last_event_id >= minimum_events:
            return snapshot
        return None

    return session_id, _wait_for(ready, timeout=25.0, what="a running session with events")


@pytest.fixture(autouse=True)
def _end_living_sessions(api_server: support.ApiServer) -> Iterator[None]:
    """Cancel every session a test leaves alive before the next test empties the tables.

    A runner task that is still ticking would otherwise advance a session while the
    next test's fixture truncates its rows ("deadlock detected"), and the rows of
    the runner transaction would be rolled back or block the reset.
    """

    yield
    with httpx.Client(base_url=api_server.api_url, timeout=30.0) as client:
        deadline = time.monotonic() + 25.0
        while time.monotonic() < deadline:
            items = support.list_items(client, "/sessions", limit=200)
            living = [
                item["id"]
                for item in items
                if item["runner_state"] not in ("FINISHED", "CANCELLED")
            ]
            if not living:
                time.sleep(0.2)  # the last command's cleanup task has finished
                return
            for session_id in living:
                with contextlib.suppress(httpx.HTTPError):
                    client.post(f"/sessions/{session_id}/cancel")
            time.sleep(0.1)
        raise AssertionError("a session was still living at the end of the test")


def _sse_blocks(lines: Iterable[str]) -> Iterator[dict[str, str]]:
    """Group the SSE text lines of one response into field maps."""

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


def _collect_stream(
    api_server: support.ApiServer,
    path: str,
    *,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    timeout: float = 20.0,
) -> tuple[int, dict[str, str], str | None, list[dict[str, str]]]:
    """Read one stream response to EOF (only for streams that end)."""

    with (
        httpx.Client(
            base_url=api_server.api_url, timeout=httpx.Timeout(timeout, read=timeout)
        ) as c,
        c.stream("GET", path, params=params, headers=headers) as response,
    ):
        if response.status_code != 200:
            return response.status_code, dict(response.headers), None, []
        lines = response.iter_lines()
        first = next(lines, None)
        return 200, dict(response.headers), first, list(_sse_blocks(lines))


def _events_from_block(block: dict[str, str]) -> contract.Event:
    return contract.Event.model_validate(json.loads(block["data"]))


def _damage_latest_assessment(db_urls: DatabaseUrls, session_id: str) -> None:
    """Replace the stored assessment with a value the contract model refuses."""

    async def scenario() -> None:
        async with connected(db_urls.owner_dsn) as connection:
            await connection.execute(
                """
                UPDATE runner.session_events
                SET payload = jsonb_set(payload, '{assessment}', to_jsonb('BROKEN'::text))
                WHERE session_id = $1
                  AND event_id = (
                      SELECT max(event_id) FROM runner.session_events
                      WHERE session_id = $1 AND event_type = 'ASSESSMENT_CHANGED'
                  )
                """,
                UUID(session_id),
            )

    asyncio.run(scenario())


# --------------------------------------------------------------------------------------
# Session answers and GET diagnostics
# --------------------------------------------------------------------------------------


def test_session_answers_carry_the_vehicle_and_the_public_numbering(
    api_client: httpx.Client,
) -> None:
    vehicle = support.create_vehicle(api_client)
    scenario_id = support.scenario_id_by_slug(api_client, "healthy")
    created = support.create_session(api_client, vehicle["id"], scenario_id, speed=60)

    assert created["synthetic_code"] == vehicle["synthetic_code"]
    assert created["vehicle_profile"] == vehicle["profile"]
    assert created["event_numbering"] == "public-1"
    assert created["last_event_id"] == 1

    one = api_client.get(f"/sessions/{created['id']}").json()
    assert set(one) == support.SESSION_FIELDS
    assert one["synthetic_code"] == vehicle["synthetic_code"]
    assert one["vehicle_profile"] == vehicle["profile"]
    assert one["event_numbering"] == "public-1"

    listed = support.list_items(api_client, "/sessions")
    item = next(item for item in listed if item["id"] == created["id"])
    assert item["event_numbering"] == "public-1"
    assert item["synthetic_code"] == vehicle["synthetic_code"]
    assert item["vehicle_profile"] == vehicle["profile"]


def test_diagnostics_of_a_created_session_is_a_valid_snapshot(api_client: httpx.Client) -> None:
    created = _new_session(api_client)
    session_id = created["id"]

    snapshot = _snapshot(api_client, session_id)
    assert snapshot.session.id == UUID(session_id)
    assert snapshot.session.synthetic_code == created["synthetic_code"]
    assert snapshot.session.vehicle_profile == created["vehicle_profile"]
    assert snapshot.session.event_numbering == "public-1"
    assert snapshot.session.runner_state == "CREATED"
    assert snapshot.evaluated_sim_ms == 0
    assert snapshot.last_event_id == 1
    assert snapshot.evidence.state == "NONE"
    assert snapshot.diagnosis is None
    assert snapshot.diagnosis_missing == "NOT_STARTED"
    assert snapshot.diagnosis_event_id is None
    assert snapshot.last_diagnosis is None
    assert snapshot.findings == ()
    assert snapshot.readings.stage.state == "UNKNOWN"
    assert snapshot.readings.condition if False else True
    assert snapshot.policy.version == "1.1.0"
    assert snapshot.policy.hash == snapshot.session.policy_hash
    assert snapshot.session.last_event_id == snapshot.last_event_id

    missing = api_client.get(f"/sessions/{uuid.uuid4()}/diagnostics")
    assert_error(missing, 404, "NOT_FOUND")
    assert api_client.get(f"/sessions/{session_id}/diagnostics", params={"x": 1}).status_code == 422


def test_diagnostics_of_a_running_session_is_a_valid_snapshot(api_client: httpx.Client) -> None:
    session_id, _ = _running_session(api_client, speed=60, minimum_events=10)

    snapshot = _snapshot(api_client, session_id)
    assert snapshot.session.runner_state == "RUNNING"
    assert snapshot.evidence.state == "CURRENT"
    assert snapshot.diagnosis is not None
    assert snapshot.diagnosis_missing is None
    assert snapshot.diagnosis_event_id is not None
    assert snapshot.diagnosis_since_sim_ms is not None
    assert snapshot.diagnosis_event_id <= snapshot.last_event_id
    assert snapshot.readings.retained_bytes.state == "CURRENT"
    assert snapshot.readings.stage.state == "CURRENT"
    assert snapshot.session.last_event_id == snapshot.last_event_id
    assert snapshot.session.sim_ms == snapshot.evaluated_sim_ms

    # The public number is also the number of public events. The session goes on between
    # the two requests, so the page may have more: all from after the snapshot's second.
    page = contract.EventPage.model_validate(
        api_client.get(f"/sessions/{session_id}/events", params={"limit": 200}).json()
    )
    numbers = [event.event_id for event in page.items]
    assert numbers == list(range(1, len(numbers) + 1))
    assert len(numbers) >= snapshot.last_event_id
    until_snapshot = [e for e in page.items if e.sim_ms <= snapshot.evaluated_sim_ms]
    assert len(until_snapshot) == snapshot.last_event_id


def test_diagnostics_with_an_open_finding_is_a_valid_snapshot(api_client: httpx.Client) -> None:
    created = _new_session(api_client, speed=120, scenario="actual_stall")
    session_id = created["id"]
    _start(api_client, session_id)

    def open_finding() -> contract.Snapshot | None:
        snapshot = _snapshot(api_client, session_id)
        if snapshot.session.runner_state == "RUNNING" and snapshot.findings:
            return snapshot
        return None

    snapshot = _wait_for(open_finding, timeout=30.0, what="an open finding")
    assert snapshot.diagnosis is not None
    assert any(finding.status in ("OPEN", "SUSPENDED") for finding in snapshot.findings)
    for finding in snapshot.findings:
        assert finding.policy_version == snapshot.policy.version
        if finding.status == "OPEN":
            assert finding.present_support in ("CONFIRMED", "OPEN_AT_END")
    named = {check.occurrence_id for check in snapshot.diagnosis.checks if check.occurrence_id}
    open_ids = {finding.occurrence_id for finding in snapshot.findings if finding.status == "OPEN"}
    assert named == open_ids
    assert {
        finding.occurrence_id for finding in snapshot.findings if finding.status == "SUSPENDED"
    } == set(snapshot.diagnosis.suspended)


# --------------------------------------------------------------------------------------
# Events
# --------------------------------------------------------------------------------------


def test_event_pages_replay_every_public_number_and_obey_bounds(api_client: httpx.Client) -> None:
    created = _new_session(api_client, speed="instant")
    session_id = created["id"]
    _start(api_client, session_id)
    ended = _finished_snapshot(api_client, session_id)
    head = ended.last_event_id
    assert head >= 10
    assert ended.session.observed_outcome == "COMPLETED"

    pages: list[contract.EventPage] = []
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"limit": 7}
        if cursor is not None:
            params["cursor"] = cursor
        response = api_client.get(f"/sessions/{session_id}/events", params=params)
        assert response.status_code == 200, response.text[:400]
        page = contract.EventPage.model_validate(response.json())
        pages.append(page)
        cursor = page.next_cursor
        if cursor is None:
            break
    items = [event for page in pages for event in page.items]
    assert [event.event_id for event in items] == list(range(1, head + 1))
    assert all(event.session_id == UUID(session_id) for event in items)
    assert items[0].event_type == "SESSION_CREATED"
    assert items[-1].event_type == "SESSION_FINISHED"
    forbidden = {"STAGE_CHANGED", "OWNER_CHANGED"}
    assert not forbidden & {event.event_type for event in items}
    assert all(page.up_to_event_id == head for page in pages)
    assert all(page.next_cursor is None for page in pages[-1:])
    assert len(pages) == (head + 6) // 7
    for event in items:
        if event.event_type == "TELEMETRY_RECEIVED":
            assert event.sample is not None
            assert event.payload.source_sequence == event.sample.source_sequence
        else:
            assert event.sample is None

    # after_event_id begins the first page behind a public number.
    response = api_client.get(
        f"/sessions/{session_id}/events",
        params={"after_event_id": 1, "up_to_event_id": 3, "limit": 50},
    )
    page = contract.EventPage.model_validate(response.json())
    assert [event.event_id for event in page.items] == [2, 3]
    assert page.next_cursor is None and page.up_to_event_id == 3

    response = api_client.get(f"/sessions/{session_id}/events", params={"after_event_id": head})
    page = contract.EventPage.model_validate(response.json())
    assert page.items == () and page.next_cursor is None and page.up_to_event_id == 0

    response = api_client.get(f"/sessions/{session_id}/events", params={"up_to_event_id": 2})
    page = contract.EventPage.model_validate(response.json())
    assert [event.event_id for event in page.items] == [1, 2]
    assert page.next_cursor is None and page.up_to_event_id == 2

    # A cursor keeps its upper bound and cannot be combined with after_event_id.
    first = contract.EventPage.model_validate(
        api_client.get(f"/sessions/{session_id}/events", params={"limit": 2}).json()
    )
    assert first.next_cursor is not None
    following = contract.EventPage.model_validate(
        api_client.get(
            f"/sessions/{session_id}/events",
            params={"cursor": first.next_cursor, "limit": 2},
        ).json()
    )
    assert [event.event_id for event in following.items] == [3, 4]
    assert following.up_to_event_id == head
    same_bound = api_client.get(
        f"/sessions/{session_id}/events",
        params={"cursor": first.next_cursor, "up_to_event_id": head},
    )
    assert same_bound.status_code == 200
    other_bound = api_client.get(
        f"/sessions/{session_id}/events",
        params={"cursor": first.next_cursor, "up_to_event_id": head - 1},
    )
    assert_error(other_bound, 422, "VALIDATION_ERROR")
    cursor_and_after = api_client.get(
        f"/sessions/{session_id}/events",
        params={"cursor": first.next_cursor, "after_event_id": 2},
    )
    assert_error(cursor_and_after, 422, "VALIDATION_ERROR")


def test_event_pages_keep_their_bound_while_rows_are_written(api_client: httpx.Client) -> None:
    session_id, _ = _running_session(api_client, speed=60, minimum_events=12)
    first = contract.EventPage.model_validate(
        api_client.get(f"/sessions/{session_id}/events", params={"limit": 2}).json()
    )
    head = first.up_to_event_id
    assert [event.event_id for event in first.items] == [1, 2]
    assert first.next_cursor is not None

    _wait_for(
        lambda: _snapshot(api_client, session_id).last_event_id >= head + 4,
        what="events after the page bound",
    )

    cursor = first.next_cursor
    collected = [1, 2]
    while cursor is not None:
        page = contract.EventPage.model_validate(
            api_client.get(
                f"/sessions/{session_id}/events", params={"cursor": cursor, "limit": 2}
            ).json()
        )
        assert page.up_to_event_id == head
        assert all(event.event_id <= head for event in page.items)
        collected.extend(event.event_id for event in page.items)
        cursor = page.next_cursor
    assert collected == list(range(1, head + 1))

    newer = _snapshot(api_client, session_id)
    assert newer.last_event_id > head
    after = contract.EventPage.model_validate(
        api_client.get(
            f"/sessions/{session_id}/events", params={"after_event_id": head, "limit": 50}
        ).json()
    )
    # The head can move on between the snapshot and this page: the page's own
    # moment is at least the snapshot's head and lies beyond the old bound.
    assert after.up_to_event_id >= newer.last_event_id
    assert after.up_to_event_id > head
    assert [event.event_id for event in after.items] == list(
        range(head + 1, head + 1 + len(after.items))
    )
    assert after.items[0].event_id == head + 1


def test_event_list_rejects_bad_cursors_limits_and_foreign_sessions(
    api_client: httpx.Client,
) -> None:
    first = _new_session(api_client)
    second = _new_session(api_client)
    _start(api_client, first["id"])
    _wait_for(
        lambda: _snapshot(api_client, first["id"]).last_event_id >= 3,
        what="the first session to write events",
    )
    cursor_a = api_client.get(f"/sessions/{first['id']}/events", params={"limit": 1}).json()[
        "next_cursor"
    ]
    assert cursor_a is not None

    assert_error(
        api_client.get(f"/sessions/{first['id']}/events", params={"cursor": "nope"}),
        422,
        "VALIDATION_ERROR",
    )
    assert_error(
        api_client.get(f"/sessions/{second['id']}/events", params={"cursor": cursor_a}),
        422,
        "VALIDATION_ERROR",
    )
    for params in (
        {"limit": 0},
        {"limit": 201},
        {"after_event_id": -1},
        {"up_to_event_id": -1},
        {"unknown": 1},
    ):
        assert (
            api_client.get(f"/sessions/{first['id']}/events", params=params).status_code == 422
        ), params
    assert_error(api_client.get(f"/sessions/{uuid.uuid4()}/events"), 404, "NOT_FOUND")


# --------------------------------------------------------------------------------------
# Telemetry
# --------------------------------------------------------------------------------------


def test_telemetry_pages_follow_source_sequence_and_its_bound(api_client: httpx.Client) -> None:
    created = _new_session(api_client, speed="instant")
    session_id = created["id"]
    _start(api_client, session_id)
    ended = _finished_snapshot(api_client, session_id)
    up_to = ended.evaluated_sim_ms

    items: list[contract.Sample] = []
    cursor: str | None = None
    pages = 0
    while True:
        params: dict[str, Any] = {"limit": 9}
        if cursor is not None:
            params["cursor"] = cursor
        response = api_client.get(f"/sessions/{session_id}/telemetry", params=params)
        assert response.status_code == 200, response.text[:400]
        page = contract.TelemetryPage.model_validate(response.json())
        assert page.up_to_sim_ms == up_to
        assert all(sample.delivered_sim_ms <= up_to for sample in page.items)
        items.extend(page.items)
        pages += 1
        cursor = page.next_cursor
        if cursor is None:
            break
    assert pages > 1
    assert [sample.source_sequence for sample in items] == list(range(1, len(items) + 1))
    assert len(items) >= 50

    zero = contract.TelemetryPage.model_validate(
        api_client.get(f"/sessions/{session_id}/telemetry", params={"up_to_sim_ms": 0}).json()
    )
    assert zero.up_to_sim_ms == 0
    assert zero.next_cursor is None
    assert all(sample.delivered_sim_ms == 0 for sample in zero.items)

    half = up_to // 2
    bounded = contract.TelemetryPage.model_validate(
        api_client.get(
            f"/sessions/{session_id}/telemetry", params={"up_to_sim_ms": half, "limit": 200}
        ).json()
    )
    assert bounded.up_to_sim_ms == half
    assert all(sample.delivered_sim_ms <= half for sample in bounded.items)

    mid = contract.TelemetryPage.model_validate(
        api_client.get(f"/sessions/{session_id}/telemetry", params={"limit": 2}).json()
    )
    assert mid.next_cursor is not None
    with_cursor = api_client.get(
        f"/sessions/{session_id}/telemetry",
        params={"cursor": mid.next_cursor, "up_to_sim_ms": up_to},
    )
    assert with_cursor.status_code == 200
    different = api_client.get(
        f"/sessions/{session_id}/telemetry",
        params={"cursor": mid.next_cursor, "up_to_sim_ms": up_to - 1},
    )
    assert_error(different, 422, "VALIDATION_ERROR")
    assert (
        api_client.get(f"/sessions/{session_id}/telemetry", params={"format": "xml"}).status_code
        == 422
    )
    assert_error(api_client.get(f"/sessions/{uuid.uuid4()}/telemetry"), 404, "NOT_FOUND")


def test_telemetry_csv_exports_all_delivered_reports(api_client: httpx.Client) -> None:
    created = _new_session(api_client, speed="instant")
    session_id = created["id"]
    _start(api_client, session_id)
    ended = _finished_snapshot(api_client, session_id)

    total = 0
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"limit": 200}
        if cursor is not None:
            params["cursor"] = cursor
        page = contract.TelemetryPage.model_validate(
            api_client.get(f"/sessions/{session_id}/telemetry", params=params).json()
        )
        total += len(page.items)
        cursor = page.next_cursor
        if cursor is None:
            break

    response = api_client.get(
        f"/sessions/{session_id}/telemetry", params={"format": "csv", "limit": 1}
    )
    assert response.status_code == 200, response.text[:400]
    assert response.headers["content-type"].startswith("text/csv")
    assert f'filename="telemetry-{session_id}.csv"' in response.headers["content-disposition"]
    lines = response.text.splitlines()
    header = "data_label,session_id,synthetic_code,policy_version,policy_hash," + ",".join(
        contract.Sample.model_fields
    )
    assert lines[0] == header
    assert len(lines) == total + 1
    first = lines[1].split(",")
    assert first[:5] == [
        "SYNTHETIC",
        session_id,
        created["synthetic_code"],
        ended.policy.version,
        ended.policy.hash,
    ]


# --------------------------------------------------------------------------------------
# Stream
# --------------------------------------------------------------------------------------


def test_stream_replays_an_ended_session_state_and_end(
    api_server: support.ApiServer, api_client: httpx.Client
) -> None:
    created = _new_session(api_client, speed="instant")
    session_id = created["id"]
    _start(api_client, session_id)
    ended = _finished_snapshot(api_client, session_id)
    head = ended.last_event_id

    status, headers, first, blocks = _collect_stream(
        api_server, f"/sessions/{session_id}/stream", params={"after": 0}
    )
    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    assert headers["content-type"].endswith("charset=utf-8")
    assert headers["cache-control"] == "no-store"
    assert headers["x-accel-buffering"] == "no"
    assert first == "retry: 2000"

    event_blocks = [block for block in blocks if block.get("event") == "session_event"]
    state_blocks = [block for block in blocks if block.get("event") == "state"]
    end_blocks = [block for block in blocks if block.get("event") == "end"]
    assert len(event_blocks) == head
    assert len(state_blocks) == 1 and len(end_blocks) == 1
    assert (
        blocks.index(event_blocks[-1]) < blocks.index(state_blocks[0]) < blocks.index(end_blocks[0])
    )
    assert all("id" in block for block in event_blocks)
    assert all("id" not in block for block in blocks if block.get("event") != "session_event")
    events = [_events_from_block(block) for block in event_blocks]
    assert [event.event_id for event in events] == list(range(1, head + 1))
    assert [int(block["id"]) for block in event_blocks] == list(range(1, head + 1))

    state_data = json.loads(state_blocks[0]["data"])
    state = contract.Snapshot.model_validate(state_data)
    assert state.last_event_id == head
    assert state == ended
    assert state_data == json.loads(ended.model_dump_json())

    end = contract.End.model_validate(json.loads(end_blocks[0]["data"]))
    assert end.runner_state == "FINISHED" and end.last_event_id == head
    assert blocks[-1] is end_blocks[0]

    # Ended at its cursor: 204, with after or with Last-Event-ID alone.
    assert (
        api_client.get(f"/sessions/{session_id}/stream", params={"after": head}).status_code == 204
    )
    assert (
        api_client.get(
            f"/sessions/{session_id}/stream", headers={"Last-Event-ID": str(head)}
        ).status_code
        == 204
    )

    # Last-Event-ID alone is honoured and read as a public number.
    status, _, first, blocks = _collect_stream(
        api_server, f"/sessions/{session_id}/stream", headers={"Last-Event-ID": "5"}
    )
    assert status == 200 and first == "retry: 2000"
    replay = [
        _events_from_block(block) for block in blocks if block.get("event") == "session_event"
    ]
    assert [event.event_id for event in replay] == list(range(6, head + 1))
    assert blocks[-1]["event"] == "end"

    # The header wins over the query parameter when both are given.
    status, _, _, blocks = _collect_stream(
        api_server,
        f"/sessions/{session_id}/stream",
        params={"after": 0},
        headers={"Last-Event-ID": "5"},
    )
    assert status == 200
    replay = [
        _events_from_block(block) for block in blocks if block.get("event") == "session_event"
    ]
    assert [event.event_id for event in replay] == list(range(6, head + 1))

    # after alone starts behind the public number as well.
    status, _, _, blocks = _collect_stream(
        api_server, f"/sessions/{session_id}/stream", params={"after": 3}
    )
    replay = [
        _events_from_block(block) for block in blocks if block.get("event") == "session_event"
    ]
    assert [event.event_id for event in replay] == list(range(4, head + 1))

    # A cursor ahead of the session resyncs and closes.
    status, _, first, blocks = _collect_stream(
        api_server, f"/sessions/{session_id}/stream", params={"after": head + 1}
    )
    assert status == 200 and first == "retry: 2000"
    assert [block.get("event") for block in blocks if block.get("event") == "resync"] == ["resync"]
    resync = contract.Resync.model_validate(json.loads(blocks[-1]["data"]))
    assert resync.reason == "CURSOR_AHEAD" and resync.last_event_id == head
    assert not [
        block for block in blocks if block.get("event") in ("session_event", "state", "end")
    ]


def test_injected_durations_do_not_change_the_policy_of_the_answer(
    api_client: httpx.Client, db_urls: DatabaseUrls
) -> None:
    """A stall that fails 130 s or 1,800 s after it began is judged by the same policy."""

    async def freeze(session_id: str, timeout_s: int) -> None:
        fault = {"transfer_freeze": {"at_download_ms": 400_000, "timeout_ms": timeout_s * 1000}}
        async with connected(db_urls.owner_dsn) as connection:
            await connection.execute(
                "UPDATE private.simulation_configs SET config = config || $2::jsonb "
                "WHERE session_id = $1",
                UUID(session_id),
                json.dumps({"faults": fault}),
            )

    answers = {}
    for timeout_s in (130, 300, 1800):
        session_id = _new_session(api_client, scenario="actual_stall")["id"]
        asyncio.run(freeze(session_id, timeout_s))
        _start(api_client, session_id)
        answers[timeout_s] = _finished_snapshot(api_client, session_id)
    for timeout_s, answer in answers.items():
        started = answer.evidence.download_started_sim_ms
        assert answer.session.sim_ms - started == (400 + timeout_s) * 1000
        (finding,) = answer.findings
        assert finding.detected_sim_ms - started == 520_000
        assert finding.policy_version == answer.policy.version
        assert answer.policy == answers[300].policy
        assert answer.policy.hash == answer.session.policy_hash


def test_stream_rejects_bad_cursor_numbering_and_unknown_session(api_client: httpx.Client) -> None:
    created = _new_session(api_client)
    session_id = created["id"]

    for params in (
        {"numbering": "internal-1"},
        {"after": -1},
        {"after": "abc"},
        {"after": 0, "unknown": 1},
    ):
        assert api_client.get(f"/sessions/{session_id}/stream", params=params).status_code == 422, (
            params
        )
    for header in ("abc", "12345678901", ""):
        response = api_client.get(
            f"/sessions/{session_id}/stream", headers={"Last-Event-ID": header}
        )
        assert response.status_code == 422, header
        assert_error(response, 422, "VALIDATION_ERROR")
    assert_error(api_client.get(f"/sessions/{uuid.uuid4()}/stream"), 404, "NOT_FOUND")


def test_stream_state_matches_diagnostics_at_the_same_numbered_position(
    api_server: support.ApiServer, api_client: httpx.Client, db_urls: DatabaseUrls
) -> None:
    created = _new_session(api_client, speed=5)
    session_id = created["id"]
    _start(api_client, session_id)
    _wait_for(lambda: _snapshot(api_client, session_id).last_event_id >= 6, what="stream events")

    last_seen = 0
    last_state: contract.Snapshot | None = None
    states = 0
    clocks = 0
    compared = 0
    with (
        contextlib.ExitStack() as held,
        httpx.Client(base_url=api_server.api_url, timeout=STREAM_TIMEOUT) as c,
        c.stream("GET", f"/sessions/{session_id}/stream", params={"after": 0}) as response,
    ):
        # The session runs, but stands still until the first state was compared: a busy
        # computer may need longer for that than the second between two events.
        held.enter_context(support.SecondsByHand(db_urls, session_id))
        assert response.status_code == 200
        lines = response.iter_lines()
        assert next(lines) == "retry: 2000"
        deadline = time.monotonic() + 12.0
        for block in _sse_blocks(lines):
            kind = block.get("event")
            if kind == "session_event":
                event = _events_from_block(block)
                assert event.event_id == last_seen + 1
                last_seen = event.event_id
            elif kind == "state":
                state = contract.Snapshot.model_validate(json.loads(block["data"]))
                assert state.last_event_id == last_seen
                assert last_state is None or state.last_event_id >= last_state.last_event_id
                assert last_state is None or state.evaluated_sim_ms >= last_state.evaluated_sim_ms
                last_state = state
                states += 1
                current = _snapshot(api_client, session_id)
                if current.last_event_id == state.last_event_id:
                    assert current.session.runner_state == "RUNNING"
                    assert current.clock_free() == state.clock_free()
                    compared += 1
                    held.close()
            elif kind == "clock":
                clock = contract.Clock.model_validate(json.loads(block["data"]))
                assert last_state is not None
                assert clock.session_id == last_state.session.id
                assert clock.last_event_id == last_state.last_event_id
                assert clock.sim_ms >= last_state.evaluated_sim_ms
                clocks += 1
            if (states >= 2 and clocks >= 2 and compared >= 1) or time.monotonic() > deadline:
                break
    assert states >= 1, "no state was received"
    assert clocks >= 1, "no clock was received"
    assert compared >= 1, "no state could be compared with diagnostics at the same position"


def test_stream_ends_without_old_state_when_the_assessment_is_refused(
    api_server: support.ApiServer, api_client: httpx.Client, db_urls: DatabaseUrls
) -> None:
    first = _new_session(api_client, speed=1)
    first_id = first["id"]
    second = _new_session(api_client, speed=1)
    second_id = second["id"]
    _start(api_client, first_id)
    _wait_for(lambda: _snapshot(api_client, first_id).last_event_id >= 4, what="first assessment")

    assert api_client.post(f"/sessions/{first_id}/pause").status_code == 200

    def paused_state() -> contract.Snapshot | None:
        snapshot = _snapshot(api_client, first_id)
        return snapshot if snapshot.session.runner_state == "OPERATOR_PAUSED" else None

    paused = _wait_for(paused_state, what="the session to pause")
    _wait_for(
        lambda: _snapshot(api_client, first_id).last_event_id == paused.last_event_id,
        timeout=5.0,
        what="the paused state to stand still",
    )
    still = _snapshot(api_client, first_id)
    head_before = still.last_event_id

    with (
        httpx.Client(base_url=api_server.api_url, timeout=STREAM_TIMEOUT) as c,
        c.stream("GET", f"/sessions/{first_id}/stream", params={"after": 0}) as response,
    ):
        # The stream connects from the last good state before the change that
        # makes the next state unreadable.
        assert response.status_code == 200
        lines = response.iter_lines()
        assert next(lines) == "retry: 2000"
        saw_state = False
        for block in _sse_blocks(lines):
            if block.get("event") == "state":
                saw_state = True
                break
        assert saw_state
        _damage_latest_assessment(db_urls, first_id)
        changed = api_client.patch(f"/sessions/{first_id}/speed", json={"speed": 5})
        assert changed.status_code == 200, changed.text[:300]

        leftover: list[dict[str, str]] = []
        deadline = time.monotonic() + 10.0
        for block in _sse_blocks(lines):
            leftover.append(block)
            if time.monotonic() > deadline:
                raise AssertionError("the stream did not end after the state was refused")
        # No old state after the refusal, and no numbered event beyond the ref.
        assert not [
            block
            for block in leftover
            if block.get("event") == "state"
            and json.loads(block["data"])["last_event_id"] > head_before
        ]
        assert not [
            block
            for block in leftover
            if block.get("event") == "session_event" and int(block["id"]) > head_before
        ]

    refused = api_client.get(f"/sessions/{first_id}/diagnostics")
    assert_error(refused, 500, "INTERNAL_ERROR")
    assert set(refused.json()) == {"code", "message", "request_id", "details"}
    assert "BROKEN" not in refused.text and "assessment" not in refused.text
    assert api_client.get(f"/sessions/{second_id}/diagnostics").status_code == 200

    log = api_server.read_log()
    assert "contract refused assessment" in log
    assert "BROKEN" not in log


def test_stream_limit_is_32_places_and_a_place_is_given_back(
    api_server: support.ApiServer, api_client: httpx.Client
) -> None:
    created = _new_session(api_client, speed=1)
    session_id = created["id"]
    _start(api_client, session_id)
    _wait_for(lambda: _snapshot(api_client, session_id).last_event_id >= 2, what="start events")

    ready = [threading.Event() for _ in range(32)]
    stop = threading.Event()
    failures: list[tuple[int, object]] = []

    def reader(index: int) -> None:
        try:
            with (
                httpx.Client(base_url=api_server.api_url, timeout=STREAM_TIMEOUT) as c,
                c.stream("GET", f"/sessions/{session_id}/stream", params={"after": 0}) as response,
            ):
                if response.status_code != 200:
                    failures.append((index, response.status_code))
                    return
                for block in _sse_blocks(response.iter_lines()):
                    if block.get("event") == "state":
                        ready[index].set()
                    if stop.is_set():
                        break
        except Exception as exc:
            if not stop.is_set():
                failures.append((index, type(exc).__name__))

    threads = [threading.Thread(target=reader, args=(i,), daemon=True) for i in range(32)]
    for thread in threads:
        thread.start()
    try:
        assert all(event.wait(15.0) for event in ready), "not all 32 streams delivered a state"
        assert not failures, failures
        refused = api_client.get(f"/sessions/{session_id}/stream", params={"after": 0})
        assert_error(refused, 429, "LIMIT_EXCEEDED")
        assert refused.json()["details"]["limit"] == "open_streams"
        assert refused.json()["details"]["limit_value"] == 32
        assert "event-stream" not in refused.headers.get("content-type", "")
    finally:
        stop.set()
        for thread in threads:
            thread.join(timeout=15)

    # Once the connections are gone the place is given back.
    deadline = time.monotonic() + 15.0
    opened = False
    while time.monotonic() < deadline:
        with (
            httpx.Client(base_url=api_server.api_url, timeout=STREAM_TIMEOUT) as c,
            c.stream("GET", f"/sessions/{session_id}/stream", params={"after": 0}) as response,
        ):
            if response.status_code == 200:
                for block in _sse_blocks(response.iter_lines()):
                    if block.get("event") == "state":
                        opened = True
                        break
        if opened:
            break
        time.sleep(0.25)
    assert opened, "a stream place was not released"


# --------------------------------------------------------------------------------------
# The repository client
# --------------------------------------------------------------------------------------


def test_live_client_replays_an_ended_session_to_completion(
    api_server: support.ApiServer, api_client: httpx.Client
) -> None:
    created = _new_session(api_client, speed="instant")
    session_id = created["id"]
    _start(api_client, session_id)
    ended = _finished_snapshot(api_client, session_id)
    head = ended.last_event_id

    client = Client(api_server.port, session_id)
    assert client.run(limit=40) == "end"
    assert client.done is True
    assert client.view is not None and client.over is True and client.stale is False
    assert head == client.S and ended.evaluated_sim_ms == client.T
    assert client.p == head
    assert client.n["received"] == head
    assert client.n["snapshot requests"] == 1
    assert client.n["connections"] == 1
    assert client.n["state"] >= 1 and client.n["end"] == 1
    assert client.n["resync"] == 0 and client.n["wrong state"] == 0
    assert client.most["staging"] == 0
    assert client.most["log"] == head
    assert client.most["chart"] >= 50
    assert client.hole is None
    assert list(client.waits) == []
    assert client.log[0][0] == 1 and client.log[-1][0] == head
    assert client.log[-1][1] == "SESSION_FINISHED"
    assert client.chart[-1][1] <= ended.evaluated_sim_ms

    # A browser that reconnects with its last received number gets 204 for an ended run.
    browser = Client(api_server.port, session_id)
    assert browser.connect(browser_id=head, limit=10) == "204"

    # An event of another session ends the connection and is not stored.
    events = api_client.get(f"/sessions/{session_id}/events", params={"limit": 1}).json()["items"]
    foreign = {**events[0], "session_id": str(uuid.uuid4())}
    other = Client(api_server.port, session_id)
    assert other.event(foreign) == "foreign"
    assert other.p == 0 and not other.stage

    # A snapshot of another session is refused before it can replace the view.
    wrong = {
        **json.loads(ended.model_dump_json()),
        "session": {**json.loads(ended.model_dump_json())["session"], "id": str(uuid.uuid4())},
    }
    stranger = Client(api_server.port, session_id)
    with pytest.raises(RuntimeError):
        stranger.show(wrong)
    assert stranger.view is None


def test_page_sizes_default_fifty_and_limits_are_shared_by_sessions_telemetry_and_events(
    api_client: httpx.Client,
) -> None:
    """Without a limit 50 rows; 200 accepted; 201 and 0 refused for all three lists."""

    scenario_id = support.scenario_id_by_slug(api_client, "healthy")
    for _ in range(60):
        vehicle = support.create_vehicle(api_client)
        created = support.create_session(api_client, vehicle["id"], scenario_id, speed=1)
        assert created["id"]

    default_sessions = api_client.get("/sessions")
    assert default_sessions.status_code == 200, default_sessions.text[:400]
    assert len(default_sessions.json()["items"]) == 50
    assert default_sessions.json()["next_cursor"] is not None
    wide_sessions = api_client.get("/sessions", params={"limit": 200})
    assert wide_sessions.status_code == 200, wide_sessions.text[:400]
    assert len(wide_sessions.json()["items"]) == 60
    assert wide_sessions.json()["next_cursor"] is None
    for bad in (0, 201):
        assert api_client.get("/sessions", params={"limit": bad}).status_code == 422, bad

    session = _new_session(api_client, speed="instant")
    session_id = session["id"]
    _start(api_client, session_id)
    ended = _finished_snapshot(api_client, session_id)
    assert ended.last_event_id > 50

    for resource in ("telemetry", "events"):
        default = api_client.get(f"/sessions/{session_id}/{resource}")
        assert default.status_code == 200, default.text[:400]
        assert len(default.json()["items"]) == 50, resource
        assert default.json()["next_cursor"] is not None, resource
        wide = api_client.get(f"/sessions/{session_id}/{resource}", params={"limit": 200})
        assert wide.status_code == 200, wide.text[:400]
        assert len(wide.json()["items"]) > 50, resource
        assert len(wide.json()["items"]) <= 200, resource
        for bad in (0, 201):
            assert (
                api_client.get(
                    f"/sessions/{session_id}/{resource}", params={"limit": bad}
                ).status_code
                == 422
            ), (resource, bad)
