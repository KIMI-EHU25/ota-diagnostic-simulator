"""comparison: comparison, the 50% bundle and barrier, report, HTML, CSV and ground truth.

The tests talk to a real uvicorn subprocess (``tests.integration.comparison_app:app`` is
the production application with the comparison routers mounted) and to the disposable
PostgreSQL from ``scripts/test-db.sh``. The server runs with a small stored-session
limit (12), a three-session live limit and an evaluator token, so the limit and
evaluator rules can be exercised with real sessions.
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import html as html_lib
import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import event as sqlalchemy_event

from ota_sim.api import comparison_routes, report_routes, telemetry_csv
from ota_sim.api import contract_models as contract
from ota_sim.persistence.pools import ApplicationPool, TechnicianPool
from ota_sim.persistence.settings import Settings, SettingsError, load_settings
from ota_sim.runner.limits import Limits
from ota_sim.runner.store import (
    commit_next_tick,
    load_runtime,
    resume_session_transaction,
    start_session_transaction,
)

from . import support

TOKEN = "evaluator-token-7f3a"
MAX_SESSIONS = 12
MAX_LIVE = 3
PRESETS = ("actual_stall", "stale_display", "missing_telemetry")
SAMPLE_FIELDS = list(contract.Sample.model_fields)
CSV_HEADER = [
    "data_label",
    "session_id",
    "synthetic_code",
    "policy_version",
    "policy_hash",
    *SAMPLE_FIELDS,
]


# ---------------------------------------------------------------------------
# A uvicorn subprocess with the comparison routes and the test limits
# ---------------------------------------------------------------------------


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_comparison_server(
    comparison_urls: support.DatabaseUrls, log_path: Path, *, port: int | None = None
) -> support.ApiServer:
    """Start the production app in a uvicorn subprocess with the test limits."""

    port = port or _free_port()
    server = support.ApiServer(urls=comparison_urls, port=port, log_path=log_path)
    env = support.manage_env(
        comparison_urls,
        {
            "OTA_EVALUATOR_TOKEN": TOKEN,
            "OTA_MAX_SESSIONS": str(MAX_SESSIONS),
            "OTA_MAX_LIVE_SESSIONS": str(MAX_LIVE),
        },
    )
    server.log_handle = log_path.open("a", encoding="utf-8")
    server.process = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-m",
            "uvicorn",
            "tests.integration.comparison_app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=support.REPO_ROOT,
        env=env,
        stdout=server.log_handle,
        stderr=subprocess.STDOUT,
    )
    deadline = time.monotonic() + 60.0
    last_error = ""
    while time.monotonic() < deadline:
        process = server.process
        if process is not None and process.poll() is not None:
            tail = server.read_log()[-3000:]
            server.stop()
            pytest.fail(f"the comparison API server exited early:\n{tail}", pytrace=False)
        try:
            live = httpx.get(server.api_url + "/health/live", timeout=2.0)
            if live.status_code == 200:
                ready = httpx.get(server.api_url + "/health/ready", timeout=5.0)
                if ready.status_code == 200:
                    return server
                last_error = f"ready={ready.status_code} {ready.text[:200]}"
            else:
                last_error = f"live={live.status_code}"
        except httpx.HTTPError as exc:
            last_error = type(exc).__name__
        time.sleep(0.1)
    tail = server.read_log()[-3000:]
    server.stop()
    pytest.fail(
        f"the comparison API server did not become ready ({last_error}):\n{tail}", pytrace=False
    )


@pytest.fixture(scope="session")
def comparison_urls(
    db_urls: support.DatabaseUrls, database_ready: support.DatabaseUrls
) -> Iterator[support.DatabaseUrls]:
    """A database of its own so no other module's API server can own its sessions."""

    database = support.derived_database_name(db_urls, "comparison_report")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        support.bootstrap_session_database(urls)
        yield urls
    finally:
        support.drop_database(db_urls, database)


@pytest.fixture(scope="module")
def rules_urls(
    db_urls: support.DatabaseUrls, database_ready: support.DatabaseUrls
) -> Iterator[support.DatabaseUrls]:
    """A separate database for in-process store tests; no API server owns it."""

    database = support.derived_database_name(db_urls, "comparison_rules")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        support.bootstrap_session_database(urls)
        yield urls
    finally:
        support.drop_database(db_urls, database)


@pytest.fixture(autouse=True)
def comparison_database(comparison_urls: support.DatabaseUrls) -> Iterator[support.DatabaseUrls]:
    support.reset_database(comparison_urls)
    yield comparison_urls


