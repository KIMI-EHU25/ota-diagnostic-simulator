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
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from typing import Any
from urllib.parse import urlsplit

import asyncpg
import httpx
import pytest

from ota_sim.api import writes
from ota_sim.api.errors import (
    MAX_REQUEST_BODY_BYTES,
    RequestBodyLimitMiddleware,
    SafeApiMiddleware,
)
from ota_sim.persistence.pools import ApplicationPool, TechnicianPool
from ota_sim.persistence.settings import Settings, load_settings
from ota_sim.runner.clock import ManualClock
from ota_sim.runner.config import COMMAND_ANSWER_TIMEOUT_SECONDS, COMMAND_TIMEOUT_SECONDS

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

EXPECTED_ANSWERS: dict[tuple[str, str], dict[str, str]] = {
    ("/api/v1/health/live", "get"): {
        "200": SUCCESSFUL,
        "413": PAYLOAD_TOO_LARGE,
    },
    ("/api/v1/health/ready", "get"): {
        "200": SUCCESSFUL,
        "413": PAYLOAD_TOO_LARGE,
        "503": UNAVAILABLE,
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
        "503": UNAVAILABLE,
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
}

SUCCESS_SCHEMAS: dict[tuple[str, str], str] = {
    ("/api/v1/health/live", "get"): "LiveOut",
    ("/api/v1/health/ready", "get"): "ReadyOut",
    ("/api/v1/vehicles", "get"): "VehicleList",
    ("/api/v1/vehicles", "post"): "VehicleOut",
    ("/api/v1/vehicles/{vehicle_id}", "get"): "VehicleOut",
    ("/api/v1/scenarios", "get"): "ScenarioList",
    ("/api/v1/scenarios/{scenario_id}", "get"): "ScenarioOut",
    ("/api/v1/sessions", "get"): "SessionList",
    ("/api/v1/sessions", "post"): "SessionOut",
    ("/api/v1/sessions/{session_id}", "get"): "SessionOut",
    ("/api/v1/sessions/{session_id}/start", "post"): "SessionOut",
    ("/api/v1/sessions/{session_id}/pause", "post"): "SessionOut",
    ("/api/v1/sessions/{session_id}/resume", "post"): "SessionOut",
    ("/api/v1/sessions/{session_id}/cancel", "post"): "SessionOut",
    ("/api/v1/sessions/{session_id}/speed", "patch"): "SessionOut",
}

_LIVE_LIMIT_ROUTES = {
    ("/api/v1/sessions", "post"),
    ("/api/v1/sessions/{session_id}/start", "post"),
    ("/api/v1/sessions/{session_id}/resume", "post"),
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
            schema = details["content"]["application/json"]["schema"]
            if code.startswith("2"):
                assert schema == {"$ref": f"#/components/schemas/{SUCCESS_SCHEMAS[key]}"}, (
                    key,
                    code,
                    schema,
                )
            else:
                assert schema == {"$ref": "#/components/schemas/ErrorEnvelope"}, (key, code)

    # 413 is documented on every route; 429 only where a limit can refuse the write;
    # 409 on the session commands means the state, not a duplicate resource.
    assert {key for key, answers in EXPECTED_ANSWERS.items() if "413" in answers} == set(
        EXPECTED_ANSWERS
    )
    assert {key for key, answers in EXPECTED_ANSWERS.items() if "429" in answers} == (
        _LIVE_LIMIT_ROUTES
    )
    conflict_routes = {key for key, answers in EXPECTED_ANSWERS.items() if "409" in answers}
    assert conflict_routes == _COMMAND_ROUTES | {("/api/v1/vehicles", "post")}
    for key in _COMMAND_ROUTES:
        assert EXPECTED_ANSWERS[key]["409"] == SESSION_STATE_CONFLICT
        assert "already exists" not in EXPECTED_ANSWERS[key]["409"]
        assert "state" in EXPECTED_ANSWERS[key]["409"]
    assert EXPECTED_ANSWERS[("/api/v1/vehicles", "post")]["409"] == "Resource already exists."

    # 413 is the only new answer on the two health routes; readiness keeps its 503.
    assert set(EXPECTED_ANSWERS[("/api/v1/health/live", "get")]) == {"200", "413"}
    assert set(EXPECTED_ANSWERS[("/api/v1/health/ready", "get")]) == {"200", "413", "503"}

    assert MAX_REQUEST_BODY_BYTES == LIMIT
