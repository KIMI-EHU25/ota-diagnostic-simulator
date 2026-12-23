"""Opaque keyset cursors for the list endpoints.

A cursor is base64url-encoded, compact JSON holding the last row's unique sort key.
It is opaque to clients and validated strictly: wrong shape, wrong list kind or
wrong types all raise :class:`InvalidCursor`, which the route turns into a 422
without repeating the submitted value.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

MAX_CURSOR_LENGTH = 512


class InvalidCursor(ValueError):
    """The cursor is malformed or belongs to a different list."""


@dataclass(frozen=True, slots=True)
class VehicleCursor:
    created_at: datetime
    id: UUID


@dataclass(frozen=True, slots=True)
class SessionCursor:
    created_at: datetime
    id: UUID


@dataclass(frozen=True, slots=True)
class ScenarioCursor:
    slug: str
    version: int


def _encode(payload: dict[str, object]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return base64.urlsafe_b64encode(raw.encode("ascii")).decode("ascii").rstrip("=")


def _decode(raw: str) -> dict[str, object]:
    if not isinstance(raw, str) or not raw or len(raw) > MAX_CURSOR_LENGTH:
        raise InvalidCursor("cursor is malformed")
    try:
        padded = raw + "=" * (-len(raw) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(decoded.decode("utf-8"))
    except (UnicodeError, ValueError, binascii.Error):
        raise InvalidCursor("cursor is malformed") from None
    if not isinstance(data, dict):
        raise InvalidCursor("cursor is malformed")
    return data


def _check_header(data: dict[str, object], kind: str, keys: set[str]) -> None:
    if set(data) != keys:
        raise InvalidCursor("cursor is malformed")
    version = data.get("v")
    if type(version) is not int or version != 1:
        raise InvalidCursor("cursor is malformed")
    if data.get("k") != kind:
        raise InvalidCursor("cursor belongs to a different list")


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str) or not value or len(value) > 64:
        raise InvalidCursor("cursor is malformed")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise InvalidCursor("cursor is malformed") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None or parsed.utcoffset().total_seconds():
        raise InvalidCursor("cursor is malformed")
    return parsed.astimezone(UTC)


def _uuid(value: object) -> UUID:
    if not isinstance(value, str) or len(value) != 36:
        raise InvalidCursor("cursor is malformed")
    try:
        return UUID(value)
    except ValueError:
        raise InvalidCursor("cursor is malformed") from None


def encode_vehicle_cursor(created_at: datetime, vehicle_id: UUID) -> str:
    return _encode(
        {
            "v": 1,
            "k": "vehicles",
            "t": created_at.astimezone(UTC).isoformat(),
            "i": str(vehicle_id),
        }
    )


def decode_vehicle_cursor(raw: str) -> VehicleCursor:
    data = _decode(raw)
    _check_header(data, "vehicles", {"v", "k", "t", "i"})
    return VehicleCursor(created_at=_timestamp(data.get("t")), id=_uuid(data.get("i")))


def encode_session_cursor(created_at: datetime, session_id: UUID) -> str:
    return _encode(
        {
            "v": 1,
            "k": "sessions",
            "t": created_at.astimezone(UTC).isoformat(),
            "i": str(session_id),
        }
    )


def decode_session_cursor(raw: str) -> SessionCursor:
    data = _decode(raw)
    _check_header(data, "sessions", {"v", "k", "t", "i"})
    return SessionCursor(created_at=_timestamp(data.get("t")), id=_uuid(data.get("i")))


def encode_scenario_cursor(slug: str, version: int) -> str:
    return _encode({"v": 1, "k": "scenarios", "s": slug, "n": version})


def decode_scenario_cursor(raw: str) -> ScenarioCursor:
    data = _decode(raw)
    _check_header(data, "scenarios", {"v", "k", "s", "n"})
    slug = data.get("s")
    version = data.get("n")
    if not isinstance(slug, str) or not 1 <= len(slug) <= 64:
        raise InvalidCursor("cursor is malformed")
    if type(version) is not int or version < 1:
        raise InvalidCursor("cursor is malformed")
    return ScenarioCursor(slug=slug, version=version)
