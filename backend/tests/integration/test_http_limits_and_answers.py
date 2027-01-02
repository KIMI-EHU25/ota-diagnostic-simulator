"""Request body limits and bounded command answers at the HTTP boundary.

Every route, with or without a body, accepts at most 64 KiB of request content and
refuses one byte more with 413 ``PAYLOAD_TOO_LARGE``. The five control commands
answer within ten seconds even when all three technician connections are held: the
change is committed, the answer is read through the technician pool, and the retry
is a safe no-op. The OpenAPI document lists every answer of every route and method.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import http.client
import json
import re
import signal
import socket
import struct
import subprocess
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

import asyncpg
import httpx
import pytest
from sqlalchemy import text

from ota_sim.api import writes
from ota_sim.api.errors import (
    MAX_REQUEST_BODY_BYTES,
    RequestBodyLimitMiddleware,
    SafeApiMiddleware,
)
from ota_sim.persistence.pools import ApplicationPool, TechnicianPool
from ota_sim.persistence.settings import Settings, load_settings
from ota_sim.runner.clock import ManualClock
from ota_sim.runner.config import (
    COMMAND_ANSWER_TIMEOUT_SECONDS,
    COMMAND_TIMEOUT_SECONDS,
    LIMIT_LOCK_KEY,
)

from . import support
from .support import DatabaseUrls, assert_error

pytestmark = pytest.mark.integration

LIMIT = 65536
COMMANDS: tuple[str, ...] = ("start", "pause", "resume", "cancel", "speed")
TARGET_VERSION = "SYN-1.5.0"


# --------------------------------------------------------------------------------------
# The documented answers, written out literally (not imported from the application)
# --------------------------------------------------------------------------------------

SUCCESSFUL = "Successful Response"
VALIDATION = "Malformed input, bad cursor or a reference that does not exist."
INTERNAL = "Unexpected server error."
UNAVAILABLE = "Database unavailable or the schema is not at the expected revision."
NOT_FOUND = "Resource not found."
DUPLICATE_RESOURCE = "Resource already exists."
SESSION_STATE_CONFLICT = (
    "The session state does not allow this command; details name the state and allowed commands."
)
STORED_SESSION_LIMIT = "The stored-session limit is reached; nothing is stored."
LIVE_SESSION_LIMIT = "The live-session limit is reached; the state is unchanged."
PAYLOAD_TOO_LARGE = "The request body exceeds the 65536-byte limit."
REQUEST_TIMEOUT = "The request body was not received within 10 seconds."
# The new routes document the contract Problem shape and its wording; the earlier
# routes keep the wording they had.
UNKNOWN_ID = "Unknown id."
STATE_CONFLICT = "The state or an earlier request does not allow this; details say why."
LIMIT_REACHED = "A limit is reached; details name limit, value, current number and what to do."
CONTRACT_TIMEOUT = "The body was not complete within 10 s; nothing was done."
CONTRACT_TOO_LARGE = "Body above 64 KiB."
CONTRACT_VALIDATION = "Malformed input."
CONTRACT_INTERNAL = "Unexpected error."
CONTRACT_UNAVAILABLE = (
    "The database or the ownership is not available; for a command the change may "
    "have been stored, repeating is safe."
)
# The comparison/report/truth routes keep the earlier wording with "The database is".
R14_UNAVAILABLE = "The database is unavailable or its schema is not at the expected revision."
NEW_SESSION_UNAVAILABLE = (
    "The database is unavailable, its schema is not at the expected revision, or the default "
    "policy is missing (`DEFAULT_POLICY_MISSING`: run `python -m ota_sim.manage seed`)."
)

EXPECTED_ANSWERS: dict[tuple[str, str], dict[str, str]] = {
    ("/api/v1/health/live", "get"): {
        "200": SUCCESSFUL,
        "413": PAYLOAD_TOO_LARGE,
    },
    ("/api/v1/health/ready", "get"): {
        "200": SUCCESSFUL,
        "413": PAYLOAD_TOO_LARGE,
        "503": NEW_SESSION_UNAVAILABLE,
    },
    ("/api/v1/vehicles", "get"): {
        "200": SUCCESSFUL,
        "413": PAYLOAD_TOO_LARGE,
        "422": VALIDATION,
        "500": INTERNAL,
        "503": UNAVAILABLE,
    },
    ("/api/v1/vehicles", "post"): {
        "201": SUCCESSFUL,
        "409": DUPLICATE_RESOURCE,
        "413": PAYLOAD_TOO_LARGE,
        "422": VALIDATION,
        "500": INTERNAL,
        "503": UNAVAILABLE,
    },
    ("/api/v1/vehicles/{vehicle_id}", "get"): {
        "200": SUCCESSFUL,
        "404": NOT_FOUND,
        "413": PAYLOAD_TOO_LARGE,
        "422": VALIDATION,
        "500": INTERNAL,
        "503": UNAVAILABLE,
    },
    ("/api/v1/scenarios", "get"): {
        "200": SUCCESSFUL,
        "413": PAYLOAD_TOO_LARGE,
        "422": VALIDATION,
        "500": INTERNAL,
        "503": UNAVAILABLE,
    },
    ("/api/v1/scenarios/{scenario_id}", "get"): {
        "200": SUCCESSFUL,
        "404": NOT_FOUND,
        "413": PAYLOAD_TOO_LARGE,
        "422": VALIDATION,
        "500": INTERNAL,
        "503": UNAVAILABLE,
    },
    ("/api/v1/overview", "get"): {
        "200": SUCCESSFUL,
        "413": PAYLOAD_TOO_LARGE,
        "422": VALIDATION,
        "500": INTERNAL,
        "503": UNAVAILABLE,
    },
    ("/api/v1/sessions", "get"): {
        "200": SUCCESSFUL,
        "413": PAYLOAD_TOO_LARGE,
        "422": VALIDATION,
        "500": INTERNAL,
        "503": UNAVAILABLE,
    },
    ("/api/v1/sessions", "post"): {
        "201": SUCCESSFUL,
        "413": PAYLOAD_TOO_LARGE,
        "422": VALIDATION,
        "429": STORED_SESSION_LIMIT,
        "500": INTERNAL,
        "503": NEW_SESSION_UNAVAILABLE,
    },
    ("/api/v1/sessions/{session_id}", "get"): {
        "200": SUCCESSFUL,
        "404": NOT_FOUND,
        "413": PAYLOAD_TOO_LARGE,
        "422": VALIDATION,
        "500": INTERNAL,
        "503": UNAVAILABLE,
    },
    ("/api/v1/sessions/{session_id}/start", "post"): {
        "200": SUCCESSFUL,
        "404": NOT_FOUND,
        "409": SESSION_STATE_CONFLICT,
        "413": PAYLOAD_TOO_LARGE,
        "422": VALIDATION,
        "429": LIVE_SESSION_LIMIT,
        "500": INTERNAL,
        "503": UNAVAILABLE,
    },
    ("/api/v1/sessions/{session_id}/pause", "post"): {
        "200": SUCCESSFUL,
        "404": NOT_FOUND,
        "409": SESSION_STATE_CONFLICT,
        "413": PAYLOAD_TOO_LARGE,
        "422": VALIDATION,
        "500": INTERNAL,
        "503": UNAVAILABLE,
    },
    ("/api/v1/sessions/{session_id}/resume", "post"): {
        "200": SUCCESSFUL,
        "404": NOT_FOUND,
        "409": SESSION_STATE_CONFLICT,
        "413": PAYLOAD_TOO_LARGE,
        "422": VALIDATION,
        "429": LIVE_SESSION_LIMIT,
        "500": INTERNAL,
        "503": UNAVAILABLE,
    },
    ("/api/v1/sessions/{session_id}/cancel", "post"): {
        "200": SUCCESSFUL,
        "404": NOT_FOUND,
        "409": SESSION_STATE_CONFLICT,
        "413": PAYLOAD_TOO_LARGE,
        "422": VALIDATION,
        "500": INTERNAL,
        "503": UNAVAILABLE,
    },
    ("/api/v1/sessions/{session_id}/speed", "patch"): {
        "200": SUCCESSFUL,
        "404": NOT_FOUND,
        "409": SESSION_STATE_CONFLICT,
        "413": PAYLOAD_TOO_LARGE,
        "422": VALIDATION,
        "500": INTERNAL,
        "503": UNAVAILABLE,
    },
    ("/api/v1/sessions/{session_id}/diagnostics", "get"): {
        "200": SUCCESSFUL,
        "404": UNKNOWN_ID,
        "413": CONTRACT_TOO_LARGE,
        "422": CONTRACT_VALIDATION,
        "500": CONTRACT_INTERNAL,
        "503": CONTRACT_UNAVAILABLE,
    },
    ("/api/v1/sessions/{session_id}/events", "get"): {
        "200": SUCCESSFUL,
        "404": UNKNOWN_ID,
        "413": CONTRACT_TOO_LARGE,
        "422": CONTRACT_VALIDATION,
        "500": CONTRACT_INTERNAL,
        "503": CONTRACT_UNAVAILABLE,
    },
    ("/api/v1/sessions/{session_id}/telemetry", "get"): {
        "200": "JSON page, or with format=csv the whole history as UTF-8 CSV",
        "404": UNKNOWN_ID,
        "413": CONTRACT_TOO_LARGE,
        "422": CONTRACT_VALIDATION,
        "500": CONTRACT_INTERNAL,
        "503": CONTRACT_UNAVAILABLE,
    },
    ("/api/v1/sessions/{session_id}/stream", "get"): {
        "200": "Messages session_event, state, clock, keepalive, resync, end.",
        "204": "The session has ended and nothing is left after the cursor.",
        "404": UNKNOWN_ID,
        "413": CONTRACT_TOO_LARGE,
        "422": CONTRACT_VALIDATION,
        "429": LIMIT_REACHED,
        "500": CONTRACT_INTERNAL,
        "503": CONTRACT_UNAVAILABLE,
    },
    ("/api/v1/sessions/compare", "get"): {
        "200": SUCCESSFUL,
        "404": UNKNOWN_ID,
        "413": CONTRACT_TOO_LARGE,
        "422": CONTRACT_VALIDATION,
        "500": CONTRACT_INTERNAL,
        "503": R14_UNAVAILABLE,
    },
    ("/api/v1/comparisons/50", "post"): {
        "200": "The same key and body again: the first answer.",
        "201": SUCCESSFUL,
        "409": STATE_CONFLICT,
        "413": CONTRACT_TOO_LARGE,
        "422": CONTRACT_VALIDATION,
        "429": LIMIT_REACHED,
        "500": CONTRACT_INTERNAL,
        "503": NEW_SESSION_UNAVAILABLE,
    },
    ("/api/v1/sessions/{session_id}/report", "get"): {
        "200": "JSON, or with format=html one self-contained page",
        "404": UNKNOWN_ID,
        "413": CONTRACT_TOO_LARGE,
        "422": CONTRACT_VALIDATION,
        "500": CONTRACT_INTERNAL,
        "503": R14_UNAVAILABLE,
    },
    ("/api/v1/sessions/{session_id}/ground-truth", "get"): {
        "200": SUCCESSFUL,
        "403": "Evaluator access is required.",
        "404": UNKNOWN_ID,
        "409": STATE_CONFLICT,
        "413": CONTRACT_TOO_LARGE,
        "422": CONTRACT_VALIDATION,
        "500": CONTRACT_INTERNAL,
        "503": R14_UNAVAILABLE,
    },
}

# The new technician routes use the contract's Problem model and wording.
_CONTRACT_PROBLEM_ROUTES = {
    ("/api/v1/sessions/{session_id}/diagnostics", "get"),
    ("/api/v1/sessions/{session_id}/events", "get"),
    ("/api/v1/sessions/{session_id}/telemetry", "get"),
    ("/api/v1/sessions/{session_id}/stream", "get"),
}

# The new routes use the contract wording for the body deadline as well.
_CONTRACT_TIMEOUT_ROUTES = _CONTRACT_PROBLEM_ROUTES | {
    ("/api/v1/sessions/compare", "get"),
    ("/api/v1/comparisons/50", "post"),
    ("/api/v1/sessions/{session_id}/report", "get"),
    ("/api/v1/sessions/{session_id}/ground-truth", "get"),
}

# The body-receive deadline exists on every route, exactly where the 413 does.
for _key, _answers in EXPECTED_ANSWERS.items():
    _answers["408"] = CONTRACT_TIMEOUT if _key in _CONTRACT_TIMEOUT_ROUTES else REQUEST_TIMEOUT

SUCCESS_SCHEMAS: dict[tuple[str, str], str] = {
    ("/api/v1/health/live", "get"): "LiveOut",
    ("/api/v1/health/ready", "get"): "ReadyOut",
    ("/api/v1/vehicles", "get"): "VehicleList",
    ("/api/v1/vehicles", "post"): "VehicleOut",
    ("/api/v1/vehicles/{vehicle_id}", "get"): "VehicleOut",
    ("/api/v1/scenarios", "get"): "ScenarioList",
    ("/api/v1/scenarios/{scenario_id}", "get"): "ScenarioOut",
    ("/api/v1/overview", "get"): "Overview",
    ("/api/v1/sessions", "get"): "SessionList",
    ("/api/v1/sessions", "post"): "SessionOut",
    ("/api/v1/sessions/{session_id}", "get"): "SessionOut",
    ("/api/v1/sessions/{session_id}/start", "post"): "SessionOut",
    ("/api/v1/sessions/{session_id}/pause", "post"): "SessionOut",
    ("/api/v1/sessions/{session_id}/resume", "post"): "SessionOut",
    ("/api/v1/sessions/{session_id}/cancel", "post"): "SessionOut",
    ("/api/v1/sessions/{session_id}/speed", "patch"): "SessionOut",
    ("/api/v1/sessions/{session_id}/diagnostics", "get"): "Snapshot",
    ("/api/v1/sessions/{session_id}/events", "get"): "EventPage",
    ("/api/v1/sessions/{session_id}/telemetry", "get"): "TelemetryPage",
    # The stream's 200 is text/event-stream and its 204 has no content: both are
    # checked apart from the JSON answers below, never as a SUCCESS_SCHEMAS ref.
    ("/api/v1/sessions/{session_id}/stream", "get"): "EventStream",
    ("/api/v1/sessions/compare", "get"): "Comparison",
    ("/api/v1/comparisons/50", "post"): "BundleOut",
    ("/api/v1/sessions/{session_id}/report", "get"): "Report",
    ("/api/v1/sessions/{session_id}/ground-truth", "get"): "GroundTruth",
}

_LIVE_LIMIT_ROUTES = {
    ("/api/v1/sessions", "post"),
    ("/api/v1/sessions/{session_id}/start", "post"),
    ("/api/v1/sessions/{session_id}/resume", "post"),
    ("/api/v1/sessions/{session_id}/stream", "get"),
    ("/api/v1/comparisons/50", "post"),
}
_COMMAND_ROUTES = {
    ("/api/v1/sessions/{session_id}/start", "post"),
    ("/api/v1/sessions/{session_id}/pause", "post"),
    ("/api/v1/sessions/{session_id}/resume", "post"),
    ("/api/v1/sessions/{session_id}/cancel", "post"),
    ("/api/v1/sessions/{session_id}/speed", "patch"),
}


def _operation_keys(spec: dict[str, Any]) -> set[tuple[str, str]]:
    methods = {"get", "put", "post", "delete", "options", "head", "patch", "trace"}
    return {
        (path, method)
        for path, operations in spec["paths"].items()
        for method in operations
        if method in methods
    }


# --------------------------------------------------------------------------------------
# Body construction and raw HTTP clients
# --------------------------------------------------------------------------------------


def _padded_json(payload: dict[str, Any], *, size: int) -> bytes:
    """A valid JSON object padded with trailing spaces to exactly ``size`` bytes."""

    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    assert len(raw) <= size, (len(raw), size)
    return raw + b" " * (size - len(raw))


def _vehicle_payload(code: str) -> dict[str, str]:
    return {
        "synthetic_code": code,
        "profile": "synthetic-sedan-lr-v1",
        "last_confirmed_version": "SYN-1.4.0",
    }


def _raw_http_request(
    base_url: str,
    method: str,
    path: str,
    *,
    content_length: int,
    small_body: bytes = b"",
) -> tuple[int, dict[str, str], bytes, float]:
    """Send one request declaring ``content_length`` but writing only ``small_body``.

    Returns status, lower-case headers, the raw response body and the seconds from
    sending the headers to reading the whole response.
    """

    parsed = urlsplit(base_url)
    assert parsed.hostname is not None and parsed.port is not None
    connection = http.client.HTTPConnection(parsed.hostname, parsed.port, timeout=15.0)
    try:
        connection.putrequest(method, path, skip_accept_encoding=True)
        connection.putheader("Content-Type", "application/json")
        connection.putheader("Content-Length", str(content_length))
        connection.endheaders()
        if small_body:
            connection.send(small_body)
        started = time.monotonic()
        response = connection.getresponse()
        raw = response.read()
        elapsed = time.monotonic() - started
        headers = {name.lower(): value for name, value in response.getheaders()}
        return response.status, headers, raw, elapsed
    finally:
        connection.close()


# --------------------------------------------------------------------------------------
# 64 KiB request body limit
# --------------------------------------------------------------------------------------


def test_every_openapi_route_and_method_rejects_a_body_one_byte_over_the_limit(
    api_server: support.ApiServer,
    api_client: httpx.Client,
) -> None:
    spec = httpx.get(api_server.base_url + "/openapi.json", timeout=30.0).json()
    operations = _operation_keys(spec)
    assert operations == set(EXPECTED_ANSWERS), sorted(operations)

    sentinel = support.new_sentinel("SENT")
    oversized = _padded_json(_vehicle_payload(f"SYN-{sentinel}"), size=LIMIT + 1)
    assert len(oversized) == LIMIT + 1

    for path, method in sorted(operations):
        concrete = re.sub(r"\{[^}]+\}", str(uuid.uuid4()), path)
        relative = concrete.removeprefix("/api/v1")
        response = api_client.request(
            method,
            relative,
            content=oversized,
            headers={"Content-Type": "application/json"},
        )
        body = assert_error(response, 413, "PAYLOAD_TOO_LARGE")
        assert body["details"] == {"limit": LIMIT}, (path, method, body["details"])
        assert "65536" in body["message"] and "limit" in body["message"].lower(), body["message"]
        assert response.headers["X-Request-ID"] == body["request_id"]
        assert sentinel not in response.text, (path, method, "the request body was echoed")
        assert sentinel not in support.header_text(response), (path, method, "echo in headers")

    time.sleep(0.1)
    assert sentinel not in api_server.read_log(), "an oversized request body reached the server log"


def test_a_json_body_of_exactly_the_limit_is_accepted(api_client: httpx.Client) -> None:
    code = support.new_vehicle_code()
    body = _padded_json(_vehicle_payload(code), size=LIMIT)
    assert len(body) == LIMIT
    assert body.endswith(b" ")

    response = api_client.post(
        "/vehicles", content=body, headers={"Content-Type": "application/json"}
    )
    assert response.status_code == 201, response.text[:500]
    created = response.json()
    assert set(created) == support.VEHICLE_FIELDS
    assert created["synthetic_code"] == code
    assert api_client.get(f"/vehicles/{created['id']}").json() == created


def test_bodyless_routes_accept_a_body_at_the_limit(api_client: httpx.Client) -> None:
    body = b" " * LIMIT
    assert len(body) == LIMIT

    live = api_client.request("GET", "/health/live", content=body)
    assert live.status_code == 200, live.text[:300]
    assert live.json() == {"status": "alive"}

    vehicle = support.create_vehicle(api_client)
    scenario = support.scenario_id_by_slug(api_client, "healthy")
    session = support.create_session(api_client, vehicle["id"], scenario, speed=60)

    started = api_client.post(f"/sessions/{session['id']}/start", content=body)
    assert started.status_code == 200, started.text[:300]
    assert started.json()["runner_state"] == "RUNNING"

    paused = api_client.post(f"/sessions/{session['id']}/pause", content=body)
    assert paused.status_code == 200, paused.text[:300]
    assert paused.json()["runner_state"] == "OPERATOR_PAUSED"

    cancelled = api_client.post(f"/sessions/{session['id']}/cancel", content=body)
    assert cancelled.status_code == 200, cancelled.text[:300]
    assert cancelled.json()["runner_state"] == "CANCELLED"


def test_a_body_one_byte_over_the_limit_is_refused_without_echo_or_logging(
    api_server: support.ApiServer,
    api_client: httpx.Client,
) -> None:
    sentinel = support.new_sentinel("SENT")
    code = f"SYN-{sentinel}"
    body = _padded_json(_vehicle_payload(code), size=LIMIT + 1)
    assert len(body) == LIMIT + 1
    before = len(support.list_items(api_client, "/vehicles"))

    response = api_client.post(
        "/vehicles", content=body, headers={"Content-Type": "application/json"}
    )
    envelope = assert_error(response, 413, "PAYLOAD_TOO_LARGE")
    assert envelope["details"] == {"limit": 65536}
    assert "65536" in envelope["message"]
    assert "limit" in envelope["message"].lower()
    assert response.headers["X-Request-ID"] == envelope["request_id"]
    assert sentinel not in response.text
    assert sentinel not in support.header_text(response)
    assert len(support.list_items(api_client, "/vehicles")) == before

    time.sleep(0.1)
    assert sentinel not in api_server.read_log(), "the refused body reached the server log"


def test_chunked_bodies_without_content_length_are_counted_at_and_over_the_limit(
    api_server: support.ApiServer,
) -> None:
    async def chunks(body: bytes, size: int = 4096) -> AsyncIterator[bytes]:
        for offset in range(0, len(body), size):
            yield body[offset : offset + size]

    async def send(
        client: httpx.AsyncClient, method: str, path: str, body: bytes
    ) -> httpx.Response:
        request = client.build_request(
            method, path, content=chunks(body), headers={"Content-Type": "application/json"}
        )
        assert "content-length" not in request.headers, "the body must be chunked"
        assert request.headers.get("transfer-encoding") == "chunked"
        return await client.send(request)

    async def scenario() -> None:
        async with httpx.AsyncClient(base_url=api_server.api_url, timeout=30.0) as client:
            at_limit = _padded_json(_vehicle_payload(support.new_vehicle_code()), size=LIMIT)
            over = _padded_json(_vehicle_payload(support.new_vehicle_code()), size=LIMIT + 1)

            response = await send(client, "POST", "/vehicles", at_limit)
            assert response.status_code == 201, (response.status_code, response.text[:300])
            created = response.json()
            assert created["synthetic_code"] == json.loads(at_limit)["synthetic_code"]

            response = await send(client, "POST", "/vehicles", over)
            assert_error(response, 413, "PAYLOAD_TOO_LARGE")

            response = await send(client, "GET", "/health/live", b" " * LIMIT)
            assert response.status_code == 200, (response.status_code, response.text[:300])
            assert response.json() == {"status": "alive"}

            response = await send(client, "GET", "/health/live", b" " * (LIMIT + 1))
            assert_error(response, 413, "PAYLOAD_TOO_LARGE")

    asyncio.run(scenario())


def test_a_larger_content_length_is_refused_before_the_body_is_read(
    api_server: support.ApiServer,
) -> None:
    sentinel = support.new_sentinel("SENT")
    small_body = json.dumps({"synthetic_code": f"SYN-{sentinel}"}).encode("utf-8")
    assert len(small_body) < LIMIT

    status, headers, raw, elapsed = _raw_http_request(
        api_server.base_url,
        "POST",
        "/api/v1/vehicles",
        content_length=LIMIT + 1,
        small_body=small_body,
    )
    assert status == 413, (status, raw[:300])
    assert elapsed < 3.0, (
        f"the answer took {elapsed:.2f}s: the declared length was not checked before reading"
    )
    body = json.loads(raw)
    assert set(body) == support.ERROR_FIELDS, sorted(body)
    assert body["code"] == "PAYLOAD_TOO_LARGE"
    assert body["details"] == {"limit": LIMIT}
    assert "65536" in body["message"]
    assert headers.get("content-type", "").startswith("application/json")
    assert headers.get("x-request-id") == body["request_id"]
    assert sentinel not in raw.decode("utf-8", "replace")
    assert sentinel not in "\n".join(headers.values())
    assert not support.leak_hits(raw.decode("utf-8", "replace"))


def test_a_small_content_length_does_not_hide_a_larger_body_from_the_count() -> None:
    inner_calls = 0

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        nonlocal inner_calls
        inner_calls += 1  # pragma: no cover - the assertion below would fail first

    wrapped = SafeApiMiddleware(RequestBodyLimitMiddleware(inner))
    chunks = [b"x" * 30000, b"y" * 30000, b"z" * 5537, b"never-read"]
    messages = [
        {"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}
        for index, chunk in enumerate(chunks)
    ]
    receive_calls = 0

    async def receive() -> dict[str, Any]:
        nonlocal receive_calls
        receive_calls += 1
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/v1/vehicles",
        "raw_path": b"/api/v1/vehicles",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"application/json"),
            (b"content-length", b"10"),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
        "state": {},
    }

    asyncio.run(wrapped(scope, receive, send))

    assert inner_calls == 0, "the application received an oversized request"
    assert receive_calls == 3, "the limit did not stop the read at the first byte over"
    assert sent[0]["type"] == "http.response.start" and sent[0]["status"] == 413
    headers = {name.lower(): value for name, value in sent[0]["headers"]}
    body = json.loads(b"".join(m.get("body", b"") for m in sent[1:]))
    assert set(body) == support.ERROR_FIELDS
    assert body["code"] == "PAYLOAD_TOO_LARGE"
    assert body["details"] == {"limit": LIMIT}
    assert "65536" in body["message"]
    assert headers[b"x-request-id"].decode() == body["request_id"]
    assert b"xxxx" not in b"".join(m.get("body", b"") for m in sent[1:])


def test_an_accepted_body_is_replayed_to_the_application_unchanged() -> None:
    chunks = [b'{"synthetic_code":"SYN-', b"chunked", b'-body"}', b" " * 1000]
    original = b"".join(chunks)
    messages: list[dict[str, Any]] = [
        {"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}
        for index, chunk in enumerate(chunks)
    ]
    messages.append({"type": "http.disconnect"})

    async def receive() -> dict[str, Any]:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    seen: list[dict[str, Any]] = []

    async def inner(scope: Any, receive: Any, send: Any) -> None:
        while True:
            message = await receive()
            seen.append(message)
            if message["type"] == "http.disconnect":
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    wrapped = SafeApiMiddleware(RequestBodyLimitMiddleware(inner))
    sent: list[dict[str, Any]] = []

    async def send(message: dict[str, Any]) -> None:
        sent.append(message)

    scope: dict[str, Any] = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/api/v1/vehicles",
        "raw_path": b"/api/v1/vehicles",
        "query_string": b"",
        "root_path": "",
        "headers": [
            (b"host", b"testserver"),
            (b"content-type", b"application/json"),
            # Deliberately smaller than the real body: the byte count decides.
            (b"content-length", b"1"),
        ],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
        "state": {},
    }

    asyncio.run(wrapped(scope, receive, send))

    body_messages = [message for message in seen if message["type"] == "http.request"]
    assert b"".join(message.get("body", b"") for message in body_messages) == original
    assert [message.get("more_body", False) for message in body_messages] == [
        True,
        True,
        True,
        False,
    ]
    assert seen[-1]["type"] == "http.disconnect", "the real connection state was not passed on"
    assert sent[0]["status"] == 200
    assert {name.lower() for name, _ in sent[0]["headers"]} >= {b"x-request-id"}


def test_documentation_and_unknown_routes_are_bounded_too(api_client: httpx.Client) -> None:
    oversized = b"x" * (LIMIT + 1)
    for method, path in (
        ("GET", "/docs"),
        ("GET", "/openapi.json"),
        ("GET", "/"),
        ("POST", "/api/v1/does-not-exist"),
        ("OPTIONS", "/api/v1/vehicles"),
    ):
        response = api_client.request(method, path, content=oversized)
        body = assert_error(response, 413, "PAYLOAD_TOO_LARGE")
        assert body["details"] == {"limit": 65536}, (method, path)


def test_the_body_limit_counts_utf8_bytes_not_characters(api_client: httpx.Client) -> None:
    """A multibyte body is 65,536 bytes at the limit and 65,537 bytes one over it."""

    at_limit = ("é" * (LIMIT // 2)).encode("utf-8")
    assert len(at_limit) == LIMIT
    assert len(at_limit.decode("utf-8")) == LIMIT // 2, "the characters are half the bytes"
    accepted = api_client.request("GET", "/health/live", content=at_limit)
    assert accepted.status_code == 200, accepted.text[:300]
    assert accepted.json() == {"status": "alive"}

    # The same bytes are not JSON: they reach the parser (422), not the 413 gate.
    parsed = api_client.post(
        "/vehicles", content=at_limit, headers={"Content-Type": "application/json"}
    )
    assert_error(parsed, 422, "VALIDATION_ERROR")

    over = at_limit + b"a"
    assert len(over) == LIMIT + 1
    refused = api_client.post(
        "/vehicles", content=over, headers={"Content-Type": "application/json"}
    )
    envelope = assert_error(refused, 413, "PAYLOAD_TOO_LARGE")
    assert envelope["details"] == {"limit": LIMIT}
    assert "65536" in envelope["message"]


def test_oversized_broken_json_is_413_in_one_body_and_in_many_small_parts(
    api_server: support.ApiServer, api_client: httpx.Client
) -> None:
    """Too large wins over a JSON syntax error, including in tiny chunked parts.

    The same prefix at the limit is invalid JSON and answers 422; one byte over the
    byte limit answers 413 before the JSON parser is reached, whether the bytes arrive
    in one body or in many small chunks. Nothing is stored for either refusal.
    """

    before = support.list_items(api_client, "/vehicles")
    prefix = b'{"synthetic_code":"SYN-BROKEN","profile":'
    at_limit = prefix + b"x" * (LIMIT - len(prefix))
    over = at_limit + b"x"
    assert len(at_limit) == LIMIT
    assert len(over) == LIMIT + 1

    # One body with a declared length: 422 at the limit (invalid JSON), 413 over it.
    limit_response = api_client.post(
        "/vehicles", content=at_limit, headers={"Content-Type": "application/json"}
    )
    assert_error(limit_response, 422, "VALIDATION_ERROR")
    over_response = api_client.post(
        "/vehicles", content=over, headers={"Content-Type": "application/json"}
    )
    envelope = assert_error(over_response, 413, "PAYLOAD_TOO_LARGE")
    assert envelope["details"] == {"limit": LIMIT}

    async def tiny_chunks(body: bytes) -> AsyncIterator[bytes]:
        # Many small parts, no Content-Length: the parser must never see the body.
        for offset in range(0, len(body), 97):
            yield body[offset : offset + 97]

    async def scenario() -> None:
        async with httpx.AsyncClient(base_url=api_server.api_url, timeout=30.0) as client:
            for body, expected in ((at_limit, 422), (over, 413)):
                request = client.build_request(
                    "POST",
                    "/vehicles",
                    content=tiny_chunks(body),
                    headers={"Content-Type": "application/json"},
                )
                assert "content-length" not in request.headers
                assert request.headers.get("transfer-encoding") == "chunked"
                response = await client.send(request)
                if expected == 413:
                    envelope = assert_error(response, 413, "PAYLOAD_TOO_LARGE")
                    assert envelope["details"] == {"limit": LIMIT}
                else:
                    assert_error(response, 422, "VALIDATION_ERROR")

    asyncio.run(scenario())
    assert support.list_items(api_client, "/vehicles") == before


def test_a_gzip_body_is_not_unpacked_and_is_malformed_json(
    api_client: httpx.Client,
) -> None:
    payload = json.dumps(_vehicle_payload(support.new_vehicle_code())).encode("utf-8")
    compressed = gzip.compress(payload)
    assert compressed != payload and gzip.decompress(compressed) == payload

    response = api_client.post(
        "/vehicles",
        content=compressed,
        headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
    )
    body = assert_error(response, 422, "VALIDATION_ERROR")
    assert body["details"]["errors"], body


def test_content_encoding_header_alone_is_ignored(api_client: httpx.Client) -> None:
    code = support.new_vehicle_code()
    payload = json.dumps(_vehicle_payload(code)).encode("utf-8")
    assert payload[:2] != b"\x1f\x8b"

    response = api_client.post(
        "/vehicles",
        content=payload,
        headers={"Content-Type": "application/json", "Content-Encoding": "gzip"},
    )
    assert response.status_code == 201, response.text[:500]
    created = response.json()
    assert created["synthetic_code"] == code
    assert api_client.get(f"/vehicles/{created['id']}").json() == created


# --------------------------------------------------------------------------------------
# Whole-command answer deadline while the three technician connections are held
# --------------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def answer_urls(db_urls: DatabaseUrls, database_ready: DatabaseUrls) -> Iterator[DatabaseUrls]:
    """A database of its own: the in-process owner cannot share the configured one."""

    database = support.derived_database_name(db_urls, "http_limits_answers")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        support.bootstrap_session_database(urls)
        yield urls
    finally:
        support.drop_database(db_urls, database)


@pytest.fixture
def answer_database(answer_urls: DatabaseUrls) -> Iterator[DatabaseUrls]:
    support.reset_database(answer_urls)
    yield answer_urls


async def _wait_until(predicate: Callable[[], Any], *, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if predicate():
            return
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        await asyncio.sleep(0.005)


async def _wait_until_async(predicate: Callable[[], Any], *, timeout: float, what: str) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if await predicate():
            return
        if time.monotonic() >= deadline:
            raise AssertionError(f"timed out after {timeout}s waiting for {what}")
        await asyncio.sleep(0.005)


async def _runner_rows(
    owner: asyncpg.Connection, session_ids: list[uuid.UUID]
) -> dict[uuid.UUID, dict[str, Any]]:
    rows = await owner.fetch(
        "SELECT * FROM runner.runner_states WHERE session_id = ANY($1::uuid[])",
        session_ids,
    )
    return {row["session_id"]: dict(row) for row in rows}


async def _event_types(
    owner: asyncpg.Connection, session_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[str]]:
    rows = await owner.fetch(
        "SELECT session_id, event_type FROM runner.session_events "
        "WHERE session_id = ANY($1::uuid[]) ORDER BY session_id, event_id",
        session_ids,
    )
    events: dict[uuid.UUID, list[str]] = {session_id: [] for session_id in session_ids}
    for row in rows:
        events[row["session_id"]].append(row["event_type"])
    return events


async def _send_command(
    client: httpx.AsyncClient,
    command: str,
    session_id: uuid.UUID,
    body: dict[str, Any] | None,
) -> httpx.Response:
    path = f"/api/v1/sessions/{session_id}/{command}"
    if body is None:
        return await client.post(path)
    return await client.patch(path, json=body)


def test_each_control_command_answers_503_within_ten_seconds_when_the_technician_pool_is_held(
    answer_database: DatabaseUrls,
) -> None:
    from ota_sim.api.app import create_app

    assert COMMAND_TIMEOUT_SECONDS == 5.0
    assert 5.0 < COMMAND_ANSWER_TIMEOUT_SECONDS < 10.0

    urls = answer_database
    expected_after = {
        "start": ("RUNNING", "120", "SESSION_STARTED"),
        "pause": ("OPERATOR_PAUSED", "120", "SESSION_PAUSED"),
        "resume": ("RUNNING", "120", "SESSION_RESUMED"),
        "cancel": ("CANCELLED", "120", "SESSION_CANCELLED"),
        "speed": ("CREATED", "30", "SPEED_CHANGED"),
    }

    async def scenario() -> None:
        app_pool = ApplicationPool(urls.app.render_as_string(hide_password=False))
        tech_pool = TechnicianPool(urls.technician.render_as_string(hide_password=False))
        runner = None
        held = contextlib.AsyncExitStack()
        try:
            base = load_settings()
            settings = Settings(
                app_database_url=urls.app.render_as_string(hide_password=False),
                technician_database_url=urls.technician.render_as_string(hide_password=False),
                limits=base.limits,
            )
            app = create_app(app_pool, tech_pool, settings)
            runner = app.state.runner
            # Time stands still: after a committed start or resume there is no tick
            # between the snapshot, the retry and the snapshot after the retry.
            runner._clock = ManualClock()
            await runner.start()
            await _wait_until(lambda: runner.ready, timeout=20.0, what="the runner ownership")

            async with support.connected(urls.owner_dsn) as owner:
                scenario_row = await owner.fetchval(
                    "SELECT id FROM private.scenario_presets WHERE slug = 'healthy'"
                )
                vehicle_row = await owner.fetchval(
                    "SELECT id FROM observed.vehicles WHERE synthetic_code = 'SYN-VEH-001'"
                )
                assert scenario_row is not None and vehicle_row is not None
                scenario_id = uuid.UUID(str(scenario_row))
                vehicle_id = uuid.UUID(str(vehicle_row))

                session_ids = {
                    command: await writes.create_session(
                        app_pool,
                        vehicle_id=vehicle_id,
                        scenario_id=scenario_id,
                        target_version=TARGET_VERSION,
                        seed=42,
                        speed=120,
                    )
                    for command in COMMANDS
                }

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://testserver",
                    timeout=30.0,
                ) as client:
                    # Setup outside the held pool: a RUNNING session for pause and an
                    # OPERATOR_PAUSED session for resume. The other three start in CREATED.
                    started = await client.post(f"/api/v1/sessions/{session_ids['pause']}/start")
                    assert started.status_code == 200, started.text[:300]
                    started = await client.post(f"/api/v1/sessions/{session_ids['resume']}/start")
                    assert started.status_code == 200, started.text[:300]
                    paused = await client.post(f"/api/v1/sessions/{session_ids['resume']}/pause")
                    assert paused.status_code == 200, paused.text[:300]

                    before_rows = await _runner_rows(owner, list(session_ids.values()))
                    before_events = await _event_types(owner, list(session_ids.values()))
                    assert before_rows[session_ids["pause"]]["runner_state"] == "RUNNING"
                    assert before_rows[session_ids["resume"]]["runner_state"] == "OPERATOR_PAUSED"
                    await _wait_until(
                        lambda: tech_pool.engine.pool.checkedout() == 0,
                        timeout=10.0,
                        what="the technician connections to return before the hold",
                    )

                    # Hold all three technician connections: the commands can commit,
                    # but their post-commit technician read cannot get a connection.
                    for _ in range(3):
                        await held.enter_async_context(tech_pool.begin())
                    assert tech_pool.engine.pool.checkedout() == 3

                    async def timed(
                        command: str,
                    ) -> tuple[str, float, httpx.Response]:
                        body = {"speed": 30} if command == "speed" else None
                        started_at = time.monotonic()
                        response = await _send_command(client, command, session_ids[command], body)
                        return command, time.monotonic() - started_at, response

                    started_all = time.monotonic()
                    outcomes = await asyncio.gather(*(timed(command) for command in COMMANDS))
                    overall = time.monotonic() - started_all
                    assert overall < 10.0, f"the five commands answered after {overall:.2f}s"

                    for command, elapsed, response in outcomes:
                        assert 8.5 <= elapsed < 10.0, (
                            f"{command} answered 503 after {elapsed:.2f}s, not at the "
                            "bounded answer deadline"
                        )
                        envelope = assert_error(response, 503, "DATABASE_UNAVAILABLE")
                        assert envelope["details"] == {}, (command, envelope["details"])
                        assert envelope["message"] == (
                            "The result could not be confirmed; the change may have been "
                            "stored. Repeating the command is safe."
                        ), (command, envelope["message"])

                    # The change is stored although its answer could not be read.
                    after_rows = await _runner_rows(owner, list(session_ids.values()))
                    after_events = await _event_types(owner, list(session_ids.values()))
                    for command, (state, speed, event) in expected_after.items():
                        session_id = session_ids[command]
                        assert after_rows[session_id]["runner_state"] == state, (
                            command,
                            after_rows[session_id]["runner_state"],
                        )
                        assert after_rows[session_id]["speed"] == speed, command
                        before = before_events[session_id]
                        after = after_events[session_id]
                        assert after[: len(before)] == before, command
                        added = after[len(before) :]
                        if command == "start":
                            # A start also commits its initial t=0 report events.
                            assert added and added[0] == event, (command, added)
                        else:
                            assert added == [event], (command, added)

                    running = {session_ids["start"], session_ids["resume"]}
                    assert set(runner._tasks) == running
                    assert all(not task.done() for task in runner._tasks.values())

                    # Release the pool: the queued reads were cancelled, connections return.
                    await held.aclose()
                    await _wait_until(
                        lambda: tech_pool.engine.pool.checkedout() == 0,
                        timeout=10.0,
                        what="the three technician connections to return after the hold",
                    )
                    assert tech_pool.engine.pool.size() == 3

                    # Retry the same five commands: each is now a 200 no-op and changes
                    # neither the fully stored runner row nor the event log.
                    for command in COMMANDS:
                        session_id = session_ids[command]
                        body = {"speed": 30} if command == "speed" else None
                        row_before = (await _runner_rows(owner, [session_id]))[session_id]
                        events_before = (await _event_types(owner, [session_id]))[session_id]
                        tasks_before = set(runner._tasks)

                        response = await _send_command(client, command, session_id, body)
                        assert response.status_code == 200, (command, response.text[:300])
                        answer = response.json()
                        assert set(answer) == support.SESSION_FIELDS, command
                        assert answer["runner_state"] == expected_after[command][0], command

                        row_after = (await _runner_rows(owner, [session_id]))[session_id]
                        events_after = (await _event_types(owner, [session_id]))[session_id]
                        assert row_after == row_before, (
                            command,
                            "the retry changed the stored runner row",
                        )
                        assert events_after == events_before, (
                            command,
                            "the retry added or removed an event",
                        )
                        assert set(runner._tasks) == tasks_before, (command, "a task changed")
                        assert set(runner._tasks) == running

                    for command, (state, speed, _event) in expected_after.items():
                        session_id = session_ids[command]
                        assert (await _runner_rows(owner, [session_id]))[session_id] == (
                            after_rows[session_id]
                        ), command
                        assert (await _event_types(owner, [session_id]))[session_id] == (
                            after_events[session_id]
                        ), command
                        assert after_rows[session_id]["runner_state"] == state, command
                        assert after_rows[session_id]["speed"] == speed, command
        finally:
            await held.aclose()
            if runner is not None:
                await runner.stop()
            await app_pool.dispose()
            await tech_pool.dispose()

    asyncio.run(scenario())


# --------------------------------------------------------------------------------------
# OpenAPI: every documented answer of every route and method
# --------------------------------------------------------------------------------------


def test_openapi_documents_each_route_and_its_answer_statuses(
    api_server: support.ApiServer,
) -> None:
    response = httpx.get(api_server.base_url + "/openapi.json", timeout=30.0)
    assert response.status_code == 200
    spec = response.json()
    documented = {
        (path, method): operation
        for path, operations in spec["paths"].items()
        for method, operation in operations.items()
    }
    assert set(documented) == set(EXPECTED_ANSWERS), sorted(documented)
    assert set(EXPECTED_ANSWERS) == set(SUCCESS_SCHEMAS)

    for key, expected in EXPECTED_ANSWERS.items():
        operation = documented[key]
        actual = {
            str(code): details["description"] for code, details in operation["responses"].items()
        }
        assert actual == expected, (key, actual, expected)
        for code, details in operation["responses"].items():
            if code == "204":
                assert "content" not in details, (key, code)
                continue
            content = details["content"]
            if key == ("/api/v1/sessions/{session_id}/stream", "get") and code == "200":
                assert set(content) == {"text/event-stream"}, (key, code)
                assert content["text/event-stream"]["schema"] == {"type": "string"}
                continue
            schema = content["application/json"]["schema"]
            if code.startswith("2"):
                assert schema == {"$ref": f"#/components/schemas/{SUCCESS_SCHEMAS[key]}"}, (
                    key,
                    code,
                    schema,
                )
            else:
                error_schema = "Problem" if key in _CONTRACT_PROBLEM_ROUTES else "ErrorEnvelope"
                assert schema == {"$ref": f"#/components/schemas/{error_schema}"}, (key, code)

    # 413 is documented on every route; 429 only where a limit can refuse the write;
    # 409 on the session commands means the state, not a duplicate resource.
    assert {key for key, answers in EXPECTED_ANSWERS.items() if "413" in answers} == set(
        EXPECTED_ANSWERS
    )
    assert {key for key, answers in EXPECTED_ANSWERS.items() if "408" in answers} == set(
        EXPECTED_ANSWERS
    )
    assert {key for key, answers in EXPECTED_ANSWERS.items() if "429" in answers} == (
        _LIVE_LIMIT_ROUTES
    )
    conflict_routes = {key for key, answers in EXPECTED_ANSWERS.items() if "409" in answers}
    assert conflict_routes == _COMMAND_ROUTES | {
        ("/api/v1/vehicles", "post"),
        ("/api/v1/comparisons/50", "post"),
        ("/api/v1/sessions/{session_id}/ground-truth", "get"),
    }
    for key in _COMMAND_ROUTES:
        assert EXPECTED_ANSWERS[key]["409"] == SESSION_STATE_CONFLICT
        assert "already exists" not in EXPECTED_ANSWERS[key]["409"]
        assert "state" in EXPECTED_ANSWERS[key]["409"]
    assert EXPECTED_ANSWERS[("/api/v1/vehicles", "post")]["409"] == "Resource already exists."

    # The two health routes keep 503 only on readiness; every route documents 408.
    assert set(EXPECTED_ANSWERS[("/api/v1/health/live", "get")]) == {"200", "408", "413"}
    assert set(EXPECTED_ANSWERS[("/api/v1/health/ready", "get")]) == {
        "200",
        "408",
        "413",
        "503",
    }

    assert MAX_REQUEST_BODY_BYTES == LIMIT


# --------------------------------------------------------------------------------------
# A body that never completes is bounded to 10 s from the start of the request
# --------------------------------------------------------------------------------------


def _incomplete_body_request(
    base_url: str,
    method: str,
    path: str,
    *,
    mode: str,
) -> dict[str, Any]:
    """Send headers and an incomplete body on a raw socket; return the 408 answer."""

    parsed = urlsplit(base_url)
    assert parsed.hostname is not None and parsed.port is not None
    body = b"x" * 20
    connection = socket.create_connection((parsed.hostname, parsed.port), timeout=16.0)
    connection.settimeout(15.0)
    sender: threading.Thread | None = None
    try:
        head = (
            f"{method} {path} HTTP/1.1\r\n"
            f"Host: {parsed.hostname}:{parsed.port}\r\n"
            "Content-Type: application/json\r\n"
        )
        if mode == "chunked":
            head += "Transfer-Encoding: chunked\r\n"
        else:
            head += "Content-Length: 20\r\n"
        head += "\r\n"
        started = time.monotonic()
        connection.sendall(head.encode("ascii"))
        if mode == "none":
            pass
        elif mode == "trickle":

            def trickle() -> None:
                for byte in body:
                    time.sleep(1.0)
                    try:
                        connection.sendall(bytes([byte]))
                    except OSError:
                        return

            sender = threading.Thread(target=trickle, daemon=True)
            sender.start()
        else:
            # A complete chunk, then the terminating zero-length chunk never comes.
            connection.sendall(b"1\r\nx\r\n")

        chunks: list[bytes] = []
        reset = False
        while True:
            try:
                chunk = connection.recv(65536)
            except ConnectionResetError:
                # A byte sent after the server closed: the answer came before it.
                reset = True
                break
            if not chunk:
                break
            chunks.append(chunk)
        elapsed = time.monotonic() - started
        raw = b"".join(chunks)
        header_bytes, _, response_body = raw.partition(b"\r\n\r\n")
        lines = header_bytes.decode("iso-8859-1").split("\r\n")
        status = int(lines[0].split()[1])
        headers: dict[str, str] = {}
        for line in lines[1:]:
            if ":" in line:
                name, value = line.split(":", 1)
                headers[name.strip().lower()] = value.strip()
        # The server must close this connection after the 408, not wait for a body.
        connection.settimeout(1.0)
        closed = reset or connection.recv(1) == b""
        return {
            "status": status,
            "headers": headers,
            "body": response_body,
            "elapsed": elapsed,
            "closed": closed,
        }
    finally:
        connection.close()
        if sender is not None:
            sender.join(timeout=2.0)


def _assert_408(raw: dict[str, Any], label: str) -> None:
    assert raw["status"] == 408, (label, raw)
    assert 9.0 <= raw["elapsed"] < 12.0, (label, raw["elapsed"])
    assert raw["headers"].get("connection", "").lower() == "close", (label, raw["headers"])
    assert raw["headers"].get("content-type", "").startswith("application/json"), label
    assert "x-request-id" in raw["headers"], label
    assert raw["closed"] is True, (label, "the connection was not closed after 408")
    body = json.loads(raw["body"])
    assert set(body) == support.ERROR_FIELDS, (label, body)
    assert body["code"] == "REQUEST_TIMEOUT", (label, body)
    assert body["message"] == "The request body was not received within 10 seconds."
    assert body["details"] == {}, (label, body)
    assert body["request_id"] == raw["headers"]["x-request-id"], label


def test_incomplete_request_bodies_answer_408_within_ten_seconds(
    api_server: support.ApiServer, api_client: httpx.Client, db_urls: DatabaseUrls
) -> None:
    """Both routes, three incomplete-body shapes, all six answered 408 near 10 s."""

    vehicle = support.create_vehicle(api_client)
    scenario = support.scenario_id_by_slug(api_client, "healthy")
    session = support.create_session(api_client, vehicle["id"], scenario, speed=60)
    session_id = session["id"]
    before_sessions = len(support.list_items(api_client, "/sessions"))
    before_events = asyncio.run(
        _owner_scalar(
            db_urls.owner_dsn,
            "SELECT count(*) FROM runner.session_events WHERE session_id = $1",
            UUID(session_id),
        )
    )
    cases = [
        ("command-none", "POST", f"/api/v1/sessions/{session_id}/start", "none"),
        ("command-trickle", "POST", f"/api/v1/sessions/{session_id}/start", "trickle"),
        ("command-chunked", "POST", f"/api/v1/sessions/{session_id}/start", "chunked"),
        ("create-none", "POST", "/api/v1/sessions", "none"),
        ("create-trickle", "POST", "/api/v1/sessions", "trickle"),
        ("create-chunked", "POST", "/api/v1/sessions", "chunked"),
    ]
    results: dict[str, dict[str, Any]] = {}
    errors: list[tuple[str, BaseException]] = []

    def run(label: str, method: str, path: str, mode: str) -> None:
        try:
            results[label] = _incomplete_body_request(api_server.base_url, method, path, mode=mode)
        except BaseException as exc:
            errors.append((label, exc))

    threads = [threading.Thread(target=run, args=case, daemon=True) for case in cases]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20.0)
    assert not errors, errors
    assert set(results) == {case[0] for case in cases}, results
    for label, raw in results.items():
        _assert_408(raw, label)

    # The command has not begun: the session is still CREATED with only its create event.
    assert api_client.get(f"/sessions/{session_id}").json()["runner_state"] == "CREATED"
    after_events = asyncio.run(
        _owner_scalar(
            db_urls.owner_dsn,
            "SELECT count(*) FROM runner.session_events WHERE session_id = $1",
            UUID(session_id),
        )
    )
    assert after_events == before_events, (before_events, after_events)
    assert len(support.list_items(api_client, "/sessions")) == before_sessions


async def _owner_scalar(dsn: str, query: str, *args: object) -> Any:
    connection = await asyncpg.connect(dsn)
    try:
        return await connection.fetchval(query, *args)
    finally:
        await connection.close()


def test_sigterm_ends_the_server_with_a_body_timeout_request_open(
    db_urls: DatabaseUrls, tmp_path: Any
) -> None:
    # Its own database: the shared api_server fixture may already own the configured one.
    database = support.derived_database_name(db_urls, "sigterm_body_timeout")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    support.bootstrap_session_database(urls)
    server = support.start_api_server(urls, tmp_path / "sigterm-body.log")
    connection = socket.create_connection(
        (urlsplit(server.base_url).hostname, urlsplit(server.base_url).port), timeout=16.0
    )
    try:
        connection.sendall(
            (
                "POST /api/v1/sessions HTTP/1.1\r\n"
                f"Host: {urlsplit(server.base_url).netloc}\r\n"
                "Content-Type: application/json\r\n"
                "Content-Length: 5\r\n\r\n"
            ).encode("ascii")
        )
        time.sleep(0.4)  # the server has the incomplete request open
        process = server.process
        assert process is not None
        started = time.monotonic()
        process.send_signal(signal.SIGTERM)
        try:
            code = process.wait(timeout=15.0)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5.0)
            raise AssertionError("SIGTERM did not end the server within 15 s") from None
        elapsed = time.monotonic() - started
        assert elapsed < 15.0, elapsed
        assert code is not None
    finally:
        connection.close()
        server.stop()
        support.drop_database(db_urls, database)


def test_a_complete_body_in_five_parts_over_four_seconds_is_accepted(
    api_server: support.ApiServer, api_client: httpx.Client
) -> None:
    """Arriving slowly but within the 10 s total deadline is a normal request."""

    vehicle = support.create_vehicle(api_client)
    scenario = support.scenario_id_by_slug(api_client, "healthy")
    before = len(support.list_items(api_client, "/sessions"))
    body = json.dumps(
        {
            "vehicle_id": vehicle["id"],
            "scenario_id": scenario,
            "target_version": TARGET_VERSION,
            "speed": 120,
        },
        separators=(",", ":"),
    ).encode("utf-8")
    boundaries = [len(body) * index // 5 for index in range(6)]
    parts = [body[boundaries[index] : boundaries[index + 1]] for index in range(5)]
    assert all(parts) and b"".join(parts) == body

    parsed = urlsplit(api_server.base_url)
    assert parsed.hostname is not None and parsed.port is not None
    connection = socket.create_connection((parsed.hostname, parsed.port), timeout=12.0)
    try:
        connection.sendall(
            (
                "POST /api/v1/sessions HTTP/1.1\r\n"
                f"Host: {parsed.netloc}\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode("ascii")
        )
        for index, part in enumerate(parts):
            if index:
                time.sleep(1.0)  # five parts span four seconds, then the body is complete
            connection.sendall(part)
        chunks: list[bytes] = []
        while chunk := connection.recv(65536):
            chunks.append(chunk)
    finally:
        connection.close()
    header_bytes, _, response_body = b"".join(chunks).partition(b"\r\n\r\n")
    assert header_bytes.split(b"\r\n", 1)[0].split()[1] == b"201", header_bytes[:200]
    created = json.loads(response_body)
    assert set(created) == support.SESSION_FIELDS, sorted(created)
    assert created["runner_state"] == "CREATED"
    assert api_client.get(f"/sessions/{created['id']}").json() == created
    assert len(support.list_items(api_client, "/sessions")) == before + 1


# --------------------------------------------------------------------------------------
# A frozen PostgreSQL must not hold a command answer beyond ten seconds
# --------------------------------------------------------------------------------------


class _DatabaseFreezer:
    """Stop all traffic between the backend and PostgreSQL, and let it go on again.

    A loopback proxy, not signals: the server may run in a container or as another
    user, and the process ids it reports are then not processes of this machine.
    """

    def __init__(self, urls: DatabaseUrls) -> None:
        self._target = (urls.host, urls.port)
        self._open = threading.Event()
        self._open.set()
        self._listener = socket.create_server(("127.0.0.1", 0))
        port = self._listener.getsockname()[1]
        self.app = urls.app.set(host="127.0.0.1", port=port)
        self.technician = urls.technician.set(host="127.0.0.1", port=port)
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                client, _ = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._pair, args=(client,), daemon=True).start()

    def _pair(self, client: socket.socket) -> None:
        self._open.wait()
        try:
            server = socket.create_connection(self._target)
        except OSError:
            client.close()
            return
        threading.Thread(target=self._pump, args=(client, server), daemon=True).start()
        self._pump(server, client)

    def _pump(self, source: socket.socket, target: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while data := source.recv(65536):
                self._open.wait()
                target.sendall(data)
        for end in (source, target):
            with contextlib.suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)

    async def prepare(self) -> None:
        return None

    def freeze(self) -> None:
        self._open.clear()

    def thaw(self) -> None:
        self._open.set()

    def close(self) -> None:
        self.thaw()
        self._listener.close()


async def _wait_for_lock_waiter(urls: DatabaseUrls, *, timeout: float = 6.0) -> None:
    connection = await asyncpg.connect(urls.admin_dsn)
    deadline = time.monotonic() + timeout
    try:
        while time.monotonic() < deadline:
            waiting = await connection.fetchval(
                "SELECT count(*) FROM pg_stat_activity "
                "WHERE pid <> pg_backend_pid() AND wait_event_type = 'Lock' "
                "AND query LIKE '%runner.runner_states%'"
            )
            if waiting:
                return
            await asyncio.sleep(0.01)
        raise AssertionError("the command never waited on the locked session row")
    finally:
        await connection.close()


def test_every_command_answers_within_ten_seconds_when_the_database_freezes(
    answer_database: DatabaseUrls,
) -> None:
    """Frozen before the command, while it waits for the row, and just after a commit.

    All five commands run while PostgreSQL is stopped: each answers 503 in under
    10 s, the rows and events do not change, and the same commands after the thaw
    are 200 and store the right states.  A pause waiting on a held session row and
    a pause frozen directly after its commit also answer in under 10 s after their
    request started; the lingering task cleanup runs in one background task per
    session.  After everything is thawed the stored state is right, a repeat is a
    200 no-op, the session has exactly its one task when RUNNING, the cleanup set
    is empty and no pool connection is checked out.
    """

    urls = answer_database
    assert COMMAND_ANSWER_TIMEOUT_SECONDS == 9.0

    async def scenario() -> None:
        from ota_sim.api.app import create_app
        from ota_sim.runner import service as runner_service

        freezer = _DatabaseFreezer(urls)
        app_pool = ApplicationPool(freezer.app.render_as_string(hide_password=False))
        tech_pool = TechnicianPool(freezer.technician.render_as_string(hide_password=False))
        runner = None
        original_pause_transaction = runner_service.pause_session_transaction
        try:
            base = load_settings()
            settings = Settings(
                app_database_url=freezer.app.render_as_string(hide_password=False),
                technician_database_url=freezer.technician.render_as_string(hide_password=False),
                limits=base.limits,
            )
            app = create_app(app_pool, tech_pool, settings)
            runner = app.state.runner
            clock = ManualClock()
            runner._clock = clock
            await runner.start()
            await _wait_until(lambda: runner.ready, timeout=20.0, what="the runner ownership")

            async with support.connected(urls.owner_dsn) as owner:
                scenario_id = await owner.fetchval(
                    "SELECT id FROM private.scenario_presets WHERE slug = 'healthy'"
                )
                vehicle_id = await owner.fetchval(
                    "SELECT id FROM observed.vehicles WHERE synthetic_code = 'SYN-VEH-001'"
                )
                assert scenario_id is not None and vehicle_id is not None

                async def new_session(speed: int | str = 120) -> uuid.UUID:
                    return await writes.create_session(
                        app_pool,
                        vehicle_id=vehicle_id,
                        scenario_id=scenario_id,
                        target_version=TARGET_VERSION,
                        seed=42,
                        speed=speed,
                    )

                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://testserver",
                    timeout=30.0,
                ) as client:

                    async def command(session_id: uuid.UUID, name: str) -> httpx.Response:
                        if name == "speed":
                            return await client.patch(
                                f"/api/v1/sessions/{session_id}/speed", json={"speed": 30}
                            )
                        return await client.post(f"/api/v1/sessions/{session_id}/{name}")

                    # Phase A: the database is frozen before all five commands run.
                    ids = {name: await new_session() for name in COMMANDS}
                    for name in ("pause", "resume", "cancel"):
                        started = await client.post(f"/api/v1/sessions/{ids[name]}/start")
                        assert started.status_code == 200, started.text[:300]
                    paused = await client.post(f"/api/v1/sessions/{ids['resume']}/pause")
                    assert paused.status_code == 200, paused.text[:300]
                    before = await _runner_rows(owner, list(ids.values()))
                    before_events = {sid: await _event_count(owner, sid) for sid in ids.values()}
                    assert set(runner._tasks) == {ids["pause"], ids["cancel"]}

                    await freezer.prepare()
                    await _wait_until(
                        lambda: app_pool.engine.pool.checkedout() == 0,
                        timeout=10.0,
                        what="connections returned before freezing the database",
                    )
                    freezer.freeze()
                    try:

                        async def timed(name: str) -> tuple[str, float, httpx.Response]:
                            started_at = time.monotonic()
                            response = await command(ids[name], name)
                            return name, time.monotonic() - started_at, response

                        outcomes = await asyncio.gather(*(timed(name) for name in COMMANDS))
                    finally:
                        freezer.thaw()
                    for name, elapsed, response in outcomes:
                        assert elapsed < 9.5, (name, elapsed)
                        assert_error(response, 503, "DATABASE_UNAVAILABLE")
                    assert await _runner_rows(owner, list(ids.values())) == before
                    assert {
                        sid: await _event_count(owner, sid) for sid in ids.values()
                    } == before_events
                    assert set(runner._tasks) == {ids["pause"], ids["cancel"]}

                    expected_retry = {
                        "start": ("RUNNING", 120),
                        "pause": ("OPERATOR_PAUSED", 120),
                        "resume": ("RUNNING", 120),
                        "cancel": ("CANCELLED", 120),
                        "speed": ("CREATED", 30),
                    }
                    for name in COMMANDS:
                        response = await command(ids[name], name)
                        assert response.status_code == 200, (name, response.text[:400])
                        state, speed = expected_retry[name]
                        assert response.json()["runner_state"] == state, (name, response.json())
                        assert response.json()["speed"] == speed, (name, response.json())
                    retry_events = await _event_types(owner, list(ids.values()))
                    for name, event_type in (
                        ("start", "SESSION_STARTED"),
                        ("pause", "SESSION_PAUSED"),
                        ("resume", "SESSION_RESUMED"),
                        ("cancel", "SESSION_CANCELLED"),
                        ("speed", "SPEED_CHANGED"),
                    ):
                        assert retry_events[ids[name]].count(event_type) == 1, (
                            name,
                            event_type,
                            retry_events[ids[name]],
                        )
                    await _wait_until(
                        lambda: set(runner._tasks) == {ids["start"], ids["resume"]},
                        timeout=10.0,
                        what="one task for the two RUNNING sessions after the retries",
                    )

                    # Phase B: frozen while a pause waits for a held session row.
                    # The row-wait session runs at 1x so advancing the manual clock
                    # for the other running sessions cannot make it tick while its
                    # row is locked.
                    row_wait = await new_session(speed=1)
                    started = await client.post(f"/api/v1/sessions/{row_wait}/start")
                    assert started.status_code == 200, started.text[:300]
                    await _wait_until(
                        lambda: clock.pending_sleeps == 3,
                        timeout=10.0,
                        what="the three RUNNING tasks parked before locking one row",
                    )
                    row_tx = owner.transaction()
                    await row_tx.start()
                    await owner.fetchval(
                        "SELECT 1 FROM runner.runner_states WHERE session_id = $1 FOR UPDATE",
                        row_wait,
                    )
                    before_row_wait = await _runner_rows(owner, [row_wait])
                    command_started = time.monotonic()
                    waiting_task = asyncio.create_task(
                        client.post(f"/api/v1/sessions/{row_wait}/pause")
                    )
                    try:
                        await _wait_for_lock_waiter(urls)
                        # Only the one session row is locked: the other RUNNING
                        # sessions keep ticking, three ticks without a gap or pause.
                        others_running = [ids["start"], ids["resume"]]
                        paused_before = {
                            sid: (await _event_types(owner, [sid]))[sid].count("SESSION_PAUSED")
                            for sid in others_running
                        }
                        for step in range(1, 4):
                            clock = runner._clock
                            clock.advance(1.0 / 120.0)
                            await _wait_until_async(
                                lambda step=step: _all_sims_at_least(
                                    owner, others_running, step * 1000
                                ),
                                timeout=5.0,
                                what=f"the other running sessions to tick {step}",
                            )
                        other_rows = await _runner_rows(owner, others_running)
                        other_events = await _event_types(owner, others_running)
                        for sid in others_running:
                            assert other_rows[sid]["runner_state"] == "RUNNING", (
                                sid,
                                other_rows[sid],
                            )
                            assert other_rows[sid]["pause_reason"] is None, (
                                sid,
                                other_rows[sid],
                            )
                            assert int(other_rows[sid]["sim_ms"]) == 3000, (
                                sid,
                                other_rows[sid],
                            )
                            assert (
                                other_events[sid].count("SESSION_PAUSED") == paused_before[sid]
                            ), (
                                sid,
                                other_events[sid],
                            )

                        await freezer.prepare()
                        freezer.freeze()
                        try:
                            response = await waiting_task
                        finally:
                            freezer.thaw()
                        elapsed = time.monotonic() - command_started
                        assert elapsed < 9.5, elapsed
                        assert_error(response, 503, "DATABASE_UNAVAILABLE")
                    finally:
                        with contextlib.suppress(Exception):
                            await row_tx.rollback()
                    assert await _runner_rows(owner, [row_wait]) == before_row_wait
                    retried = await client.post(f"/api/v1/sessions/{row_wait}/pause")
                    assert retried.status_code == 200, retried.text[:400]
                    assert retried.json()["runner_state"] == "OPERATOR_PAUSED"
                    assert row_wait not in runner._tasks
                    paused_events = await _event_types(owner, [row_wait])
                    assert paused_events[row_wait].count("SESSION_PAUSED") == 1, paused_events

                    # Phase C: frozen directly after a pause commits.
                    after_commit = await new_session()
                    started = await client.post(f"/api/v1/sessions/{after_commit}/start")
                    assert started.status_code == 200, started.text[:300]
                    await freezer.prepare()
                    commit_done = asyncio.Event()
                    continue_after_commit = asyncio.Event()

                    async def pause_then_hook(*args: object, **kwargs: object) -> object:
                        outcome = await original_pause_transaction(*args, **kwargs)
                        commit_done.set()
                        await continue_after_commit.wait()
                        return outcome

                    runner_service.pause_session_transaction = pause_then_hook
                    command_started = time.monotonic()
                    commit_task = asyncio.create_task(
                        client.post(f"/api/v1/sessions/{after_commit}/pause")
                    )
                    try:
                        # No row lock and no 4.6 s wait here: the commit is fast and
                        # the hook freezes directly after the transaction returned,
                        # before the answer is sent.  (The row-wait case is Phase B.)
                        await asyncio.wait_for(commit_done.wait(), timeout=5.0)
                        freezer.freeze()
                        continue_after_commit.set()
                        try:
                            response = await commit_task
                        finally:
                            freezer.thaw()
                        elapsed = time.monotonic() - command_started
                        assert elapsed < 9.5, elapsed
                        assert_error(response, 503, "DATABASE_UNAVAILABLE")
                    finally:
                        runner_service.pause_session_transaction = original_pause_transaction
                    await _wait_until(
                        lambda: not runner._cleanup_tasks and after_commit not in runner._tasks,
                        timeout=10.0,
                        what="the post-commit task cleanup to finish after the thaw",
                    )
                    row_after_commit = await _runner_rows(owner, [after_commit])
                    assert row_after_commit[after_commit]["runner_state"] == "OPERATOR_PAUSED"
                    assert row_after_commit[after_commit]["pause_reason"] == "OPERATOR"
                    events = await _event_types(owner, [after_commit])
                    assert events[after_commit].count("SESSION_PAUSED") == 1, events
                    repeated = await client.post(f"/api/v1/sessions/{after_commit}/pause")
                    assert repeated.status_code == 200, repeated.text[:500]
                    assert repeated.json()["runner_state"] == "OPERATOR_PAUSED"
                    assert after_commit not in runner._tasks

                    assert set(runner._tasks) == {ids["start"], ids["resume"]}
                    assert not runner._cleanup_tasks
                    await _wait_until(
                        lambda: (
                            app_pool.engine.pool.checkedout() == 0
                            and tech_pool.engine.pool.checkedout() == 0
                        ),
                        timeout=10.0,
                        what="all connections returned after the commands",
                    )
                    assert _session_task_names() == {str(ids["start"]), str(ids["resume"])}
        finally:
            runner_service.pause_session_transaction = original_pause_transaction
            freezer.thaw()
            if runner is not None:
                await runner.stop()
            await app_pool.dispose()
            await tech_pool.dispose()
            freezer.close()

    asyncio.run(scenario())


def _session_task_names() -> set[str]:
    """Names of live runner-session tasks; the cleanup tasks have other names."""

    return {
        task.get_name().removeprefix("runner-session-")
        for task in asyncio.all_tasks()
        if task.get_name().startswith("runner-session-") and not task.done()
    }


async def _all_sims_at_least(
    owner: asyncpg.Connection, session_ids: list[uuid.UUID], sim_ms: int
) -> bool:
    rows = await _runner_rows(owner, session_ids)
    return all(int(rows[sid]["sim_ms"]) >= sim_ms for sid in session_ids)


async def _event_count(owner: asyncpg.Connection, session_id: uuid.UUID) -> int:
    value = await owner.fetchval(
        "SELECT count(*) FROM runner.session_events WHERE session_id = $1", session_id
    )
    return int(value)


# --------------------------------------------------------------------------------------
# The background retirement is protected: a tick in flight when the DB is frozen
# --------------------------------------------------------------------------------------


def test_commands_frozen_after_commit_with_a_tick_in_flight_answer_within_nine_seconds(
    answer_database: DatabaseUrls,
) -> None:
    """Pause, cancel and speed commit while the same session's tick waits for the DB.

    The tick is made to wait in PostgreSQL by a hook on ``commit_next_tick``: it
    runs a ``pg_sleep`` query on the application pool and is asserted active in
    ``pg_stat_activity`` before the command is sent and before PostgreSQL is
    frozen.  The command transaction commits; a wrapper freezes the database
    directly after that commit, before the command answers.  The old waiting
    cleanup would wait for the cancelled tick (and its frozen query) before
    answering; the bounded retirement must answer 503 in under 9.5 s from the
    request start.  Start and resume are frozen directly after their commit with
    no task/tick in flight.  After the thaw: the right state, exactly one event
    for the change, a repeated command 200, and one task or none as appropriate.
    """

    urls = answer_database
    assert COMMAND_ANSWER_TIMEOUT_SECONDS == 9.0

    async def scenario() -> None:
        from ota_sim.api.app import create_app
        from ota_sim.runner import service as runner_service

        freezer = _DatabaseFreezer(urls)
        app_pool = ApplicationPool(freezer.app.render_as_string(hide_password=False))
        tech_pool = TechnicianPool(freezer.technician.render_as_string(hide_password=False))
        runner = None
        original_commit = runner_service.commit_next_tick
        transaction_names = {
            "pause": "pause_session_transaction",
            "cancel": "cancel_session_transaction",
            "speed": "set_speed_transaction",
            "start": "start_session_transaction",
            "resume": "resume_session_transaction",
        }
        originals = {
            name: getattr(runner_service, name) for name in set(transaction_names.values())
        }
        try:
            base = load_settings()
            settings = Settings(
                app_database_url=freezer.app.render_as_string(hide_password=False),
                technician_database_url=freezer.technician.render_as_string(hide_password=False),
                limits=base.limits,
            )
            app = create_app(app_pool, tech_pool, settings)
            runner = app.state.runner
            clock = ManualClock()
            runner._clock = clock
            await runner.start()
            await _wait_until(lambda: runner.ready, timeout=20.0, what="the runner ownership")

            async with (
                support.connected(urls.owner_dsn) as owner,
                support.connected(urls.admin_dsn) as admin,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://testserver",
                    timeout=30.0,
                ) as client,
            ):
                scenario_id = await owner.fetchval(
                    "SELECT id FROM private.scenario_presets WHERE slug = 'healthy'"
                )
                vehicle_id = await owner.fetchval(
                    "SELECT id FROM observed.vehicles WHERE synthetic_code = 'SYN-VEH-001'"
                )
                assert scenario_id is not None and vehicle_id is not None

                async def new_session(speed: int | str = 120) -> uuid.UUID:
                    return await writes.create_session(
                        app_pool,
                        vehicle_id=vehicle_id,
                        scenario_id=scenario_id,
                        target_version=TARGET_VERSION,
                        seed=42,
                        speed=speed,
                    )

                async def command(
                    session_id: uuid.UUID, name: str, value: int = 30
                ) -> httpx.Response:
                    if name == "speed":
                        return await client.patch(
                            f"/api/v1/sessions/{session_id}/speed", json={"speed": value}
                        )
                    return await client.post(f"/api/v1/sessions/{session_id}/{name}")

                def live_task_count(session_id: uuid.UUID) -> int:
                    return sum(
                        1
                        for task in asyncio.all_tasks()
                        if task.get_name() == f"runner-session-{session_id}" and not task.done()
                    )

                async def one_change_event(session_id: uuid.UUID, event_type: str) -> None:
                    events = (await _event_types(owner, [session_id]))[session_id]
                    assert events.count(event_type) == 1, (session_id, event_type, events)

                # Tick in flight for pause, cancel and speed.  The session is
                # parked on ManualClock; its tick hook waits for the command's
                # commit, then starts a real transaction, locks the same session
                # row and waits in PostgreSQL on pg_sleep.  The command has
                # committed, the tick is in flight holding the row and waiting
                # for the database; the test asserts that before freezing.
                for name in ("pause", "cancel", "speed"):
                    session_id = await new_session()
                    started = await client.post(f"/api/v1/sessions/{session_id}/start")
                    assert started.status_code == 200, started.text[:300]
                    await _wait_until(
                        lambda: clock.pending_sleeps == 1,
                        timeout=5.0,
                        what=f"the {name} session parked before its tick",
                    )
                    tick_started = asyncio.Event()
                    tick_waiting = asyncio.Event()
                    blocked_once = {"value": False}
                    commit_done = asyncio.Event()
                    return_after_freeze = asyncio.Event()
                    transaction_name = transaction_names[name]
                    original_transaction = originals[transaction_name]

                    async def tick_wait(
                        pool: Any,
                        runtime: Any,
                        *,
                        limits: Any = None,
                        _sid: uuid.UUID = session_id,
                        _once: dict[str, bool] = blocked_once,
                        _started: asyncio.Event = tick_started,
                        _waiting: asyncio.Event = tick_waiting,
                        _done: asyncio.Event = commit_done,
                    ) -> Any:
                        if runtime.session_id == _sid and not _once["value"]:
                            _once["value"] = True
                            _started.set()
                            await _done.wait()
                            async with pool.begin() as connection:
                                await connection.execute(
                                    text(
                                        "SELECT 1 FROM runner.runner_states "
                                        "WHERE session_id = :session_id FOR UPDATE"
                                    ),
                                    {"session_id": _sid},
                                )
                                _waiting.set()
                                # In flight, holding the session row, waiting for DB.
                                await connection.execute(text("SELECT pg_sleep(60)"))
                            return None
                        return await original_commit(pool, runtime, limits=limits)

                    async def commit_then_hold(
                        *args: Any,
                        _orig: Any = original_transaction,
                        _done: asyncio.Event = commit_done,
                        _go: asyncio.Event = return_after_freeze,
                        **kwargs: Any,
                    ) -> Any:
                        outcome = await _orig(*args, **kwargs)
                        _done.set()
                        await _go.wait()
                        return outcome

                    runner_service.commit_next_tick = tick_wait
                    setattr(runner_service, transaction_name, commit_then_hold)
                    try:
                        await freezer.prepare()
                        clock.advance(1.0 / 120.0)
                        await asyncio.wait_for(tick_started.wait(), timeout=5.0)
                        command_started = time.monotonic()
                        commit_task = asyncio.create_task(command(session_id, name))
                        await asyncio.wait_for(commit_done.wait(), timeout=5.0)
                        await asyncio.wait_for(tick_waiting.wait(), timeout=5.0)

                        async def tick_in_database() -> bool:
                            return bool(
                                await admin.fetchval(
                                    "SELECT count(*) FROM pg_stat_activity "
                                    "WHERE pid <> pg_backend_pid() AND state = 'active' "
                                    "AND query LIKE '%pg_sleep%'"
                                )
                            )

                        await _wait_until_async(
                            tick_in_database,
                            timeout=5.0,
                            what=f"the {name} tick waiting in PostgreSQL before the freeze",
                        )
                        assert await tick_in_database(), (
                            f"{name}: the tick left its database wait before the freeze"
                        )
                        freezer.freeze()
                        return_after_freeze.set()
                        try:
                            response = await commit_task
                            # For pause and cancel the old tick is already gone when
                            # the answer arrives; the cleanup record belongs to the
                            # read that is still stuck.  Without _retire_task the
                            # command reaches its 5 s limit first, no read begins,
                            # and there is no record.
                            assert session_id in runner._cleanup_tasks, (
                                f"{name}: the tick was awaited instead of retired in background"
                            )
                        finally:
                            freezer.thaw()
                        elapsed = time.monotonic() - command_started
                        assert elapsed < 9.5, (name, elapsed)
                        assert_error(response, 503, "DATABASE_UNAVAILABLE")
                    finally:
                        runner_service.commit_next_tick = original_commit
                        setattr(runner_service, transaction_name, original_transaction)

                    expected = {
                        "pause": ("OPERATOR_PAUSED", "SESSION_PAUSED", False),
                        "cancel": ("CANCELLED", "SESSION_CANCELLED", False),
                        "speed": ("RUNNING", "SPEED_CHANGED", True),
                    }[name]
                    expected_state, event_type, has_task = expected
                    await _wait_until(
                        lambda _sid=session_id: _sid not in runner._cleanup_tasks,
                        timeout=10.0,
                        what=f"the {name} tick cleanup after the thaw",
                    )
                    await _wait_until(
                        lambda _sid=session_id, _has=has_task: (
                            _sid in runner._tasks if _has else _sid not in runner._tasks
                        ),
                        timeout=10.0,
                        what=f"the {name} session to have its expected task",
                    )
                    if has_task:
                        await _wait_until(
                            lambda _sid=session_id: live_task_count(_sid) == 1,
                            timeout=5.0,
                            what=f"the {name} session to have exactly one task",
                        )
                    else:
                        assert live_task_count(session_id) == 0
                    row = (await _runner_rows(owner, [session_id]))[session_id]
                    assert row["runner_state"] == expected_state, (name, row)
                    await one_change_event(session_id, event_type)
                    repeated = await command(session_id, name)
                    assert repeated.status_code == 200, (name, repeated.text[:400])
                    assert repeated.json()["runner_state"] == expected_state, name
                    await one_change_event(session_id, event_type)

                # Start and resume: frozen directly after the commit, no tick yet.
                for name in ("start", "resume"):
                    session_id = await new_session()
                    if name == "resume":
                        begun = await client.post(f"/api/v1/sessions/{session_id}/start")
                        assert begun.status_code == 200, begun.text[:300]
                        await _wait_until(
                            lambda _sid=session_id: _sid in runner._tasks,
                            timeout=5.0,
                            what="the resume candidate running",
                        )
                        stopped = await client.post(f"/api/v1/sessions/{session_id}/pause")
                        assert stopped.status_code == 200, stopped.text[:300]
                        await _wait_until(
                            lambda _sid=session_id: (
                                _sid not in runner._tasks and not runner._cleanup_tasks
                            ),
                            timeout=5.0,
                            what="the resume candidate paused with no task",
                        )
                    transaction_name = transaction_names[name]
                    original_transaction = originals[transaction_name]
                    commit_done = asyncio.Event()
                    continue_after_commit = asyncio.Event()

                    async def commit_then_hook2(
                        *args: Any,
                        _orig: Any = original_transaction,
                        _done: asyncio.Event = commit_done,
                        _go: asyncio.Event = continue_after_commit,
                        **kwargs: Any,
                    ) -> Any:
                        outcome = await _orig(*args, **kwargs)
                        _done.set()
                        await _go.wait()
                        return outcome

                    setattr(runner_service, transaction_name, commit_then_hook2)
                    try:
                        await freezer.prepare()
                        command_started = time.monotonic()
                        commit_task = asyncio.create_task(command(session_id, name))
                        await asyncio.wait_for(commit_done.wait(), timeout=5.0)
                        # No tick or task exists yet for this session.
                        assert session_id not in runner._tasks
                        await _wait_until(
                            lambda _sid=session_id: live_task_count(_sid) == 0,
                            timeout=2.0,
                            what=f"no {name} task before the answer",
                        )
                        freezer.freeze()
                        continue_after_commit.set()
                        try:
                            response = await commit_task
                        finally:
                            freezer.thaw()
                        elapsed = time.monotonic() - command_started
                        assert elapsed < 9.5, (name, elapsed)
                        assert_error(response, 503, "DATABASE_UNAVAILABLE")
                    finally:
                        setattr(runner_service, transaction_name, original_transaction)

                    await _wait_until(
                        lambda: not runner._cleanup_tasks,
                        timeout=10.0,
                        what=f"the {name} cleanup to finish after the thaw",
                    )
                    await _wait_until(
                        lambda _sid=session_id: _sid in runner._tasks,
                        timeout=10.0,
                        what=f"the {name} session to get its one task after the thaw",
                    )
                    await _wait_until(
                        lambda _sid=session_id: live_task_count(_sid) == 1,
                        timeout=5.0,
                        what=f"the {name} session to have exactly one task",
                    )
                    row = (await _runner_rows(owner, [session_id]))[session_id]
                    assert row["runner_state"] == "RUNNING", (name, row)
                    event_type = "SESSION_STARTED" if name == "start" else "SESSION_RESUMED"
                    await one_change_event(session_id, event_type)
                    repeated = await command(session_id, name)
                    assert repeated.status_code == 200, (name, repeated.text[:400])
                    assert repeated.json()["runner_state"] == "RUNNING", name
                    await one_change_event(session_id, event_type)
                    await _wait_until(
                        lambda _sid=session_id: live_task_count(_sid) == 1,
                        timeout=5.0,
                        what=f"still exactly one task after repeating {name}",
                    )

                assert not runner._cleanup_tasks
                await _wait_until(
                    lambda: (
                        app_pool.engine.pool.checkedout() == 0
                        and tech_pool.engine.pool.checkedout() == 0
                    ),
                    timeout=10.0,
                    what="all connections returned after the tick-in-flight commands",
                )
        finally:
            runner_service.commit_next_tick = original_commit
            for name, original in originals.items():
                setattr(runner_service, name, original)
            freezer.thaw()
            if runner is not None:
                await runner.stop()
            await app_pool.dispose()
            await tech_pool.dispose()
            freezer.close()

    asyncio.run(scenario())


# --------------------------------------------------------------------------------------
# Incomplete announced bodies: a command whose body never completes must not run
# --------------------------------------------------------------------------------------


def _announced_raw_request(
    api_server: support.ApiServer,
    method: str,
    path: str,
    mode: str,
    *,
    body: bytes = b"",
    declared: int | None = None,
) -> dict[str, Any]:
    """Asynchronous body modes on a raw socket; returns what the server sent (or none)."""

    parsed = urlsplit(api_server.base_url)
    assert parsed.hostname is not None and parsed.port is not None
    connection = socket.create_connection((parsed.hostname, parsed.port), timeout=6.0)
    connection.settimeout(3.0)
    started = time.monotonic()
    try:
        if mode == "reset":
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        head = f"{method} {path} HTTP/1.1\r\nHost: {parsed.hostname}:{parsed.port}\r\n"
        if mode in ("chunked-no-end", "broken-chunk"):
            head += "Transfer-Encoding: chunked\r\nContent-Type: application/json\r\n"
        elif mode == "no-body-close":
            head += "Connection: close\r\n"
        else:
            length = declared if declared is not None else len(body) + 20
            head += f"Content-Length: {length}\r\nContent-Type: application/json\r\n"
            if mode not in ("open-408",):
                head += "Connection: close\r\n"
        connection.sendall((head + "\r\n").encode("ascii"))
        if mode == "short-closed":
            connection.sendall(b'{"x":1')
            connection.shutdown(socket.SHUT_WR)
        elif mode == "short-reset":
            connection.sendall(b'{"x":1')
            connection.close()
            return {
                "status": None,
                "elapsed": time.monotonic() - started,
                "raw": b"",
                "error": "reset",
            }
        elif mode == "none-closed" or mode == "write-side-closed":
            connection.shutdown(socket.SHUT_WR)
        elif mode == "chunked-no-end":
            connection.sendall(b"1\r\nx\r\n")
            connection.shutdown(socket.SHUT_WR)
        elif mode == "broken-chunk":
            connection.sendall(b"ZZ\r\n")
        elif mode == "open-408":
            pass
        elif mode == "complete-nonjson":
            connection.sendall(body)
        elif mode == "no-body-close":
            time.sleep(0.1)
            connection.shutdown(socket.SHUT_WR)
        elif mode == "json-longer":
            connection.sendall(body)
            connection.shutdown(socket.SHUT_WR)
        else:
            raise AssertionError(mode)

        chunks: list[bytes] = []
        error = None
        connection.settimeout(12.0 if mode == "open-408" else 2.5)
        while True:
            try:
                chunk = connection.recv(65536)
            except (TimeoutError, ConnectionResetError, OSError) as exc:
                error = type(exc).__name__
                break
            if not chunk:
                break
            chunks.append(chunk)
        raw = b"".join(chunks)
        status = None
        if raw.startswith(b"HTTP/"):
            status = int(raw.split(b"\r\n", 1)[0].split()[1])
        return {"status": status, "elapsed": time.monotonic() - started, "raw": raw, "error": error}
    finally:
        with contextlib.suppress(OSError):
            connection.close()


def _four_command_sessions(
    api_client: httpx.Client, vehicle_id: str, scenario_id: str
) -> dict[str, uuid.UUID]:
    """Fresh sessions for start (CREATED), pause/cancel (RUNNING), resume (paused)."""

    ids: dict[str, uuid.UUID] = {}
    for name in ("start", "pause", "resume", "cancel"):
        created = support.create_session(
            api_client, vehicle_id, scenario_id, target_version=TARGET_VERSION, speed=1
        )
        ids[name] = uuid.UUID(created["id"])
    for name in ("pause", "resume", "cancel"):
        response = api_client.post(f"/sessions/{ids[name]}/start")
        assert response.status_code == 200, (name, response.text[:300])
    paused = api_client.post(f"/sessions/{ids['resume']}/pause")
    assert paused.status_code == 200, paused.text[:300]
    return ids


def test_a_command_with_an_announced_but_incomplete_body_never_runs(
    api_server: support.ApiServer, api_client: httpx.Client, db_urls: DatabaseUrls
) -> None:
    """Every row of the incomplete-announced-body table, read back from DB."""

    vehicle = support.create_vehicle(api_client)
    scenario = support.scenario_id_by_slug(api_client, "healthy")
    command_events = {
        "start": "SESSION_STARTED",
        "resume": "SESSION_RESUMED",
        "pause": "SESSION_PAUSED",
        "cancel": "SESSION_CANCELLED",
    }
    initial_state = {
        "start": "CREATED",
        "pause": "RUNNING",
        "resume": "OPERATOR_PAUSED",
        "cancel": "RUNNING",
    }
    path = "/api/v1/sessions/{}/{}"

    async def inspect(
        ids: dict[str, uuid.UUID],
    ) -> tuple[dict[str, dict[str, Any]], dict[str, list[str]]]:
        async with support.connected(db_urls.admin_dsn) as owner:
            rows = await _runner_rows(owner, list(ids.values()))
            types = await _event_types(owner, list(ids.values()))
        return rows, types

    def cleanup(ids: dict[str, uuid.UUID]) -> None:
        for sid in ids.values():
            response = api_client.post(f"/sessions/{sid}/cancel")
            assert response.status_code == 200, response.text[:300]

    async def assert_refused(mode: str, *, expect_status: int | None = None) -> None:
        ids = _four_command_sessions(api_client, vehicle["id"], scenario)
        before_rows, before_events = await inspect(ids)
        assert {
            name: before_rows[sid]["runner_state"] for name, sid in ids.items()
        } == initial_state
        results: dict[str, dict[str, Any]] = {}
        if mode == "open-408":
            # Keep the RUNNING sessions' rows locked during the ten seconds so their
            # ticks cannot add unrelated events; read the unchanged rows before release.
            async with support.connected(db_urls.admin_dsn) as locker:
                lock_tx = locker.transaction()
                await lock_tx.start()
                try:
                    await locker.fetch(
                        "SELECT 1 FROM runner.runner_states "
                        "WHERE session_id = ANY($1::uuid[]) FOR UPDATE",
                        list(ids.values()),
                    )
                    with ThreadPoolExecutor(max_workers=4) as pool:
                        futures = {
                            name: pool.submit(
                                _announced_raw_request,
                                api_server,
                                "POST",
                                path.format(sid, name),
                                mode,
                            )
                            for name, sid in ids.items()
                        }
                        results = {name: future.result() for name, future in futures.items()}
                    after_rows, after_events = await inspect(ids)
                finally:
                    await lock_tx.rollback()
        else:
            for name, sid in ids.items():
                results[name] = _announced_raw_request(
                    api_server, "POST", path.format(sid, name), mode
                )
            if expect_status is not None:
                assert all(result["status"] == expect_status for result in results.values()), (
                    results
                )
            else:
                assert all(result["status"] != 200 for result in results.values()), results
            after_rows, after_events = await inspect(ids)
        for name, sid in ids.items():
            assert after_rows[sid]["runner_state"] == before_rows[sid]["runner_state"], (mode, name)
            assert after_rows[sid]["pause_reason"] == before_rows[sid]["pause_reason"], (mode, name)
            assert after_rows[sid]["speed"] == before_rows[sid]["speed"], (mode, name)
            assert after_rows[sid]["owner_epoch"] == before_rows[sid]["owner_epoch"], (mode, name)
            assert after_events[sid].count(command_events[name]) == before_events[sid].count(
                command_events[name]
            ), (mode, name, after_events[sid])
            non_telemetry = [e for e in after_events[sid] if e != "TELEMETRY_RECEIVED"]
            before_non_telemetry = [e for e in before_events[sid] if e != "TELEMETRY_RECEIVED"]
            assert non_telemetry == before_non_telemetry, (mode, name, non_telemetry)
        # The running sessions still have a live task: their virtual time goes on.
        running = {name: sid for name, sid in ids.items() if initial_state[name] == "RUNNING"}
        deadline = time.monotonic() + 3.0
        while True:
            later_rows, _ = await inspect(running)
            if all(
                int(later_rows[sid]["sim_ms"]) > int(after_rows[sid]["sim_ms"])
                for sid in running.values()
            ):
                break
            assert time.monotonic() < deadline, (mode, "a refused request stopped the running task")
            await asyncio.sleep(0.02)
        if mode in ("short-closed", "short-reset"):
            # A refused cancel leaves the session able to accept a normal cancel.
            response = api_client.post(f"/sessions/{ids['cancel']}/cancel")
            assert response.status_code == 200, (mode, response.text[:300])
            assert response.json()["runner_state"] == "CANCELLED"
            _, final_events = await inspect({"cancel": ids["cancel"]})
            assert final_events[ids["cancel"]].count("SESSION_CANCELLED") == 1
        cleanup(ids)

    async def scenario_run() -> None:
        for mode in ("short-closed", "short-reset", "none-closed", "write-side-closed"):
            await assert_refused(mode)
        await assert_refused("chunked-no-end")
        await assert_refused("broken-chunk", expect_status=400)
        await assert_refused("open-408", expect_status=408)

    asyncio.run(scenario_run())

    async def rest() -> None:

        # The two body-carrying commands still work when their JSON is complete.
        for mode in ("complete-nonjson",):
            ids = _four_command_sessions(api_client, vehicle["id"], scenario)
            before_rows, before_events = await inspect(ids)
            for name, sid in ids.items():
                result = _announced_raw_request(
                    api_server,
                    "POST",
                    path.format(sid, name),
                    mode,
                    body=b"not json at all",
                    declared=15,
                )
                assert result["status"] == 200, (mode, name, result)
            after_rows, after_events = await inspect(ids)
            assert after_rows[ids["start"]]["runner_state"] == "RUNNING"
            assert after_rows[ids["pause"]]["runner_state"] == "OPERATOR_PAUSED"
            assert after_rows[ids["resume"]]["runner_state"] == "RUNNING"
            assert after_rows[ids["cancel"]]["runner_state"] == "CANCELLED"
            for name, sid in ids.items():
                assert (
                    after_events[sid].count(command_events[name])
                    == before_events[sid].count(command_events[name]) + 1
                )
        cleanup(ids)

        # No body at all and the client closes at once: the request was complete.
        ids = _four_command_sessions(api_client, vehicle["id"], scenario)
        for name, sid in ids.items():
            _announced_raw_request(api_server, "POST", path.format(sid, name), "no-body-close")
        rows, _ = await inspect(ids)
        assert rows[ids["start"]]["runner_state"] == "RUNNING"
        assert rows[ids["pause"]]["runner_state"] == "OPERATOR_PAUSED"
        assert rows[ids["resume"]]["runner_state"] == "RUNNING"
        assert rows[ids["cancel"]]["runner_state"] == "CANCELLED"
        cleanup(ids)

        # 413 unchanged: a body above 64 KiB is refused and stores nothing.
        ids = _four_command_sessions(api_client, vehicle["id"], scenario)
        before_rows, before_events = await inspect({"pause": ids["pause"]})
        oversized = api_client.post(
            f"/sessions/{ids['pause']}/pause",
            content=b"x" * (MAX_REQUEST_BODY_BYTES + 1),
            headers={"Content-Type": "application/json"},
        )
        assert oversized.status_code == 413, oversized.text[:300]
        after_rows, after_events = await inspect({"pause": ids["pause"]})
        assert after_rows[ids["pause"]]["runner_state"] == before_rows[ids["pause"]]["runner_state"]
        assert after_events[ids["pause"]].count("SESSION_PAUSED") == before_events[
            ids["pause"]
        ].count("SESSION_PAUSED")
        cleanup(ids)

        # Speed and session creation need their body: a complete JSON announced longer must not run.
        ids = _four_command_sessions(api_client, vehicle["id"], scenario)
        speed_before, _ = await inspect({"pause": ids["pause"]})
        speed_body = json.dumps({"speed": 30}).encode()
        speed_result = _announced_raw_request(
            api_server,
            "PATCH",
            f"/api/v1/sessions/{ids['pause']}/speed",
            "json-longer",
            body=speed_body,
            declared=len(speed_body) + 9,
        )
        assert speed_result["status"] != 200, speed_result
        speed_after, speed_events = await inspect({"pause": ids["pause"]})
        assert speed_after[ids["pause"]]["speed"] == speed_before[ids["pause"]]["speed"]
        assert speed_after[ids["pause"]]["runner_state"] == "RUNNING"
        assert speed_events[ids["pause"]].count("SPEED_CHANGED") == 0
        cleanup(ids)

        before_count = len(support.list_items(api_client, "/sessions"))
        session_body = json.dumps(
            {
                "vehicle_id": vehicle["id"],
                "scenario_id": scenario,
                "target_version": TARGET_VERSION,
                "speed": 1,
            }
        ).encode()
        created_result = _announced_raw_request(
            api_server,
            "POST",
            "/api/v1/sessions",
            "json-longer",
            body=session_body,
            declared=len(session_body) + 9,
        )
        assert created_result["status"] != 201, created_result
        assert len(support.list_items(api_client, "/sessions")) == before_count

    asyncio.run(rest())


# --------------------------------------------------------------------------------------
# The two routes without a key against repetition end as a whole within one limit
# --------------------------------------------------------------------------------------

# A client that lost the answer looks for ten seconds (SETTLE_MS of the lab) and then sends
# again.  Whatever is stored later than that would be a second session.
CLIENT_LOOKS_SECONDS = 10.0
# The lock that counts the stored sessions does not concern a vehicle.
HINDERED = [
    (route, hindrance)
    for route in ("/vehicles", "/sessions")
    for hindrance in ("lock", "table", "pool", "reads", "commit")
    if (route, hindrance) != ("/vehicles", "lock")
]


class _CommitFreezer(_DatabaseFreezer):
    """Lets one COMMIT through to PostgreSQL and holds back everything after it."""

    armed = False

    def _pump(self, source: socket.socket, target: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while data := source.recv(65536):
                self._open.wait()
                target.sendall(data)
                if self.armed and b"COMMIT" in data:
                    self.armed = False
                    self.freeze()
        for end in (source, target):
            with contextlib.suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)


@pytest.mark.parametrize(("route", "hindrance"), HINDERED)
def test_a_create_route_ends_within_its_limit_and_stores_nothing_later(
    answer_database: DatabaseUrls, route: str, hindrance: str
) -> None:
    """The limit covers the pool, every statement and the read of the answer.

    Held up before the commit, the request answers 503 and no row appears after the
    hindrance is gone.  Held up at the commit or after it, the answer is 503 as well and
    the row is there at once, so a client that looks before it repeats finds it.
    """

    urls = answer_database

    async def scenario() -> None:
        from ota_sim.api.app import create_app

        freezer = _CommitFreezer(urls)
        app_url = freezer.app.render_as_string(hide_password=False)
        technician_url = freezer.technician.render_as_string(hide_password=False)
        app_pool, tech_pool = ApplicationPool(app_url), TechnicianPool(technician_url)
        settings = Settings(
            app_database_url=app_url,
            technician_database_url=technician_url,
            limits=load_settings().limits,
        )
        app = create_app(app_pool, tech_pool, settings)
        code = f"SYN-LIMIT-{uuid.uuid4().hex[:8]}"
        held = contextlib.AsyncExitStack()
        try:
            async with (
                support.connected(urls.owner_dsn) as owner,
                support.connected(urls.owner_dsn) as other,
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app),
                    base_url="http://testserver/api/v1",
                    timeout=60.0,
                ) as client,
            ):
                scenario_id = await owner.fetchval(
                    "SELECT id FROM private.scenario_presets WHERE slug = 'healthy'"
                )
                vehicle_id = await owner.fetchval(
                    "SELECT id FROM observed.vehicles WHERE synthetic_code = 'SYN-VEH-001'"
                )

                async def stored() -> int:
                    return await owner.fetchval(
                        "SELECT count(*) FROM observed.vehicles WHERE synthetic_code = $1", code
                    ) + await owner.fetchval("SELECT count(*) FROM runner.update_sessions")

                body = (
                    {"synthetic_code": code, "profile": "p", "last_confirmed_version": "v"}
                    if route == "/vehicles"
                    else {
                        "vehicle_id": str(vehicle_id),
                        "scenario_id": str(scenario_id),
                        "target_version": TARGET_VERSION,
                    }
                )
                assert await stored() == 0
                transaction = other.transaction()
                await transaction.start()
                if hindrance == "lock":
                    await other.execute("SELECT pg_advisory_xact_lock($1)", LIMIT_LOCK_KEY)
                elif hindrance == "table":
                    table = (
                        "observed.vehicles" if route == "/vehicles" else "runner.update_sessions"
                    )
                    await other.execute(f"LOCK TABLE {table} IN EXCLUSIVE MODE")
                elif hindrance == "pool":
                    for _ in range(10):
                        await held.enter_async_context(app_pool.begin())
                elif hindrance == "reads":
                    for _ in range(3):
                        await held.enter_async_context(tech_pool.begin())
                else:
                    freezer.armed = True

                begun = time.monotonic()
                response = await client.post(route, json=body)
                took = time.monotonic() - begun
                assert_error(response, 503, "DATABASE_UNAVAILABLE")
                assert COMMAND_TIMEOUT_SECONDS - 0.5 <= took < CLIENT_LOOKS_SECONDS, took

                # Seen by another connection at the moment of the answer, and never changed
                # by what comes after the hindrance.
                expected = 1 if hindrance in ("reads", "commit") else 0
                assert await stored() == expected
                await transaction.rollback()
                await held.aclose()
                freezer.thaw()
                until = time.monotonic() + 3.0
                while time.monotonic() < until:
                    assert await stored() == expected
                    await asyncio.sleep(0.1)
                await _wait_until(
                    lambda: (
                        app_pool.engine.pool.checkedout() + tech_pool.engine.pool.checkedout() == 0
                    ),
                    timeout=10.0,
                    what="every connection to return to its pool",
                )
                # The same request works again.
                again = await client.post(route, json=body)
                assert again.status_code == (409 if expected and route == "/vehicles" else 201)
        finally:
            freezer.thaw()
            await held.aclose()
            await app_pool.dispose()
            await tech_pool.dispose()
            freezer.close()

    asyncio.run(scenario())