@pytest.fixture(scope="session")
def comparison_server(
    comparison_urls: support.DatabaseUrls,
    database_ready: support.DatabaseUrls,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[support.ApiServer]:
    log_path = tmp_path_factory.mktemp("comparison-api-server") / "server.log"
    server = _start_comparison_server(comparison_urls, log_path)
    yield server
    server.stop()


@pytest.fixture
def client(comparison_server: support.ApiServer) -> Iterator[httpx.Client]:
    with httpx.Client(base_url=comparison_server.api_url, timeout=40.0) as http:
        yield http


# ---------------------------------------------------------------------------
# Small API and database helpers
# ---------------------------------------------------------------------------


def _scenarios(client: httpx.Client) -> dict[str, str]:
    response = client.get("/scenarios", params={"limit": 200})
    assert response.status_code == 200, response.text
    return {item["slug"]: str(item["id"]) for item in response.json()["items"]}


def _seeded_vehicle(client: httpx.Client) -> dict[str, Any]:
    return support.seeded_vehicle(client)


def _new_session(
    client: httpx.Client,
    *,
    scenario: str = "healthy",
    speed: int | str = 60,
    seed: int = 1,
    vehicle_id: str | None = None,
    target_version: str = "SYN-1.5.0",
) -> dict[str, Any]:
    vehicle_id = vehicle_id or _seeded_vehicle(client)["id"]
    response = client.post(
        "/sessions",
        json={
            "vehicle_id": vehicle_id,
            "scenario_id": _scenarios(client)[scenario],
            "target_version": target_version,
            "seed": seed,
            "speed": speed,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()


def _get_session(client: httpx.Client, session_id: str) -> dict[str, Any]:
    response = client.get(f"/sessions/{session_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _wait_for(
    client: httpx.Client,
    session_id: str,
    predicate: Callable[[dict[str, Any]], bool],
    *,
    timeout: float = 60.0,
    what: str = "the session",
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] | None = None
    while time.monotonic() < deadline:
        last = _get_session(client, session_id)
        if predicate(last):
            return last
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}; last state: {last}")


def _wait_until(
    predicate: Callable[[], Any], *, timeout: float = 60.0, what: str = "the condition"
) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


def _start(client: httpx.Client, session_id: str) -> dict[str, Any]:
    response = client.post(f"/sessions/{session_id}/start")
    assert response.status_code == 200, response.text
    return response.json()


def _cancel(client: httpx.Client, session_id: str) -> None:
    """End a session that a test left running so the next reset cannot race a tick."""

    response = client.post(f"/sessions/{session_id}/cancel")
    assert response.status_code in (200, 409), response.text
    _wait_for(
        client,
        session_id,
        lambda s: s["runner_state"] in ("CANCELLED", "FINISHED"),
        timeout=20,
        what="the session to stop",
    )
    time.sleep(0.15)


def _all_events(client: httpx.Client, session_id: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"limit": 200}
        if cursor is not None:
            params["cursor"] = cursor
        response = client.get(f"/sessions/{session_id}/events", params=params)
        assert response.status_code == 200, response.text
        body = response.json()
        items.extend(body["items"])
        cursor = body["next_cursor"]
        if cursor is None:
            return items


def _digest(content: dict[str, Any]) -> str:
    canonical = json.dumps(
        content, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _error(response: httpx.Response, status: int, code: str) -> dict[str, Any]:
    assert response.status_code == status, response.text[:500]
    assert response.headers["content-type"].startswith("application/json"), response.headers
    body = response.json()
    assert set(body) == {"code", "message", "request_id", "details"}, body
    assert body["code"] == code, body
    assert body["request_id"] == response.headers["x-request-id"]
    return body


async def _fetch(dsn: str, sql: str, *args: Any) -> list[dict[str, Any]]:
    async with support.connected(dsn) as conn:
        rows = await conn.fetch(sql, *args)
        return [dict(row) for row in rows]


def _db(dsn: str, sql: str, *args: Any) -> list[dict[str, Any]]:
    return asyncio.run(_fetch(dsn, sql, *args))


def _counts(urls: support.DatabaseUrls) -> dict[str, int]:
    async def scenario() -> dict[str, int]:
        async with support.connected(urls.owner_dsn) as owner:
            return {
                name: int(await owner.fetchval(f"SELECT count(*) FROM {table}"))
                for name, table in (
                    ("sessions", "runner.update_sessions"),
                    ("comparisons", "runner.comparisons"),
                    ("vehicles", "observed.vehicles"),
                )
            }

    return asyncio.run(scenario())


def _stored_report_rows(
    urls: support.DatabaseUrls, session_id: str, cutoff: int
) -> list[dict[str, Any]]:
    """The verification query, written here independently of the route's SQL."""

    rows = _db(
        urls.technician_dsn,
        "SELECT event_id, event_type, sim_ms, recorded_at, "
        "payload->>'occurrence_id' AS occurrence_id, "
        "payload->>'reported_stage' AS reported_stage, "
        "payload->>'reason' AS pause_reason, "
        "payload->>'assessment' AS assessment, "
        "payload->>'code' AS code, "
        "CASE WHEN event_type = 'ASSESSMENT_CHANGED' THEN payload END AS assessment_payload "
        "FROM technician.session_events "
        "WHERE session_id = $1 AND event_id <= $2 ORDER BY event_id",
        UUID(session_id),
        cutoff,
    )
    for row in rows:
        if isinstance(row["assessment_payload"], str):
            row["assessment_payload"] = json.loads(row["assessment_payload"])
    return rows


def _bundle_rows(urls: support.DatabaseUrls, comparison_id: str) -> list[dict[str, Any]]:
    return _db(
        urls.owner_dsn,
        "SELECT cs.position, cs.session_id, p.slug "
        "FROM runner.comparison_sessions AS cs "
        "JOIN private.simulation_configs AS sc ON sc.session_id = cs.session_id "
        "JOIN private.scenario_presets AS p ON p.id = sc.scenario_preset_id "
        "WHERE cs.comparison_id = $1 ORDER BY cs.position",
        UUID(comparison_id),
    )


@asynccontextmanager
async def _application_pool(urls: support.DatabaseUrls) -> AsyncIterator[ApplicationPool]:
    pool = ApplicationPool(urls.app.render_as_string(hide_password=False))
    try:
        yield pool
    finally:
        await pool.dispose()


@asynccontextmanager
async def _report_only_app(
    urls: support.DatabaseUrls, *, evaluator_token: str | None = TOKEN
) -> AsyncIterator[FastAPI]:
    """The production application in-process, with its lifespan never started.

    No runner task runs and no ownership is taken: the requests only read through
    the two pools. The comparison subprocess keeps owning the same database.
    """

    from ota_sim.api.app import create_app

    app_pool = ApplicationPool(urls.app.render_as_string(hide_password=False))
    technician_pool = TechnicianPool(urls.technician.render_as_string(hide_password=False))
    settings = Settings(
        app_database_url=urls.app.render_as_string(hide_password=False),
        technician_database_url=urls.technician.render_as_string(hide_password=False),
        evaluator_token=evaluator_token,
    )
    app = create_app(app_pool, technician_pool, settings)
    try:
        yield app
    finally:
        await app_pool.dispose()
        await technician_pool.dispose()


async def _ownership_epoch(urls: support.DatabaseUrls) -> int:
    async with support.connected(urls.owner_dsn) as owner:
        return int(await owner.fetchval("SELECT epoch FROM runner.runner_ownership"))


async def _make_bundle(pool: ApplicationPool, *, speed: int | str = 60) -> contract.BundleOut:
    bundle, replayed = await comparison_routes.create_bundle(
        pool,
        body=contract.BundleIn(speed=speed),
        idempotency_key=f"rules-{uuid.uuid4().hex[:20]}",
        settings=None,
    )
    assert replayed is False
    return bundle


async def _set_barrier(urls: support.DatabaseUrls, comparison_id: str, barrier_sim_ms: int) -> None:
    async with support.connected(urls.owner_dsn) as owner:
        await owner.execute(
            "UPDATE runner.comparisons SET barrier_sim_ms = $2 WHERE id = $1",
            UUID(comparison_id),
            barrier_sim_ms,
        )


async def _bundle_order(urls: support.DatabaseUrls, comparison_id: str) -> list[str]:
    async with support.connected(urls.owner_dsn) as owner:
        rows = await owner.fetch(
            "SELECT p.slug FROM runner.comparison_sessions AS cs "
            "JOIN private.simulation_configs AS sc ON sc.session_id = cs.session_id "
            "JOIN private.scenario_presets AS p ON p.id = sc.scenario_preset_id "
            "WHERE cs.comparison_id = $1 ORDER BY cs.position",
            UUID(comparison_id),
        )
    return [str(row["slug"]) for row in rows]


async def _public_events(urls: support.DatabaseUrls, session_id: str) -> list[dict[str, Any]]:
    async with support.connected(urls.owner_dsn) as owner:
        rows = await owner.fetch(
            "SELECT public_id AS event_id, sim_ms, event_type, payload "
            "FROM runner.session_events WHERE session_id = $1 AND public_id IS NOT NULL "
            "ORDER BY public_id",
            UUID(session_id),
        )
    events: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        payload = item["payload"]
        item["payload"] = json.loads(payload) if isinstance(payload, str) else payload
        events.append(item)
    return events


async def _runner_state(urls: support.DatabaseUrls, session_id: str) -> dict[str, Any]:
    async with support.connected(urls.owner_dsn) as owner:
        row = await owner.fetchrow(
            "SELECT runner_state, stop_reason, pause_reason, sim_ms, last_event_id, "
            "last_public_id FROM runner.runner_states WHERE session_id = $1",
            UUID(session_id),
        )
    assert row is not None
    return dict(row)


def _inject_hostile_text(urls: support.DatabaseUrls, session_id: str, text: str) -> None:
    async def scenario() -> None:
        async with support.connected(urls.owner_dsn) as owner:
            await owner.execute(
                "UPDATE observed.findings SET uncertainty = $2, suggested_next_check = $2 "
                "WHERE session_id = $1",
                UUID(session_id),
                text,
            )

    asyncio.run(scenario())


def _compare(client: httpx.Client, ids: list[str]) -> httpx.Response:
    return client.get("/sessions/compare", params={"ids": ",".join(ids)})


def _start_bundle(
    client: httpx.Client, urls: support.DatabaseUrls, *, speed: int | str = 120
) -> dict[str, Any]:
    key = f"bundle-{uuid.uuid4().hex[:20]}"
    response = client.post(
        "/comparisons/50", json={"speed": speed}, headers={"Idempotency-Key": key}
    )
    assert response.status_code == 201, response.text
    return response.json()


# ---------------------------------------------------------------------------
# GET /sessions/compare
# ---------------------------------------------------------------------------


def test_compare_keeps_request_order_and_refuses_bad_ids(client: httpx.Client) -> None:
    """2 or 3 distinct known ids in the given order; 422 or 404 otherwise."""

    _scenarios(client)
    sessions = [_new_session(client, scenario="healthy", seed=index + 1) for index in range(3)]
    ids = [item["id"] for item in sessions]

    response = _compare(client, [ids[2], ids[0], ids[1]])
    assert response.status_code == 200, response.text
    answer = response.json()
    assert set(answer) == {"items", "read_at", "same_virtual_time", "barrier", "notices"}
    assert [item["session"]["id"] for item in answer["items"]] == [ids[2], ids[0], ids[1]]
    assert all("evaluated_sim_ms" in item for item in answer["items"])
    assert answer["same_virtual_time"] is True
    assert answer["barrier"] is None
    assert "NOT_ALL_STARTED" in answer["notices"]
    assert "PACKAGE_SIZE_UNKNOWN" in answer["notices"]
    assert "DIFFERENT_VIRTUAL_TIMES" not in answer["notices"]

    two = _compare(client, [ids[1], ids[0]])
    assert two.status_code == 200, two.text
    assert [item["session"]["id"] for item in two.json()["items"]] == [ids[1], ids[0]]
    assert len(two.json()["items"]) == 2

    # The static route matched before /sessions/{session_id}: no UUID validation error.
    assert _error(_compare(client, [ids[0]]), 422, "VALIDATION_ERROR")["details"]["errors"]
    assert _error(_compare(client, [*ids, str(uuid.uuid4())]), 422, "VALIDATION_ERROR")
    assert _error(_compare(client, [ids[0], ids[0]]), 422, "VALIDATION_ERROR")
    assert _error(_compare(client, ["not-a-uuid", ids[0]]), 422, "VALIDATION_ERROR")
    assert _error(_compare(client, [ids[0], str(uuid.uuid4())]), 404, "NOT_FOUND")
    assert _error(
        client.get("/sessions/compare", params={"ids": ",".join(ids[:2]), "extra": "1"}),
        422,
        "VALIDATION_ERROR",
    )
    assert client.get("/sessions/compare").status_code == 422


def test_compare_marks_different_virtual_times_when_one_started(client: httpx.Client) -> None:
    # At 1x it runs for 18 minutes, so it still does when the answer is made.
    running = _new_session(client, scenario="healthy", speed=1)
    _start(client, running["id"])
    _wait_for(client, running["id"], lambda s: s["sim_ms"] > 0, what="the first tick")
    created = _new_session(client, scenario="healthy")

    response = _compare(client, [running["id"], created["id"]])
    assert response.status_code == 200, response.text
    answer = response.json()
    assert answer["same_virtual_time"] is False
    assert "DIFFERENT_VIRTUAL_TIMES" in answer["notices"]
    assert "NOT_ALL_STARTED" in answer["notices"]
    assert "PACKAGE_SIZE_UNKNOWN" in answer["notices"]
    assert answer["items"][0]["session"]["runner_state"] == "RUNNING"
    assert answer["items"][1]["session"]["runner_state"] == "CREATED"
    assert answer["barrier"] is None
    _cancel(client, running["id"])


# ---------------------------------------------------------------------------
# POST /comparisons/50
# ---------------------------------------------------------------------------


def test_bundle_stores_three_unlabelled_sessions_and_replays_idempotently(
    client: httpx.Client, comparison_urls: support.DatabaseUrls
) -> None:
    key = "bundle-idem-key-0001"
    before = _counts(comparison_urls)
    response = client.post("/comparisons/50", json={}, headers={"Idempotency-Key": key})
    assert response.status_code == 201, response.text
    assert response.headers["idempotency-replayed"] == "false"
    bundle = response.json()
    assert set(bundle) == {"comparison_id", "session_ids", "barrier_sim_ms", "created_at"}
    assert len(bundle["session_ids"]) == 3
    assert len(set(bundle["session_ids"])) == 3
    assert bundle["barrier_sim_ms"] == 640_000

    # No label, scenario or case name anywhere in the answer.
    for slug in PRESETS:
        assert slug not in response.text

    after = _counts(comparison_urls)
    assert after == {
        "sessions": before["sessions"] + 3,
        "comparisons": before["comparisons"] + 1,
        "vehicles": before["vehicles"] + 3,
    }
    sessions = [_get_session(client, session_id) for session_id in bundle["session_ids"]]
    assert all(item["runner_state"] == "CREATED" for item in sessions)
    assert all(item["speed"] == 60 for item in sessions)
    assert all(item["target_version"] == "SYN-1.5.0" for item in sessions)
    assert all(item["starting_version"] == "SYN-1.4.0" for item in sessions)
    assert len({item["vehicle_id"] for item in sessions}) == 3
    assert len({item["synthetic_code"] for item in sessions}) == 3
    for item in sessions:
        for slug in PRESETS:
            assert slug not in json.dumps(item)

    # The random assignment is stored by position and every preset is used once.
    stored = _bundle_rows(comparison_urls, bundle["comparison_id"])
    assert [row["position"] for row in stored] == [1, 2, 3]
    assert {row["slug"] for row in stored} == set(PRESETS)
    assert [str(row["session_id"]) for row in stored] == bundle["session_ids"]

    # Same key and same body: 200 and exactly the first answer.
    replay = client.post("/comparisons/50", json={}, headers={"Idempotency-Key": key})
    assert replay.status_code == 200, replay.text
    assert replay.headers["idempotency-replayed"] == "true"
    assert replay.json() == bundle
    assert _counts(comparison_urls) == after

    # Same key with another body: 409 and nothing new.
    conflict = client.post("/comparisons/50", json={"speed": 30}, headers={"Idempotency-Key": key})
    assert _error(conflict, 409, "CONFLICT")
    conflict = client.post(
        "/comparisons/50",
        json={"target_version": "SYN-1.6.0"},
        headers={"Idempotency-Key": key},
    )
    assert _error(conflict, 409, "CONFLICT")
    assert _counts(comparison_urls) == after

    # Another key with the same body makes another, independent bundle.
    other = client.post(
        "/comparisons/50", json={}, headers={"Idempotency-Key": "bundle-idem-key-0002"}
    )
    assert other.status_code == 201, other.text
    second = other.json()
    assert second["comparison_id"] != bundle["comparison_id"]
    assert not set(second["session_ids"]) & set(bundle["session_ids"])
    assert _counts(comparison_urls)["sessions"] == before["sessions"] + 6


def test_bundle_refuses_target_equal_to_starting_and_bad_idempotency_keys(
    client: httpx.Client, comparison_urls: support.DatabaseUrls
) -> None:
    before = _counts(comparison_urls)
    same = client.post(
        "/comparisons/50",
        json={"target_version": "SYN-1.4.0"},
        headers={"Idempotency-Key": "bundle-same-version-1"},
    )
    body = _error(same, 422, "VALIDATION_ERROR")
    assert body["details"]["errors"][0]["location"] == "body.target_version"
    assert "SYN-1.4.0" not in same.text
    assert _counts(comparison_urls) == before

    for headers in (
        {},
        {"Idempotency-Key": "short"},
        {"Idempotency-Key": "bad key with spaces"},
        {"Idempotency-Key": "x" * 129},
    ):
        response = client.post("/comparisons/50", json={}, headers=headers)
        assert _error(response, 422, "VALIDATION_ERROR")
    assert _counts(comparison_urls) == before


@pytest.mark.parametrize("speed", [True, False, 1.0, 60.0, "60", None, 0, 7])
def test_bundle_refuses_a_speed_of_the_wrong_type_like_a_session(
    client: httpx.Client, comparison_urls: support.DatabaseUrls, speed: object
) -> None:
    before = _counts(comparison_urls)
    response = client.post(
        "/comparisons/50",
        json={"speed": speed},
        headers={"Idempotency-Key": f"bundle-speed-{speed}-type"},
    )
    body = _error(response, 422, "VALIDATION_ERROR")
    assert body["details"]["errors"][0]["location"] == "body.speed"
    assert _counts(comparison_urls) == before


def test_bundle_needs_three_free_stored_places_and_stores_nothing_at_two(
    client: httpx.Client, comparison_urls: support.DatabaseUrls
) -> None:
    for index in range(MAX_SESSIONS - 2):
        _new_session(client, scenario="healthy", seed=index + 1)
    before = _counts(comparison_urls)
    assert before["sessions"] == MAX_SESSIONS - 2

    response = client.post(
        "/comparisons/50", json={}, headers={"Idempotency-Key": "bundle-too-full-01"}
    )
    body = _error(response, 429, "LIMIT_EXCEEDED")
    assert body["details"]["limit"] == "stored_sessions"
    assert body["details"]["limit_value"] == MAX_SESSIONS
    assert body["details"]["current"] == MAX_SESSIONS - 2
    assert _counts(comparison_urls) == before
    # The refused key was not stored: a later request with it is not a replay.
    replay = client.post(
        "/comparisons/50", json={}, headers={"Idempotency-Key": "bundle-too-full-01"}
    )
    assert _error(replay, 429, "LIMIT_EXCEEDED")


def test_bundle_needs_exactly_three_free_places_and_makes_them(
    client: httpx.Client, comparison_urls: support.DatabaseUrls
) -> None:
    for index in range(MAX_SESSIONS - 3):
        _new_session(client, scenario="healthy", seed=index + 1)
    before = _counts(comparison_urls)
    assert before["sessions"] == MAX_SESSIONS - 3

    response = client.post(
        "/comparisons/50", json={}, headers={"Idempotency-Key": "bundle-exact-fit-1"}
    )
    assert response.status_code == 201, response.text
    after = _counts(comparison_urls)
    assert after["sessions"] == MAX_SESSIONS
    assert after["comparisons"] == before["comparisons"] + 1


def test_twenty_equal_bundle_requests_create_exactly_one_bundle(
    client: httpx.Client, comparison_urls: support.DatabaseUrls
) -> None:
    key = "bundle-race-key-0001"
    base = str(client.base_url)

    def one(_: int) -> tuple[int, str | None, str]:
        with httpx.Client(base_url=base, timeout=90.0) as http:
            response = http.post("/comparisons/50", json={}, headers={"Idempotency-Key": key})
            return (
                response.status_code,
                response.headers.get("idempotency-replayed"),
                response.text,
            )

    with ThreadPoolExecutor(max_workers=20) as executor:
        results = list(executor.map(one, range(20)))
    statuses = [result[0] for result in results]
    assert statuses.count(201) == 1, statuses
    assert statuses.count(200) == 19, statuses
    assert {result[1] for result in results} == {"true", "false"}
    bodies = [json.loads(result[2]) for result in results]
    assert all(body == bodies[0] for body in bodies)
    assert len(bodies[0]["session_ids"]) == 3

    counts = _counts(comparison_urls)
    assert counts["comparisons"] == 1
    assert counts["sessions"] == 3
    assert counts["vehicles"] == 4  # the seeded vehicle and three new ones
    rows = _db(
        comparison_urls.owner_dsn,
        "SELECT count(*) AS n FROM runner.comparisons WHERE idempotency_key = $1",
        key,
    )
    assert rows == [{"n": 1}]


def test_bundle_rolls_back_everything_when_a_preset_is_missing(
    client: httpx.Client, comparison_urls: support.DatabaseUrls
) -> None:
    before = _counts(comparison_urls)

    async def drop_preset() -> None:
        async with support.connected(comparison_urls.owner_dsn) as owner:
            await owner.execute(
                "DELETE FROM private.scenario_presets WHERE slug = 'missing_telemetry'"
            )

    asyncio.run(drop_preset())
    response = client.post(
        "/comparisons/50", json={}, headers={"Idempotency-Key": "bundle-rollback-key-1"}
    )
    _error(response, 500, "INTERNAL_ERROR")
    # The comparison row, any new vehicle and any session already inserted in the
    # same transaction are all gone; the refused idempotency key is not stored.
    assert _counts(comparison_urls) == before
    rows = _db(
        comparison_urls.owner_dsn,
        "SELECT 1 FROM runner.comparisons WHERE idempotency_key = $1",
        "bundle-rollback-key-1",
    )
    assert rows == []


def test_bundle_running_limit_lets_only_created_sessions_start_later(
    client: httpx.Client, comparison_urls: support.DatabaseUrls
) -> None:
    # One slow single session owns one live place; the three bundle sessions need
    # the other two first and get 429 for the third, then start once a place frees.
    # At 1x none of them gets to the barrier meanwhile, where it would give its place back.
    single = _new_session(client, scenario="healthy", speed=1)
    _start(client, single["id"])
    bundle = _start_bundle(client, comparison_urls, speed=1)
    first, second, third = bundle["session_ids"]

    _start(client, first)
    _start(client, second)
    refused = client.post(f"/sessions/{third}/start")
    body = _error(refused, 429, "LIMIT_EXCEEDED")
    assert body["details"]["limit"] == "live_sessions"
    assert _get_session(client, third)["runner_state"] == "CREATED"

    # Free one running place, then the still-CREATED third session can start.
    cancelled = client.post(f"/sessions/{single['id']}/cancel")
    assert cancelled.status_code == 200, cancelled.text
    started = client.post(f"/sessions/{third}/start")
    assert started.status_code == 200, started.text
    assert started.json()["runner_state"] == "RUNNING"
    assert _get_session(client, third)["runner_state"] == "RUNNING"

    for session_id in (first, second, third):
        _cancel(client, session_id)


# ---------------------------------------------------------------------------
# Barrier
# ---------------------------------------------------------------------------


def test_bundle_barrier_pauses_each_session_once_and_resume_continues(
    client: httpx.Client, comparison_urls: support.DatabaseUrls
) -> None:
    bundle = _start_bundle(client, comparison_urls, speed=120)
    ids = bundle["session_ids"]
    for session_id in ids:
        _start(client, session_id)

    for session_id in ids:
        _wait_for(
            client,
            session_id,
            lambda s: (
                s["runner_state"] == "OPERATOR_PAUSED"
                and s["pause_reason"] == "BARRIER"
                and s["sim_ms"] == 640_000
            ),
            timeout=60,
            what="the barrier pause",
        )

    at_barrier_reports: dict[str, dict[str, Any]] = {}
    for session_id in ids:
        events = _all_events(client, session_id)
        session = _get_session(client, session_id)
        assert events[-1]["event_type"] == "SESSION_PAUSED", events[-1]
        assert events[-1]["payload"].get("reason") == "BARRIER"
        assert events[-1]["sim_ms"] == 640_000
        assert events[-1]["event_id"] == session["last_event_id"]
        barrier_events = [
            event
            for event in events
            if event["event_type"] == "SESSION_PAUSED"
            and event["payload"].get("reason") == "BARRIER"
        ]
        assert len(barrier_events) == 1
        pause_id = barrier_events[0]["event_id"]
        # No assessment or other event was written after the pause at the barrier.
        assert not [
            event for event in events if event["sim_ms"] == 640_000 and event["event_id"] > pause_id
        ]

        answer = _compare(client, ids)
        assert answer.status_code == 200, answer.text
        compared = answer.json()
        barrier = compared["barrier"]
        assert barrier is not None
        assert barrier["comparison_id"] == bundle["comparison_id"]
        assert barrier["barrier_sim_ms"] == 640_000
        assert barrier["sessions_in_bundle"] == 3
        assert barrier["all_at_barrier"] is True
        assert compared["same_virtual_time"] is True

        report = client.get(f"/sessions/{session_id}/report")
        assert report.status_code == 200, report.text
        body = report.json()
        assert body["content_sha256"] == _digest(body["content"])
        content = body["content"]
        assert content["cutoff_sim_ms"] == 640_000
        assert content["cutoff_event_id"] == pause_id
        assert content["at_barrier"] is not None
        assert content["at_barrier"]["barrier_sim_ms"] == 640_000
        assert content["at_barrier"]["event_id"] == pause_id
        assert content["at_barrier"]["last_report"] is not None
        age = content["at_barrier"]["report_age_ms"]
        assert age == 640_000 - content["at_barrier"]["last_report"]["source_sim_ms"]
        assert content["limitations"][-1] == report_routes.STILL_RUNNING
        at_barrier_reports[session_id] = content

    # The barrier is also there for a subset of two sessions of the same bundle.
    subset = _compare(client, ids[:2])
    assert subset.status_code == 200, subset.text
    subset_barrier = subset.json()["barrier"]
    assert subset_barrier is not None
    assert subset_barrier["sessions_in_bundle"] == 3
    assert subset_barrier["all_at_barrier"] is True
    for slug in PRESETS:
        assert slug not in subset.text

    # At the barrier the three situations are different: a current stall, a current
    # displayed-progress finding, and a silence with an open gap; no label says
    # which is which.
    reports = at_barrier_reports
    states = [content["evidence"]["state"] for content in reports.values()]
    assert "STALE" in states and "CURRENT" in states
    stale = next(c for c in reports.values() if c["evidence"]["state"] == "STALE")
    assert stale["gaps"] and stale["gaps"][-1]["to_source_sim_ms"] is None
    assert stale["gaps"][-1]["duration_ms"] == stale["evidence"]["age_ms"]
    assert any(
        finding["code"] == "TELEMETRY_STALE" and finding["status"] == "OPEN"
        for finding in stale["findings"]
    )
    assert any(content["findings"] for content in reports.values())
    assert all(content["at_barrier"]["diagnosis"] is not None for content in reports.values())

    # A second read of the same state gives the same content hash and at-barrier.
    first = client.get(f"/sessions/{ids[0]}/report")
    second = client.get(f"/sessions/{ids[0]}/report")
    assert first.status_code == second.status_code == 200
    assert first.json()["content_sha256"] == second.json()["content_sha256"]
    assert first.json()["content"] == at_barrier_reports[ids[0]]

    # Resume all three: the clocks go on and nobody stops at the barrier again.
    for session_id in ids:
        response = client.post(f"/sessions/{session_id}/resume")
        assert response.status_code == 200, response.text
    for session_id in ids:
        _wait_for(
            client,
            session_id,
            lambda s: s["sim_ms"] > 640_000 or s["runner_state"] in ("FINISHED", "CANCELLED"),
            timeout=30,
            what="the resumed tick past the barrier",
        )
        _wait_for(
            client,
            session_id,
            lambda s: s["runner_state"] in ("FINISHED", "CANCELLED"),
            timeout=90,
            what="the resumed session to end",
        )
        events = _all_events(client, session_id)
        barrier_events = [
            event
            for event in events
            if event["event_type"] == "SESSION_PAUSED"
            and event["payload"].get("reason") == "BARRIER"
        ]
        assert len(barrier_events) == 1, "the barrier stopped the session twice"
        resumed = [
            event
            for event in events
            if event["event_type"] == "SESSION_RESUMED" and event["sim_ms"] == 640_000
        ]
        assert len(resumed) == 1

        final = client.get(f"/sessions/{session_id}/report")
        assert final.status_code == 200, final.text
        final_content = final.json()["content"]
        assert final_content["cutoff_sim_ms"] > 640_000
        assert final_content["session"]["runner_state"] in ("FINISHED", "CANCELLED")
        # The barrier part survives the resume: same pause, same last report and
        # the same diagnosis that was known at the barrier.
        assert final_content["at_barrier"] == at_barrier_reports[session_id]["at_barrier"]
        assert any(
            entry["event_id"] > at_barrier_reports[session_id]["cutoff_event_id"]
            for entry in final_content["timeline"]
        )
        assert final_content["limitations"][-1] != report_routes.STILL_RUNNING


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def test_report_of_a_created_session_is_complete_and_says_it_is_not_over(
    client: httpx.Client,
) -> None:
    session = _new_session(client, scenario="healthy")
    response = client.get(f"/sessions/{session['id']}/report")
    assert response.status_code == 200, response.text
    body = response.json()
    assert set(body) == {"generated_at", "software_version", "content_sha256", "content"}
    assert body["content_sha256"] == _digest(body["content"])
    contract.Report.model_validate(body)

    content = body["content"]
    assert content["report_version"] == 1
    assert content["data_label"] == "SYNTHETIC"
    assert content["notice"] == report_routes.NOTICE
    assert content["cutoff_event_id"] == 1
    assert content["cutoff_sim_ms"] == 0
    assert len(content["timeline"]) == 1
    assert content["timeline"][0]["kind"] == "SESSION_CREATED"
    assert content["timeline"][0]["text"] == "Session created"
    assert content["reports_received"] == 0
    assert content["evidence"]["state"] == "NONE"
    assert content["diagnosis"] is None
    assert content["diagnosis_missing"] == "NOT_STARTED"
    assert content["samples"] == []
    assert content["gaps"] == []
    assert content["at_barrier"] is None
    assert content["limitations"][-1] == report_routes.STILL_RUNNING
    # ReportSession carries no speed and no achieved speed.
    assert "speed" not in content["session"]
    assert "achieved_speed" not in content["session"]
    assert content["session"]["runner_state"] == "CREATED"
    assert content["session"]["synthetic_code"] == "SYN-VEH-001"


def test_report_of_a_running_session_and_of_a_cancelled_one(
    client: httpx.Client,
) -> None:
    running = _new_session(client, scenario="healthy", speed=60)
    _start(client, running["id"])
    _wait_for(client, running["id"], lambda s: s["sim_ms"] >= 10_000, what="ten seconds")
    response = client.get(f"/sessions/{running['id']}/report")
    assert response.status_code == 200, response.text
    body = response.json()
    contract.Report.model_validate(body)
    content = body["content"]
    assert content["session"]["runner_state"] == "RUNNING"
    assert content["diagnosis"] is not None
    assert content["diagnosis_missing"] is None
    assert content["evidence"]["state"] in ("CURRENT", "STALE")
    assert content["limitations"][-1] == report_routes.STILL_RUNNING
    assert content["reports_received"] > 0
    assert content["timeline"][-1]["kind"] != "SESSION_FINISHED"

    cancelled = _new_session(client, scenario="healthy", speed=60)
    _start(client, cancelled["id"])
    _wait_for(client, cancelled["id"], lambda s: s["sim_ms"] >= 5_000, what="a report")
    cancel = client.post(f"/sessions/{cancelled['id']}/cancel")
    assert cancel.status_code == 200, cancel.text
    gone = client.get(f"/sessions/{cancelled['id']}/report")
    assert gone.status_code == 200, gone.text
    content = gone.json()["content"]
    assert content["session"]["runner_state"] == "CANCELLED"
    assert content["evidence"]["state"] == "ENDED"
    assert content["diagnosis"] is None
    assert content["diagnosis_missing"] == "RUN_ENDED"
    assert content["last_diagnosis"] is not None
    assert content["limitations"] == list(report_routes.BASE_LIMITATIONS)
    assert content["timeline"][-1]["kind"] == "SESSION_CANCELLED"
    assert content["timeline"][-1]["sim_ms"] == content["cutoff_sim_ms"]
    _cancel(client, running["id"])


def test_report_of_a_final_report_has_no_missing_text_and_a_stable_hash(
    client: httpx.Client,
) -> None:
    session = _new_session(client, scenario="healthy", speed="instant")
    _start(client, session["id"])
    final = _wait_for(
        client,
        session["id"],
        lambda s: s["runner_state"] == "FINISHED",
        timeout=90,
        what="the healthy session to finish",
    )
    assert final["observed_outcome"] == "COMPLETED"
    response = client.get(f"/sessions/{session['id']}/report")
    assert response.status_code == 200, response.text
    body = response.json()
    contract.Report.model_validate(body)
    content = body["content"]
    assert content["evidence"]["state"] == "FINAL"
    assert content["diagnosis"]["assessment"] == "NORMAL_SUPPORTED"
    assert content["diagnosis_missing"] is None
    assert content["limitations"] == list(report_routes.BASE_LIMITATIONS)
    assert content["timeline"][-1]["kind"] == "SESSION_FINISHED"
    assert content["cutoff_event_id"] == final["last_event_id"]
    assert content["session"]["observed_outcome"] == "COMPLETED"

    hashes = {
        client.get(f"/sessions/{session['id']}/report").json()["content_sha256"] for _ in range(3)
    }
    assert hashes == {body["content_sha256"]}

    # generated_at and software_version stand outside the hash: another value of
    # either leaves the content hash valid.
    other = contract.Report(
        generated_at=datetime.now(UTC),
        software_version="another-program-version",
        content_sha256=body["content_sha256"],
        content=content,
    )
    assert other.software_version == "another-program-version"


def _report_without_ids_times_end_and_silence(
    report: dict[str, Any], *, end_sim_ms: int, silence_ms: int
) -> dict[str, Any]:
    """Make two reports comparable when ids, wall clocks and the visible end differ.

    The end of the simulation and the silence that follows the last report may be seen
    (CONTRACTS.md); everything else a technician reads must be the same.
    """

    uuid_pattern = re.compile(
        r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
    )
    time_pattern = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z")

    def clean(value: Any, key: str | None = None) -> Any:
        if isinstance(value, dict):
            return {
                k: ("<code>" if k == "synthetic_code" else clean(v, k))
                for k, v in value.items()
                if k != "content_sha256"
            }
        if isinstance(value, list):
            return [clean(v, key) for v in value]
        if isinstance(value, str):
            text = uuid_pattern.sub("<id>", value)
            return time_pattern.sub("<time>", text)
        if isinstance(value, int) and not isinstance(value, bool):
            if key == "cutoff_sim_ms" or value == end_sim_ms:
                return "<end>"
            if key in {"age_ms", "duration_ms"} and value == silence_ms:
                return "<silence>"
            if value == silence_ms:
                return "<silence>"
        return value

    return clean(report)


def test_report_of_hidden_completion_and_hidden_failure_is_unconfirmed_and_equal(
    client: httpx.Client, comparison_urls: support.DatabaseUrls
) -> None:
    """A secret COMPLETED and a secret FAILED look the same: both UNCONFIRMED, JSON and HTML."""

    session_ids: list[str] = []
    for failing in (False, True):
        vehicle = support.create_vehicle(client)
        scenario_id = support.scenario_id_by_slug(client, "healthy")
        created = support.create_session(
            client, vehicle["id"], scenario_id, speed=120, target_version="SYN-1.5.0"
        )
        session_id = created["id"]
        fault: dict[str, Any] = {"telemetry_suppression": {"after_download_ms": 400_000}}
        if failing:
            fault["verification_failure"] = True
        extra = json.dumps({"faults": fault})

        async def configure(sid: str = session_id, payload: str = extra) -> None:
            async with support.connected(comparison_urls.owner_dsn) as owner:
                await owner.execute(
                    "UPDATE private.simulation_configs SET config = config || $2::jsonb "
                    "WHERE session_id = $1",
                    UUID(sid),
                    payload,
                )

        asyncio.run(configure())
        started = client.post(f"/sessions/{session_id}/start")
        assert started.status_code == 200, started.text[:400]
        session_ids.append(session_id)

    for session_id in session_ids:
        _wait_for(
            client,
            session_id,
            lambda s: s["runner_state"] == "FINISHED",
            timeout=120,
            what="a hidden completion",
        )

    async def hidden_rows() -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        async with support.connected(comparison_urls.owner_dsn) as owner:
            for session_id in session_ids:
                stage = await owner.fetchval(
                    "SELECT to_stage FROM private.state_transitions "
                    "WHERE session_id = $1 ORDER BY event_id DESC LIMIT 1",
                    UUID(session_id),
                )
                truth = await owner.fetchrow(
                    "SELECT internal_outcome, failure_reason FROM private.session_truth "
                    "WHERE session_id = $1",
                    UUID(session_id),
                )
                rows.append(
                    {
                        "last_hidden_stage": stage,
                        "internal_outcome": truth["internal_outcome"],
                        "failure_reason": truth["failure_reason"],
                    }
                )
        return rows

    hidden = asyncio.run(hidden_rows())
    assert [row["last_hidden_stage"] for row in hidden] == ["COMPLETED", "FAILED"], hidden
    assert [row["internal_outcome"] for row in hidden] == ["COMPLETED", "FAILED"], hidden
    assert hidden[0]["failure_reason"] is None and hidden[1]["failure_reason"], hidden

    reports: list[dict[str, Any]] = []
    contents: list[dict[str, Any]] = []
    for index, session_id in enumerate(session_ids):
        response = client.get(f"/sessions/{session_id}/report")
        assert response.status_code == 200, response.text[:500]
        validated = contract.Report.model_validate(response.json())
        content = validated.content
        assert content.session.observed_outcome == "UNCONFIRMED", content.session.observed_outcome
        assert '"observed_outcome":"UNCONFIRMED"' in response.text
        assert '"observed_outcome":"COMPLETED"' not in response.text
        assert '"observed_outcome":"FAILED"' not in response.text
        # A hidden failure/reason never appears as an outcome or a reason text.
        assert "VERIFICATION_FAILED" not in response.text
        if hidden[index]["failure_reason"]:
            assert hidden[index]["failure_reason"] not in response.text
        contents.append(response.json()["content"])
        reports.append(response.json())

        page = client.get(f"/sessions/{session_id}/report", params={"format": "html"})
        assert page.status_code == 200, page.text[:500]
        # Check the readable row, not the embedded JSON that always contains the word.
        readable = re.search(r"<tr><td>observed outcome</td><td>([^<]*)</td></tr>", page.text)
        assert readable is not None, "the HTML has no readable observed outcome row"
        assert html_lib.unescape(readable.group(1)) == "UNCONFIRMED", readable.group(1)
        assert "observed_outcome&quot;:&quot;COMPLETED" not in page.text
        assert "observed_outcome&quot;:&quot;FAILED" not in page.text
        assert "VERIFICATION_FAILED" not in page.text

    first, second = reports
    assert first["content"]["session"]["observed_outcome"] == "UNCONFIRMED"
    assert second["content"]["session"]["observed_outcome"] == "UNCONFIRMED"
    ends = [content["cutoff_sim_ms"] for content in contents]
    assert ends == [1_095_000, 900_000], ends
    silences = [content["evidence"]["age_ms"] for content in contents]
    assert silences[0] != silences[1], silences
    normalized = [
        _report_without_ids_times_end_and_silence(
            report,
            end_sim_ms=content["cutoff_sim_ms"],
            silence_ms=content["evidence"]["age_ms"],
        )
        for report, content in zip(reports, contents, strict=True)
    ]
    assert normalized[0] == normalized[1], (
        "the hidden-completion reports differ beyond ids, clocks, end and silence"
    )


def test_report_timeline_is_complete_and_matches_every_public_event(
    client: httpx.Client,
) -> None:
    session = _new_session(client, scenario="actual_stall", speed="instant")
    _start(client, session["id"])
    _wait_for(
        client,
        session["id"],
        lambda s: s["runner_state"] == "FINISHED",
        timeout=120,
        what="the stall session to end",
    )
    response = client.get(f"/sessions/{session['id']}/report")
    assert response.status_code == 200, response.text
    content = response.json()["content"]
    events = _all_events(client, session["id"])
    cutoff = content["cutoff_event_id"]
    assert cutoff == events[-1]["event_id"]

    # Every public event up to the cutoff is either a report or a timeline entry.
    own = [entry for entry in content["timeline"] if entry["kind"] != "REPORTED_STAGE"]
    reports = [event for event in events if event["event_type"] == "TELEMETRY_RECEIVED"]
    assert len(own) + content["reports_received"] == cutoff
    assert content["reports_received"] == len(reports)
    assert [entry["event_id"] for entry in own] == [
        event["event_id"] for event in events if event["event_type"] != "TELEMETRY_RECEIVED"
    ]
    assert [(entry["event_id"], entry["kind"], entry["sim_ms"]) for entry in own] == [
        (event["event_id"], event["event_type"], event["sim_ms"])
        for event in events
        if event["event_type"] != "TELEMETRY_RECEIVED"
    ]
    findings = [event for event in events if event["event_type"].startswith("FINDING_")]
    assert len(findings) > 0, "the stall scenario must open a finding"
    for entry, event in zip(
        [item for item in own if item["kind"].startswith("FINDING_")],
        findings,
        strict=True,
    ):
        assert entry["occurrence_id"] == event["payload"]["occurrence_id"]

    # One stage line per change of the reported stage, never one per report.
    stages = [event["payload"]["reported_stage"] for event in reports]
    expected_stages = [
        stage for index, stage in enumerate(stages) if index == 0 or stages[index - 1] != stage
    ]
    stage_lines = [entry for entry in content["timeline"] if entry["kind"] == "REPORTED_STAGE"]
    assert [entry["text"] for entry in stage_lines] == [
        f"The vehicle reports {stage}" for stage in expected_stages
    ]
    assert len(stage_lines) < len(reports)

    # Reports used: every report a finding refers to, and the last report.
    refs = {
        int(ref)
        for finding in content["findings"]
        for ref in (
            *finding["sample_refs"],
            *(value for entry in finding["evidence_history"] for value in entry["sample_refs"]),
        )
    }
    used = {sample["source_sequence"] for sample in content["samples"]}
    assert refs <= used
    assert reports[-1]["payload"]["source_sequence"] in used
    assert content["samples"] == sorted(content["samples"], key=lambda s: s["source_sequence"])

    # The last report is the evidence reading.
    last = content["samples"][-1]
    assert content["evidence"]["last_report_source_sim_ms"] == last["source_sim_ms"]
    assert content["evidence"]["last_report_delivered_sim_ms"] == last["delivered_sim_ms"]

    # Nothing after the cutoff: the last timeline entry is the end event.
    assert content["timeline"][-1]["kind"] in (
        "SESSION_FINISHED",
        "SESSION_CANCELLED",
        "RESOURCE_LIMIT",
    )
    assert content["timeline"][-1]["sim_ms"] == content["cutoff_sim_ms"]
    assert content["limitations"] == list(report_routes.BASE_LIMITATIONS)


def test_report_verification_refuses_changes_that_the_models_accept(
    client: httpx.Client, comparison_urls: support.DatabaseUrls
) -> None:
    session = _new_session(client, scenario="actual_stall", speed="instant")
    _start(client, session["id"])
    _wait_for(
        client,
        session["id"],
        lambda s: s["runner_state"] == "FINISHED",
        timeout=120,
        what="the stall session to end",
    )
    body = client.get(f"/sessions/{session['id']}/report").json()
    content = body["content"]
    stored = _stored_report_rows(comparison_urls, session["id"], content["cutoff_event_id"])

    original = contract.ReportContent.model_validate(content)
    report_routes.verify_report_content(original, stored)  # the unchanged report passes

    def mutate_and_expect_refusal(change: Callable[[list[dict[str, Any]]], None]) -> None:
        data = json.loads(json.dumps(content))
        change(data["timeline"])
        mutated = contract.ReportContent.model_validate(data)  # the model still accepts it
        with pytest.raises(report_routes.ReportIncomplete):
            report_routes.verify_report_content(mutated, stored)

    timeline = content["timeline"]
    assessment_indices = [
        index for index, entry in enumerate(timeline) if entry["kind"] == "ASSESSMENT_CHANGED"
    ]
    assert len(assessment_indices) >= 2
    assessment_index = assessment_indices[0]
    stage_index = next(
        index for index, entry in enumerate(timeline) if entry["kind"] == "REPORTED_STAGE"
    )

    def drop_and_invent(entries: list[dict[str, Any]]) -> None:
        dropped = entries[assessment_index]
        entries[assessment_index] = {
            **dropped,
            "kind": "SPEED_CHANGED",
            "text": "Playback speed changed",
        }

    mutate_and_expect_refusal(drop_and_invent)

    def exchange_type(entries: list[dict[str, Any]]) -> None:
        entries[assessment_index]["kind"] = "SPEED_CHANGED"
        entries[assessment_index]["text"] = "Playback speed changed"

    mutate_and_expect_refusal(exchange_type)

    def drop_reported_stage(entries: list[dict[str, Any]]) -> None:
        del entries[stage_index]

    mutate_and_expect_refusal(drop_reported_stage)

    def exchange_reported_stage(entries: list[dict[str, Any]]) -> None:
        entries[stage_index]["text"] = "The vehicle reports VERIFYING"

    mutate_and_expect_refusal(exchange_reported_stage)

    def change_utc_time(entries: list[dict[str, Any]]) -> None:
        changed = datetime.fromisoformat(entries[-1]["recorded_at"].replace("Z", "+00:00"))
        entries[-1]["recorded_at"] = (changed + timedelta(seconds=1)).isoformat()

    mutate_and_expect_refusal(change_utc_time)

    # A line's assessment and finding code are compared with the stored payload too.
    def change_assessment_text(entries: list[dict[str, Any]]) -> None:
        entries[assessment_index]["text"] = "Assessment NORMAL_SUPPORTED: all checks passed"

    mutate_and_expect_refusal(change_assessment_text)

    finding_indices = [
        index for index, entry in enumerate(timeline) if entry["kind"].startswith("FINDING_")
    ]
    assert finding_indices, "the stall scenario must record a finding"
    finding_index = finding_indices[0]

    def change_finding_code(entries: list[dict[str, Any]]) -> None:
        text = entries[finding_index]["text"]
        entries[finding_index]["text"] = "NOT_A_POLICY_CODE" + text[text.index(":") :]

    mutate_and_expect_refusal(change_finding_code)

    # Damaged stored rows: the assessment of a stored ASSESSMENT_CHANGED row must
    # follow from its own stored checks, and a finding line is built from the
    # stored code. In both cases the report content itself is still model-valid.
    assessment_row = next(
        row
        for row in stored
        if row["event_type"] == "ASSESSMENT_CHANGED"
        and row["event_id"] == timeline[assessment_index]["event_id"]
    )
    damaged_assessment = [dict(row) for row in stored]
    target = next(
        row for row in damaged_assessment if row["event_id"] == assessment_row["event_id"]
    )
    payload = json.loads(json.dumps(target["assessment_payload"]))
    original_assessment = payload["assessment"]
    replacement = "NORMAL_SUPPORTED" if original_assessment != "NORMAL_SUPPORTED" else "ABNORMAL"
    payload["assessment"] = replacement
    target["assessment"] = replacement
    target["assessment_payload"] = payload
    with pytest.raises(report_routes.ReportIncomplete):
        report_routes.verify_report_content(original, damaged_assessment)

    damaged_code = [dict(row) for row in stored]
    finding_row = next(
        row for row in damaged_code if row["event_id"] == timeline[finding_index]["event_id"]
    )
    finding_row["code"] = "NOT_A_POLICY_CODE"
    with pytest.raises(report_routes.ReportIncomplete):
        report_routes.verify_report_content(original, damaged_code)


def test_report_html_is_one_escaped_page_with_csp_dark_and_print_order(
    client: httpx.Client, comparison_urls: support.DatabaseUrls
) -> None:
    bundle = _start_bundle(client, comparison_urls, speed=120)
    ids = bundle["session_ids"]
    for session_id in ids:
        _start(client, session_id)
    for session_id in ids:
        _wait_for(
            client,
            session_id,
            lambda s: s["runner_state"] == "OPERATOR_PAUSED" and s["pause_reason"] == "BARRIER",
            timeout=60,
            what="the barrier pause",
        )

    hostile = '<script>alert("pwn")</script><img src=x onerror=alert(1)> & \' "'
    _inject_hostile_text(comparison_urls, ids[0], hostile)
    response = client.get(f"/sessions/{ids[0]}/report", params={"format": "html"})
    assert response.status_code == 200, response.text[:500]
    assert response.headers["content-type"].startswith("text/html")
    assert response.headers["content-security-policy"] == (
        "default-src 'none'; style-src 'unsafe-inline'"
    )
    page = response.text

    assert "<script" not in page.lower()
    assert "onerror=alert(1)>" not in page  # the angle brackets are escaped
    assert "&lt;script&gt;alert(&quot;pwn&quot;)&lt;/script&gt;" in page
    assert "&lt;img src=x onerror=alert(1)&gt;" in page
    assert "&amp;" in page
    assert page.startswith("<!doctype html>")
    assert page.count("<html") == 1
    assert "@media print" in page
    print_block = page[page.index("@media print") :]
    assert "--bg: #ffffff" in print_block
    assert "--fg: #000000" in print_block
    assert "color-scheme: dark" in page

    headings = re.findall(r"<h2>(.*?)</h2>", page)
    expected = [
        "Notice",
        "Session",
        "Present state",
        "Findings",
        "At the barrier",
        "Timeline",
        "Reports used",
        "Gaps",
        "Limitations",
        "Content hash",
    ]
    assert headings[: len(expected)] == expected

    first = client.get(f"/sessions/{ids[0]}/report")
    assert first.status_code == 200
    json_body = first.json()
    assert json_body["content_sha256"] in page
    assert json_body["content"]["timeline"][-1]["text"] in page
    for slug in PRESETS:
        assert slug not in page

    # The content is embedded once: the canonical JSON whose hash the page names.
    assert "<details" not in page
    assert "Complete content data" not in page
    canonical = json.dumps(
        json_body["content"], sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    assert html_lib.unescape(page).count(canonical) == 1

    # An unsupported format is a 422 with the safe envelope, and the JSON report
    # has the same content as the HTML page structure.
    bad = client.get(f"/sessions/{ids[0]}/report", params={"format": "xml"})
    assert _error(bad, 422, "VALIDATION_ERROR")
    assert client.get(f"/sessions/{ids[0]}/report", params={"other": "x"}).status_code == 422


# ---------------------------------------------------------------------------
# CSV
# ---------------------------------------------------------------------------


def test_telemetry_csv_has_the_contract_columns_and_canonical_values(
    client: httpx.Client,
) -> None:
    session = _new_session(client, scenario="healthy", speed=60)
    _start(client, session["id"])
    _wait_for(client, session["id"], lambda s: s["sim_ms"] >= 50_000, what="a few reports")
    paused = client.post(f"/sessions/{session['id']}/pause")
    assert paused.status_code == 200, paused.text

    response = client.get(f"/sessions/{session['id']}/telemetry", params={"format": "csv"})
    assert response.status_code == 200, response.text[:500]
    assert response.headers["content-type"].startswith("text/csv")
    assert "charset=utf-8" in response.headers["content-type"].lower()
    assert f'filename="telemetry-{session["id"]}.csv"' in response.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(response.text)))
    assert rows[0] == CSV_HEADER
    assert len(rows) >= 2
    assert all(len(row) == len(CSV_HEADER) for row in rows)
    assert [int(row[CSV_HEADER.index("source_sequence")]) for row in rows[1:]] == list(
        range(1, len(rows))
    )

    first = dict(zip(CSV_HEADER, rows[1], strict=True))
    assert first["data_label"] == "SYNTHETIC"
    assert first["session_id"] == session["id"]
    assert first["synthetic_code"] == "SYN-VEH-001"
    assert first["policy_version"] == "1.1.0"
    assert re.fullmatch(r"[0-9a-f]{64}", first["policy_hash"])
    assert first["heartbeat"] == "true"
    assert first["connected"] == "true"
    assert first["terminal_report"] == "false"
    assert first["failure_code"] == ""
    # Decimals are the one canonical text: no exponent, no trailing zeros.
    assert first["displayed_progress_pct"] == "0"
    assert first["retained_bytes"] == "0"
    assert all(
        re.fullmatch(r"^(0|[1-9]\d*)(\.\d*[1-9])?$", row[CSV_HEADER.index("throughput_mbps")])
        for row in rows[1:]
    )
    assert any(row[CSV_HEADER.index("throughput_mbps")] == "10" for row in rows[1:])

    # Bounded export: only reports delivered up to the bound.
    bound = 5000
    bounded = client.get(
        f"/sessions/{session['id']}/telemetry",
        params={"format": "csv", "up_to_sim_ms": bound},
    )
    assert bounded.status_code == 200, bounded.text
    bounded_rows = list(csv.reader(io.StringIO(bounded.text)))
    assert all(int(row[CSV_HEADER.index("delivered_sim_ms")]) <= bound for row in bounded_rows[1:])


def test_csv_text_cells_guard_formulas_wide_forms_and_control_characters() -> None:
    """Ten kinds of hostile text cells, plus the control-character rule."""

    cases = {
        "=cmd|' /C calc'!A0": "'=cmd|' /C calc'!A0",
        "+SUM(A1:A2)": "'+SUM(A1:A2)",
        "-2+3": "'-2+3",
        "@SUM(A1:A2)": "'@SUM(A1:A2)",
        "|calc": "'|calc",
        "%5": "'%5",
        "   =1+1": "'   =1+1",
        "\t=1+1": "'\t=1+1",
        "\n=1+1": "'\n=1+1",
        "\uff1d1+1": "'\uff1d1+1",  # wide equals
        "\uff0b1": "'\uff0b1",  # wide plus
        "\uff0d1": "'\uff0d1",  # wide hyphen-minus
        "\uff201": "'\uff201",  # wide commercial at
        "\u00a0=1": "'\u00a0=1",
        "safe text": "safe text",
        "1+1": "1+1",
        "a\tb": "a\tb",
        "a\nb": "a\nb",
        "a\x00b": "a\ufffdb",
        "a\x07b": "a\ufffdb",
        "\x7fabc": "\ufffdabc",
        "\u0085abc": "\ufffdabc",
    }
    for raw, expected in cases.items():
        assert telemetry_csv.csv_text_cell(raw) == expected, raw

    # The same guard holds for the leading text columns of the rendered export.
    row = {
        "source_sequence": 1,
        "source_sim_ms": 0,
        "delivered_sim_ms": 0,
        "heartbeat": True,
        "terminal_report": False,
        "reported_stage": "IDLE",
        "retained_bytes": 0,
        "package_size_bytes": 1_000_000_000,
        "displayed_progress_pct": "0",
        "throughput_mbps": "0",
        "connected": True,
        "retries": 0,
        "latency_ms": None,
        "storage_available_bytes": 64_000_000_000,
        "reported_version": "SYN-1.4.0",
        "target_version": "SYN-1.5.0",
        "failure_code": None,
    }
    text = telemetry_csv.render_telemetry_csv(
        session_id=UUID(int=1),
        synthetic_code='=HYPERLINK("http://evil")',
        policy_version="+1+1",
        policy_hash="a" * 64,
        rows=[row],
    )
    parsed = list(csv.reader(io.StringIO(text)))
    record = dict(zip(parsed[0], parsed[1], strict=True))
    assert record["synthetic_code"] == '\'=HYPERLINK("http://evil")'
    assert record["policy_version"] == "'+1+1"
    # csv quoting keeps the cell one cell even though it contains a comma.
    assert len(parsed[0]) == len(parsed[1]) == len(CSV_HEADER)


# ---------------------------------------------------------------------------
# Ground truth
# ---------------------------------------------------------------------------


def test_ground_truth_orders_forbidden_not_found_conflict_and_ok(
    client: httpx.Client,
) -> None:
    unknown = str(uuid.uuid4())
    # 403 first: an ordinary request learns nothing, not even whether the id exists.
    assert _error(client.get(f"/sessions/{unknown}/ground-truth"), 403, "FORBIDDEN")
    assert _error(
        client.get(f"/sessions/{unknown}/ground-truth", headers={"X-Evaluator-Token": "wrong"}),
        403,
        "FORBIDDEN",
    )
    auth = {"X-Evaluator-Token": TOKEN}
    assert _error(client.get(f"/sessions/{unknown}/ground-truth", headers=auth), 404, "NOT_FOUND")

    session = _new_session(client, scenario="healthy", speed="instant")
    # Authorised but active: 409, before any truth is read.
    assert _error(
        client.get(f"/sessions/{session['id']}/ground-truth", headers=auth), 409, "CONFLICT"
    )
    _start(client, session["id"])
    wait_state = client.get(f"/sessions/{session['id']}/ground-truth", headers=auth)
    assert wait_state.status_code in (409, 200)

    _wait_for(
        client,
        session["id"],
        lambda s: s["runner_state"] == "FINISHED",
        timeout=90,
        what="the healthy session to finish",
    )
    answer = client.get(f"/sessions/{session['id']}/ground-truth", headers=auth)
    assert answer.status_code == 200, answer.text
    assert answer.headers["cache-control"] == "no-store"
    body = answer.json()
    assert set(body) == {
        "session_id",
        "scenario_slug",
        "scenario_title",
        "seed",
        "config",
        "internal_outcome",
        "failure_reason",
        "installed_version",
        "transitions",
    }
    assert body["session_id"] == session["id"]
    assert body["scenario_slug"] == "healthy"
    assert body["scenario_title"] == "01 Healthy"
    assert body["seed"] == 1
    assert isinstance(body["config"], dict)
    assert body["config"]["seed"] == 1
    assert body["internal_outcome"] == "COMPLETED"
    assert body["failure_reason"] is None
    assert body["installed_version"] == "SYN-1.5.0"
    assert isinstance(body["transitions"], list) and body["transitions"]
    for transition in body["transitions"]:
        assert set(transition) == {"event_id", "sim_ms", "from_stage", "to_stage", "reason"}
    # The evaluator's event numbers are the internal ones, not the public 1..N.
    assert max(t["event_id"] for t in body["transitions"]) >= len(body["transitions"])

    # A cancelled session is finished for the evaluator too. The completed session
    # moved the seeded vehicle to the target version, so this one names another target.
    cancelled = _new_session(client, scenario="healthy", speed=1, target_version="SYN-1.6.0")
    _start(client, cancelled["id"])
    cancel = client.post(f"/sessions/{cancelled['id']}/cancel")
    assert cancel.status_code == 200, cancel.text
    gone = client.get(f"/sessions/{cancelled['id']}/ground-truth", headers=auth)
    assert gone.status_code == 200, gone.text
    assert gone.json()["session_id"] == cancelled["id"]
    assert gone.json()["internal_outcome"] in (
        "PENDING",
        "CANCELLED",
        "COMPLETED",
        "FAILED",
        "UNCONFIRMED",
    )


def test_ground_truth_is_always_403_when_the_setting_is_absent(
    monkeypatch: pytest.MonkeyPatch, comparison_urls: support.DatabaseUrls
) -> None:
    monkeypatch.delenv("OTA_EVALUATOR_TOKEN", raising=False)

    async def call() -> httpx.Response:
        async with _report_only_app(comparison_urls, evaluator_token=None) as app:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
                return await http.get(
                    f"/api/v1/sessions/{uuid.uuid4()}/ground-truth",
                    headers={"X-Evaluator-Token": TOKEN},
                )

    response = asyncio.run(call())
    assert response.status_code == 403, response.text
    assert response.json()["code"] == "FORBIDDEN"
    assert "details" in response.json()


# ---------------------------------------------------------------------------
# Restart at the barrier
# ---------------------------------------------------------------------------


def test_restart_at_the_barrier_changes_nothing_and_resume_goes_on(
    client: httpx.Client,
    comparison_server: support.ApiServer,
    comparison_urls: support.DatabaseUrls,
) -> None:
    bundle = _start_bundle(client, comparison_urls, speed=120)
    ids = bundle["session_ids"]
    for session_id in ids:
        _start(client, session_id)
    for session_id in ids:
        _wait_for(
            client,
            session_id,
            lambda s: (
                s["runner_state"] == "OPERATOR_PAUSED"
                and s["pause_reason"] == "BARRIER"
                and s["sim_ms"] == 640_000
            ),
            timeout=60,
            what="the barrier pause",
        )

    before_states = {session_id: _get_session(client, session_id) for session_id in ids}
    before_reports = {
        session_id: client.get(f"/sessions/{session_id}/report").json() for session_id in ids
    }
    before_barrier = {
        session_id: before_reports[session_id]["content"]["at_barrier"] for session_id in ids
    }

    # Restart the server on the same port: the paused sessions must not change.
    comparison_server.stop()
    fresh = _start_comparison_server(
        comparison_urls, comparison_server.log_path, port=comparison_server.port
    )
    comparison_server.process = fresh.process
    comparison_server.log_handle = fresh.log_handle

    for session_id in ids:
        state = _get_session(client, session_id)
        assert state["runner_state"] == "OPERATOR_PAUSED"
        assert state["pause_reason"] == "BARRIER"
        assert state["sim_ms"] == 640_000
        assert state["last_event_id"] == before_states[session_id]["last_event_id"]

        report = client.get(f"/sessions/{session_id}/report").json()
        assert report["content_sha256"] == before_reports[session_id]["content_sha256"]
        assert report["content"]["at_barrier"] == before_barrier[session_id]
        events = _all_events(client, session_id)
        barrier_events = [
            event
            for event in events
            if event["event_type"] == "SESSION_PAUSED"
            and event["payload"].get("reason") == "BARRIER"
        ]
        assert len(barrier_events) == 1

    # Resume after the restart: the clocks go on and the barrier stops nobody again.
    for session_id in ids:
        resumed = client.post(f"/sessions/{session_id}/resume")
        assert resumed.status_code == 200, resumed.text
    for session_id in ids:
        _wait_for(
            client,
            session_id,
            lambda s: s["sim_ms"] > 640_000 or s["runner_state"] in ("FINISHED", "CANCELLED"),
            timeout=30,
            what="the resumed tick past the barrier",
        )
        _wait_for(
            client,
            session_id,
            lambda s: s["runner_state"] in ("FINISHED", "CANCELLED"),
            timeout=90,
            what="the resumed session to end",
        )
        events = _all_events(client, session_id)
        assert (
            len(
                [
                    event
                    for event in events
                    if event["event_type"] == "SESSION_PAUSED"
                    and event["payload"].get("reason") == "BARRIER"
                ]
            )
            == 1
        )
        final = client.get(f"/sessions/{session_id}/report").json()["content"]
        assert final["cutoff_sim_ms"] > 640_000
        assert final["at_barrier"] == before_barrier[session_id]


# ---------------------------------------------------------------------------
# Report worker, evaluator settings, bundle order and barrier rules
# ---------------------------------------------------------------------------


def test_truth_is_closed_for_absent_and_empty_evaluator_settings(
    comparison_urls: support.DatabaseUrls,
) -> None:
    """No header, an empty header or any value: always 403 without a configured token."""

    async def scenario(expected: str | None) -> list[httpx.Response]:
        async with _report_only_app(comparison_urls, evaluator_token=expected) as app:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://in-process") as http:
                answers = []
                for headers in (
                    {},
                    {"X-Evaluator-Token": ""},
                    {"X-Evaluator-Token": "any-value"},
                    {"X-Evaluator-Token": TOKEN},
                    {"X-Evaluator-Token": "x" * 200},
                ):
                    answers.append(
                        await http.get(
                            f"/api/v1/sessions/{uuid.uuid4()}/ground-truth", headers=headers
                        )
                    )
                return answers

    for expected in (None, ""):
        for response in asyncio.run(scenario(expected)):
            assert response.status_code == 403, response.text
            assert response.json()["code"] == "FORBIDDEN"


def test_load_settings_reads_and_validates_the_evaluator_token(
    comparison_urls: support.DatabaseUrls,
) -> None:
    base = comparison_urls.raw_env()
    assert load_settings(base).evaluator_token is None
    assert load_settings({**base, "OTA_EVALUATOR_TOKEN": ""}).evaluator_token is None
    assert load_settings({**base, "OTA_EVALUATOR_TOKEN": "Visible-ASCII_9"}).evaluator_token == (
        "Visible-ASCII_9"
    )
    for bad in ("token\n", " token", "token ", "tok\u00e9n", "tok\x00en", "tok\t", "\udcfftoken"):
        with pytest.raises(SettingsError) as caught:
            load_settings({**base, "OTA_EVALUATOR_TOKEN": bad})
        message = str(caught.value)
        assert "OTA_EVALUATOR_TOKEN" in message
        assert bad not in message
    with pytest.raises(SettingsError):
        Settings(
            app_database_url=base["OTA_DATABASE_URL"],
            technician_database_url=base["OTA_TECHNICIAN_DATABASE_URL"],
            evaluator_token="bad\ntoken",
        )


def test_an_invalid_evaluator_token_refuses_startup_not_a_500(
    comparison_urls: support.DatabaseUrls,
) -> None:
    secret = "secret-token\nvalue"
    env = support.manage_env(comparison_urls, {"OTA_EVALUATOR_TOKEN": secret})
    result = subprocess.run(
        [sys.executable, "-c", "import ota_sim.api.app"],
        cwd=support.REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    output = result.stdout + result.stderr
    assert result.returncode != 0, "a token with a line break must refuse to start"
    assert "OTA_EVALUATOR_TOKEN" in output
    assert "secret-token" not in output


def test_a_non_utf8_evaluator_token_refuses_startup_not_a_500(
    comparison_urls: support.DatabaseUrls,
) -> None:
    env = support.manage_env(comparison_urls)
    bytes_env = {os.fsencode(key): os.fsencode(value) for key, value in env.items()}
    bytes_env[b"OTA_EVALUATOR_TOKEN"] = b"secret-\xff-value"
    result = subprocess.run(
        [sys.executable, "-c", "import ota_sim.api.app"],
        cwd=support.REPO_ROOT,
        env=bytes_env,
        capture_output=True,
        timeout=60,
    )
    output = (result.stdout + result.stderr).decode("utf-8", "replace")
    assert result.returncode != 0, "a token that is not UTF-8 must refuse to start"
    assert "OTA_EVALUATOR_TOKEN" in output
    assert "secret-" not in output


def test_report_route_refuses_stored_rows_the_models_accept(
    client: httpx.Client,
    comparison_urls: support.DatabaseUrls,
    comparison_server: support.ApiServer,
) -> None:
    """A damaged stored assessment: the report models accept it, the route answers 500."""

    session = _new_session(client, scenario="actual_stall", speed="instant")
    _start(client, session["id"])
    _wait_for(
        client,
        session["id"],
        lambda s: s["runner_state"] == "FINISHED",
        timeout=120,
        what="the stall session to end",
    )
    report = client.get(f"/sessions/{session['id']}/report")
    assert report.status_code == 200, report.text
    content = report.json()["content"]

    assessments = _db(
        comparison_urls.owner_dsn,
        "SELECT public_id, payload->>'assessment' AS assessment "
        "FROM runner.session_events WHERE session_id = $1 "
        "AND event_type = 'ASSESSMENT_CHANGED' ORDER BY public_id",
        UUID(session["id"]),
    )
    assert len(assessments) >= 2
    target = next(row for row in assessments[:-1] if row["assessment"] != "NORMAL_SUPPORTED")

    # The report the route would build from the damaged row is still model-valid.
    tampered = json.loads(json.dumps(content))
    entry = next(item for item in tampered["timeline"] if item["event_id"] == target["public_id"])
    old_text = entry["text"]
    entry["text"] = old_text.replace(
        f"Assessment {target['assessment']}:", "Assessment NORMAL_SUPPORTED:", 1
    )
    assert entry["text"] != old_text
    contract.ReportContent.model_validate(tampered)

    async def damage() -> None:
        async with support.connected(comparison_urls.owner_dsn) as owner:
            await owner.execute(
                "UPDATE runner.session_events "
                "SET payload = jsonb_set(payload, '{assessment}', "
                "to_jsonb('NORMAL_SUPPORTED'::text)) "
                "WHERE session_id = $1 AND public_id = $2",
                UUID(session["id"]),
                target["public_id"],
            )

    asyncio.run(damage())
    before = comparison_server.read_log()
    response = client.get(f"/sessions/{session['id']}/report")
    body = _error(response, 500, "INTERNAL_ERROR")
    assert set(body) == {"code", "message", "request_id", "details"}
    assert "content_sha256" not in response.text
    assert content["notice"] not in response.text
    assert content["session"]["synthetic_code"] not in response.text
    assert "timeline" not in response.text
    new_log = comparison_server.read_log()[len(before) :]
    assert (
        "report verification refused: timeline: the stored assessment does not follow "
        "from its checks"
    ) in new_log


def test_several_bundles_show_the_three_cases_in_more_than_one_order(
    rules_urls: support.DatabaseUrls,
) -> None:
    support.reset_database(rules_urls)

    async def scenario() -> list[tuple[str, ...]]:
        orders = []
        async with _application_pool(rules_urls) as pool:
            for _ in range(10):
                bundle = await _make_bundle(pool, speed=60)
                orders.append(tuple(await _bundle_order(rules_urls, str(bundle.comparison_id))))
        return orders

    orders = asyncio.run(scenario())
    assert all(sorted(order) == sorted(PRESETS) for order in orders)
    assert len(set(orders)) > 1, "the three cases always came in the same order"


def test_compare_marks_different_policies_between_1_0_0_and_1_1_0(
    client: httpx.Client, comparison_urls: support.DatabaseUrls
) -> None:
    first = _new_session(client, scenario="healthy", seed=1)
    second = _new_session(client, scenario="healthy", seed=2)
    old_hash = _db(
        comparison_urls.owner_dsn,
        "SELECT hash FROM observed.diagnostic_policies WHERE version = '1.0.0'",
    )[0]["hash"]

    async def use_old_policy() -> None:
        async with support.connected(comparison_urls.owner_dsn) as owner:
            await owner.execute(
                "UPDATE runner.update_sessions SET policy_hash = $2 WHERE id = $1",
                UUID(first["id"]),
                old_hash,
            )

    asyncio.run(use_old_policy())
    response = _compare(client, [first["id"], second["id"]])
    assert response.status_code == 200, response.text
    answer = response.json()
    assert [item["policy"]["version"] for item in answer["items"]] == ["1.0.0", "1.1.0"]
    assert answer["items"][0]["policy"]["hash"] == old_hash
    assert "DIFFERENT_POLICIES" in answer["notices"]
    assert "DIFFERENT_VIRTUAL_TIMES" not in answer["notices"]


def test_report_work_is_one_worker_thread_and_keeps_the_event_loop_responsive(
    client: httpx.Client,
    comparison_urls: support.DatabaseUrls,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A report's models, check, hash and HTML run off the loop; only one runs at once."""

    sessions = [_new_session(client, scenario="healthy", seed=index + 1) for index in range(2)]
    ids = [str(session["id"]) for session in sessions]
    entered = threading.Event()
    release = threading.Event()
    main_thread = threading.get_ident()
    state: dict[str, Any] = {"active": 0, "max": 0, "threads": [], "html_threads": []}
    guard = threading.Lock()
    original_build = report_routes._build_report
    original_html = report_routes.render_report_html

    def gated_build(material: Any, *, as_html: bool = False) -> Any:
        with guard:
            state["active"] += 1
            state["max"] = max(state["max"], state["active"])
            state["threads"].append(threading.get_ident())
            first = len(state["threads"]) == 1
        if first:
            entered.set()
            if not release.wait(5.0):
                raise AssertionError("the report worker was never released")
        try:
            return original_build(material, as_html=as_html)
        finally:
            with guard:
                state["active"] -= 1

    def watched_html(report: Any) -> str:
        with guard:
            state["html_threads"].append(threading.get_ident())
        return original_html(report)

    monkeypatch.setattr(report_routes, "_build_report", gated_build)
    monkeypatch.setattr(report_routes, "render_report_html", watched_html)

    async def scenario() -> None:
        async with _report_only_app(comparison_urls) as app:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://in-process") as http:
                first = asyncio.create_task(
                    http.get(f"/api/v1/sessions/{ids[0]}/report", params={"format": "html"})
                )
                assert await asyncio.to_thread(entered.wait, 5.0), "the worker never started"
                live_started = time.monotonic()
                live = await asyncio.wait_for(http.get("/api/v1/health/live"), timeout=2.0)
                assert live.status_code == 200
                assert time.monotonic() - live_started < 1.0, "the event loop was held up"
                second = asyncio.create_task(http.get(f"/api/v1/sessions/{ids[1]}/report"))
                await asyncio.sleep(0.25)
                with guard:
                    assert state["active"] == 1, "a second report entered the worker at once"
                    assert state["max"] == 1
                    assert len(state["threads"]) == 1
                release.set()
                first_response, second_response = await asyncio.wait_for(
                    asyncio.gather(first, second), timeout=20.0
                )
                assert first_response.status_code == 200, first_response.text[:300]
                assert second_response.status_code == 200, second_response.text[:300]
                assert first_response.text.startswith("<!doctype html>")
                with guard:
                    assert state["max"] == 1
                    assert len(state["threads"]) == 2
                    assert main_thread not in state["threads"]
                    assert state["html_threads"] and main_thread not in state["html_threads"]
                second_body = second_response.json()
                assert second_body["content_sha256"] == _digest(second_body["content"])
                fresh_html = (await http.get(f"/api/v1/sessions/{ids[0]}/report")).json()
                fresh_json = (await http.get(f"/api/v1/sessions/{ids[1]}/report")).json()
                assert fresh_html["content_sha256"] in first_response.text
                assert fresh_json["content_sha256"] == second_body["content_sha256"]
                assert fresh_html["content_sha256"] != second_body["content_sha256"]
                with guard:
                    assert state["max"] == 1

    asyncio.run(scenario())


def test_barrier_respects_the_event_budget_and_reserves_the_last_row(
    rules_urls: support.DatabaseUrls,
) -> None:
    support.reset_database(rules_urls)
    barrier = 5_000

    async def scenario() -> None:
        async with _application_pool(rules_urls) as pool:
            epoch = await _ownership_epoch(rules_urls)

            # In unlimited room the barrier pause is row P and the tick ends there.
            first = await _make_bundle(pool, speed=60)
            await _set_barrier(rules_urls, str(first.comparison_id), barrier)
            first_slug = (await _bundle_order(rules_urls, str(first.comparison_id)))[0]
            loaded = await start_session_transaction(
                pool, session_id=first.session_ids[0], owner_epoch=epoch, limits=Limits()
            )
            runtime = loaded.runtime
            assert runtime is not None
            for _ in range(20):
                if (await commit_next_tick(pool, runtime, limits=Limits())).finished:
                    break
            else:
                raise AssertionError("the barrier was never reached")
            at_barrier = await _runner_state(rules_urls, str(first.session_ids[0]))
            assert at_barrier["runner_state"] == "OPERATOR_PAUSED"
            assert at_barrier["pause_reason"] == "BARRIER"
            assert at_barrier["sim_ms"] == barrier
            pause_row = int(at_barrier["last_event_id"])
            events = await _public_events(rules_urls, str(first.session_ids[0]))
            assert events[-1]["event_type"] == "SESSION_PAUSED"
            assert events[-1]["payload"]["reason"] == "BARRIER"

            # N = P + 1: the barrier pause takes N-1; RESOURCE_LIMIT takes the reserved row N.
            second = await _make_bundle(pool, speed=60)
            await _set_barrier(rules_urls, str(second.comparison_id), barrier)
            second_order = await _bundle_order(rules_urls, str(second.comparison_id))
            sid = second.session_ids[second_order.index(first_slug)]
            limits = Limits(max_event_rows=pause_row + 1)
            loaded = await start_session_transaction(
                pool, session_id=sid, owner_epoch=epoch, limits=limits
            )
            runtime = loaded.runtime
            assert runtime is not None
            for _ in range(20):
                if (await commit_next_tick(pool, runtime, limits=limits)).finished:
                    break
            else:
                raise AssertionError("the barrier was never reached")
            events = await _public_events(rules_urls, str(sid))
            assert [event["event_type"] for event in events[-2:]] == [
                "SESSION_PAUSED",
                "RESOURCE_LIMIT",
            ]
            assert events[-2]["payload"]["reason"] == "BARRIER"
            assert [event["sim_ms"] for event in events[-2:]] == [barrier, barrier]
            state = await _runner_state(rules_urls, str(sid))
            assert state["runner_state"] == "FINISHED"
            assert state["stop_reason"] == "RESOURCE_LIMIT"
            assert state["pause_reason"] is None
            assert state["last_event_id"] == pause_row + 1
            assert state["last_event_id"] == limits.max_event_rows
            assert sum(event["event_type"] == "SESSION_FINISHED" for event in events) == 0

            # N = P at the barrier second: the only free row is the reserved one, so
            # the barrier pause is not written and RESOURCE_LIMIT takes that row.
            third = await _make_bundle(pool, speed=60)
            await _set_barrier(rules_urls, str(third.comparison_id), barrier)
            third_order = await _bundle_order(rules_urls, str(third.comparison_id))
            sid = third.session_ids[third_order.index(first_slug)]
            loaded = await start_session_transaction(
                pool, session_id=sid, owner_epoch=epoch, limits=Limits()
            )
            runtime = loaded.runtime
            assert runtime is not None
            for _ in range(barrier // 1000):
                assert (await commit_next_tick(pool, runtime, limits=Limits())).finished is False
            state = await _runner_state(rules_urls, str(sid))
            assert state["last_event_id"] == pause_row - 1
            written = await commit_next_tick(pool, runtime, limits=Limits(max_event_rows=pause_row))
            assert written.finished is True
            events = await _public_events(rules_urls, str(sid))
            assert not [event for event in events if event["event_type"] == "SESSION_PAUSED"]
            assert events[-1]["event_type"] == "RESOURCE_LIMIT"
            assert events[-1]["sim_ms"] == barrier
            state = await _runner_state(rules_urls, str(sid))
            assert state["runner_state"] == "FINISHED"
            assert state["stop_reason"] == "RESOURCE_LIMIT"
            assert state["last_event_id"] == pause_row
            assert state["last_event_id"] == pause_row  # the reserved row is RESOURCE_LIMIT
            assert state["sim_ms"] == barrier
            assert sum(event["event_type"] == "SESSION_FINISHED" for event in events) == 0

    asyncio.run(scenario())


def test_barrier_second_is_read_once_at_start_or_load_not_on_every_tick(
    rules_urls: support.DatabaseUrls,
) -> None:
    support.reset_database(rules_urls)
    barrier = 5_000

    async def scenario() -> None:
        async with _application_pool(rules_urls) as pool:
            epoch = await _ownership_epoch(rules_urls)
            bundle = await _make_bundle(pool, speed=60)
            await _set_barrier(rules_urls, str(bundle.comparison_id), barrier)
            sid = bundle.session_ids[0]
            loaded = await start_session_transaction(
                pool, session_id=sid, owner_epoch=epoch, limits=Limits()
            )
            runtime = loaded.runtime
            assert runtime is not None
            assert runtime.barrier_sim_ms == barrier
            statements: list[str] = []

            def record(
                conn: Any,
                cursor: Any,
                statement: str,
                parameters: Any,
                context: Any,
                executemany: Any,
            ) -> None:
                statements.append(statement)

            engine = pool.engine.sync_engine
            sqlalchemy_event.listen(engine, "before_cursor_execute", record)
            try:
                for _ in range(barrier // 1000):
                    assert (
                        await commit_next_tick(pool, runtime, limits=Limits())
                    ).finished is False
                assert runtime.runner.sim_ms == barrier
                # Not one barrier query and no earlier-stop question before that second.
                assert not [s for s in statements if "comparison_sessions" in s]
                assert not [s for s in statements if "payload->>'reason' = 'BARRIER'" in s]
                assert (await commit_next_tick(pool, runtime, limits=Limits())).finished is True
            finally:
                sqlalchemy_event.remove(engine, "before_cursor_execute", record)
            assert not [s for s in statements if "comparison_sessions" in s]
            assert sum("payload->>'reason' = 'BARRIER'" in s for s in statements) == 1
            state = await _runner_state(rules_urls, str(sid))
            assert state["runner_state"] == "OPERATOR_PAUSED"
            assert state["pause_reason"] == "BARRIER"
            assert state["sim_ms"] == barrier

            # After a resume the runtime is loaded again: the barrier comes with the
            # load, and the ticks past the barrier query neither it nor the pause.
            resumed = await resume_session_transaction(
                pool, session_id=sid, owner_epoch=epoch, limits=Limits()
            )
            assert resumed.state.value == "RUNNING"
            loaded = await load_runtime(pool, sid, expected_epoch=epoch)
            assert loaded.runtime is not None
            runtime = loaded.runtime
            assert runtime.barrier_sim_ms == barrier
            statements.clear()
            sqlalchemy_event.listen(engine, "before_cursor_execute", record)
            try:
                # The first resumed tick is still in the barrier second: it asks the
                # earlier-stop question once, sees the stored pause and goes on.
                assert (await commit_next_tick(pool, runtime, limits=Limits())).finished is False
                after_barrier_second = len(statements)
                for _ in range(2):
                    assert (
                        await commit_next_tick(pool, runtime, limits=Limits())
                    ).finished is False
            finally:
                sqlalchemy_event.remove(engine, "before_cursor_execute", record)
            assert runtime.runner.sim_ms == barrier + 3000
            assert not [s for s in statements if "comparison_sessions" in s]
            earlier_stop = [s for s in statements if "payload->>'reason' = 'BARRIER'" in s]
            assert len(earlier_stop) == 1
            assert not [
                s
                for s in statements[after_barrier_second:]
                if "payload->>'reason' = 'BARRIER'" in s
            ]
            events = await _public_events(rules_urls, str(sid))
            assert sum(event["event_type"] == "SESSION_PAUSED" for event in events) == 1

    asyncio.run(scenario())
