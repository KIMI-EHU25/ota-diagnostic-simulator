"""Technician reads: diagnostics, history and live answers.

Only the technician pool and the technician views are used. A snapshot is read in
one ``REPEATABLE READ READ ONLY`` transaction. Every answer is validated by the
published contract models before it is returned; a refusal is logged (reason only,
never a stored value) and surfaces as :class:`ContractRefused`, never as data.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import itertools
import json
import logging
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from ota_sim.api import contract_models as contract
from ota_sim.persistence.pools import TechnicianPool

logger = logging.getLogger("ota_sim.api.technician")

MAX_CURSOR_LENGTH = 512
DEFAULT_LIMIT = 50
MAX_LIMIT = 200
# One bound for every number a caller may submit as a cursor, bound or page start:
# at most ten digits and far below 2**63, so no stored number comparison can overflow.
MAX_PUBLIC_NUMBER = 9_999_999_999

SESSION_COLUMNS = (
    "id, vehicle_id, starting_version, target_version, runner_state, pause_reason, "
    "speed, sim_ms, last_event_id, observed_outcome, duplicate_count, late_count, "
    "policy_hash, engine_version, created_at, started_at, finished_at, "
    "synthetic_code, vehicle_profile"
)
SAMPLE_COLUMNS = tuple(contract.Sample.model_fields)
FINDING_COLUMNS = (
    "occurrence_id",
    "code",
    "scope",
    "classification",
    "severity",
    "evidence_grade",
    "status",
    "status_reason",
    "first_seen_sim_ms",
    "detected_sim_ms",
    "last_seen_sim_ms",
    "resolved_sim_ms",
    "resolution",
    "sample_refs",
    "compared_values",
    "threshold",
    "suggested_next_check",
    "uncertainty",
    "evidence_history",
)


class SessionAbsent(Exception):
    """The session does not exist in the technician view."""


class ContractRefused(Exception):
    """A contract model refused a technician answer; the reason is only in the log."""


class BadQuery(Exception):
    """A list cursor or bound that cannot be honoured."""

    def __init__(self, location: str, reason: str) -> None:
        super().__init__(reason)
        self.location = location
        self.reason = reason


# ---------------------------------------------------------------------------
# achieved speed provider (registered by the application for RUNNING sessions)
# ---------------------------------------------------------------------------

_achieved_speed_provider: Callable[[UUID], float | None] | None = None


def set_achieved_speed_provider(
    provider: Callable[[UUID], float | None] | None,
) -> None:
    """Register the runner's achieved-speed accessor used by RUNNING snapshots."""

    global _achieved_speed_provider
    _achieved_speed_provider = provider


def achieved_speed_for(session_id: UUID) -> float | None:
    """The achieved speed of a running session, or None when there is no meter."""

    provider = _achieved_speed_provider
    if provider is None:
        return None
    value = provider(session_id)
    return float(value) if value is not None else None


# ---------------------------------------------------------------------------
# Contracts, logging and small conversion helpers
# ---------------------------------------------------------------------------


def _describe(exc: BaseException) -> str:
    """A reason for the log that never repeats a stored or submitted value."""

    errors = getattr(exc, "errors", None)
    if callable(errors):
        try:
            parts = []
            for item in errors()[:6]:
                loc = ".".join(
                    str(part) for part in item.get("loc", ()) if isinstance(part, (str, int))
                )
                parts.append(f"{loc or 'answer'}:{item.get('type', 'invalid')}")
            if parts:
                return "; ".join(parts)[:300]
        except Exception:  # pragma: no cover - defensive only
            pass
    return type(exc).__name__


def _refuse(what: str, exc: BaseException) -> ContractRefused:
    logger.error("contract refused %s: %s", what, _describe(exc))
    return ContractRefused(what)


def _validate(model: Any, data: Any, what: str) -> Any:
    try:
        return model.model_validate(data)
    except ValueError as exc:
        raise _refuse(what, exc) from None


def _json_value(value: Any) -> Any:
    """JSONB arrives decoded through SQLAlchemy; accept text defensively."""

    if isinstance(value, (str, bytes, bytearray)):
        if isinstance(value, (bytes, bytearray)):
            value = value.decode("utf-8")
        return json.loads(value)
    return value


def _decimal_text(value: Any) -> str:
    """Plain notation with no trailing zeros: the one way to write a number."""

    if isinstance(value, Decimal):
        return format(value.normalize(), "f")
    if isinstance(value, str):
        return format(Decimal(value).normalize(), "f")
    return format(Decimal(str(value)).normalize(), "f")


def _speed_value(value: Any) -> Any:
    """The view stores speed as text; the contract carries a number or instant."""

    if isinstance(value, str) and value != "instant":
        return int(value)
    return value


@asynccontextmanager
async def read_moment(pool: TechnicianPool) -> AsyncIterator[AsyncConnection]:
    """One read-only REPEATABLE READ transaction on the technician pool.

    The transaction is rolled back when the connection is released; nothing is
    written. All reads that belong to one answer use the same yielded connection.
    """

    async with pool.connect() as conn:
        await conn.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY"))
        yield conn


# ---------------------------------------------------------------------------
# Rows -> contract models
# ---------------------------------------------------------------------------


def policy_from_row(row: Mapping[str, Any]) -> contract.Policy:
    """Verify the stored policy against its hash and build the public policy."""

    canonical = row["canonical_json"]
    if isinstance(canonical, (bytes, bytearray)):
        canonical = bytes(canonical).decode("utf-8")
    try:
        digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    except Exception as exc:  # pragma: no cover - defensive only
        raise _refuse("policy", exc) from None
    if digest != row["hash"]:
        raise ContractRefused("policy hash")
    try:
        parsed = json.loads(canonical)
    except ValueError as exc:
        raise _refuse("policy json", exc) from None
    if not isinstance(parsed, dict):
        raise ContractRefused("policy shape")
    parameters = {
        key: value
        for key, value in parsed.items()
        if isinstance(value, (int, str))
        and not isinstance(value, bool)
        and key not in ("version", "schema_version", "policy_id", "profile")
    }
    return _validate(
        contract.Policy,
        {"version": row["version"], "hash": row["hash"], "parameters": parameters},
        "policy",
    )


def sample_from_row(row: Mapping[str, Any]) -> contract.Sample:
    """One delivered report, as the contract ``Sample``."""

    data = {name: row[name] for name in SAMPLE_COLUMNS if name in row}
    try:
        data["displayed_progress_pct"] = _decimal_text(row["displayed_progress_pct"])
        data["throughput_mbps"] = _decimal_text(row["throughput_mbps"])
    except (KeyError, ValueError, ArithmeticError) as exc:
        raise _refuse("sample decimals", exc) from None
    return _validate(contract.Sample, data, "sample")


def finding_from_row(
    row: Mapping[str, Any], *, policy_version: str, ended_without_final: bool
) -> contract.Finding:
    """One stored finding with the two fields the answer derives (DIA-12)."""

    data = {name: row[name] for name in FINDING_COLUMNS if name in row}
    data["compared_values"] = _json_value(row["compared_values"])
    data["evidence_history"] = _json_value(row["evidence_history"])
    status = row["status"]
    data["present_support"] = (
        "OPEN_AT_END"
        if status == "OPEN" and ended_without_final
        else "CONFIRMED"
        if status == "OPEN"
        else "NOT_CONFIRMED"
        if status == "SUSPENDED"
        else "CLOSED"
    )
    data["policy_version"] = policy_version
    return _validate(contract.Finding, data, "finding")


# ---------------------------------------------------------------------------
# The snapshot (GET diagnostics, comparison item, report present state, stream)
# ---------------------------------------------------------------------------


def _current(value: Any, at_sim_ms: int) -> dict[str, Any]:
    return {"state": "CURRENT", "value": value, "at_sim_ms": at_sim_ms, "last": None}


def _history(value: Any, at_sim_ms: int | None) -> dict[str, Any]:
    return {
        "state": "UNKNOWN",
        "value": None,
        "at_sim_ms": None,
        "last": None if at_sim_ms is None else {"value": value, "at_sim_ms": at_sim_ms},
    }


def _reading_not_applicable() -> dict[str, Any]:
    return {"state": "NOT_APPLICABLE", "value": None, "at_sim_ms": None, "last": None}


def _reading_not_reported() -> dict[str, Any]:
    return {"state": "NOT_REPORTED", "value": None, "at_sim_ms": None, "last": None}


def _readings(
    last: Mapping[str, Any] | None,
    sample_rows: Sequence[Mapping[str, Any]],
    state: str,
    body: contract.AssessmentBody | None,
    *,
    window_ms: int,
    heartbeat_ms: int,
) -> dict[str, Any]:
    """Every reading is built from the last delivered report (or its history)."""

    current = state in ("CURRENT", "FINAL")
    at = last["source_sim_ms"] if last is not None else None

    def measured(key: str, convert: Callable[[Any], Any] = lambda value: value) -> Any:
        if last is None:
            return _history(None, None)
        value = convert(last[key])
        return _current(value, at) if current else _history(value, at)

    if last is None:
        received = _history(None, None)
    else:
        pct = contract.received_pct(last["retained_bytes"], last["package_size_bytes"])
        received = _current(pct, at) if current else _history(pct, at)

    if last is None:
        latency = _history(None, None)
    elif last["latency_ms"] is None:
        latency = _reading_not_reported()
    else:
        latency = measured("latency_ms")

    eta: dict[str, Any]
    if last is None or not current:
        eta = _history(None, None)
    elif last["reported_stage"] != "DOWNLOADING":
        eta = _reading_not_applicable()
    else:
        # The tail of reports that stays in DOWNLOADING is the present download
        # run. A stage change, a missing report or an incomplete window leaves the
        # remaining time unknown: it is an estimate, never a promise.
        run: list[Mapping[str, Any]] = []
        for sample in reversed(sample_rows):
            if sample["reported_stage"] != "DOWNLOADING":
                break
            run.append(sample)
        run.reverse()
        window = [
            sample for sample in run if sample["source_sim_ms"] >= last["source_sim_ms"] - window_ms
        ]
        got = window[-1]["retained_bytes"] - window[0]["retained_bytes"] if len(window) > 1 else 0
        span = window[-1]["source_sim_ms"] - window[0]["source_sim_ms"] if len(window) > 1 else 0
        unbroken = all(
            later["source_sim_ms"] - earlier["source_sim_ms"] <= heartbeat_ms
            for earlier, later in itertools.pairwise(window)
        )
        complete = (
            span >= window_ms
            and got > 0
            and unbroken
            and bool(last["connected"])
            and not (
                body is not None and body.checks[3].reason_code in ("WINDOW_FILLING", "NO_TRANSFER")
            )
        )
        if complete:
            remaining = last["package_size_bytes"] - last["retained_bytes"]
            eta = _current(int(remaining * span // got), at)
        else:
            eta = _history(None, None)

    return {
        "stage": measured("reported_stage"),
        "owner_display_pct": measured("displayed_progress_pct", _decimal_text),
        "received_progress_pct": received,
        "retained_bytes": measured("retained_bytes"),
        "package_size_bytes": measured("package_size_bytes"),
        "throughput_mbps": measured("throughput_mbps", _decimal_text),
        "connected": measured("connected"),
        "retries": measured("retries"),
        "latency_ms": latency,
        "storage_available_bytes": measured("storage_available_bytes"),
        "reported_version": measured("reported_version"),
        "eta_ms": eta,
    }


def snapshot_from_rows(
    session_row: Mapping[str, Any],
    sample_rows: Sequence[Mapping[str, Any]],
    finding_rows: Sequence[Mapping[str, Any]],
    assessment_row: Mapping[str, Any] | None,
    policy_row: Mapping[str, Any],
    *,
    download_started_sim_ms: int | None,
    heartbeat_source_sim_ms: int | None,
    achieved_speed: float | None,
) -> contract.Snapshot:
    """Build and validate one Snapshot from technician rows of one database moment."""

    policy = policy_from_row(policy_row)
    session = session_row
    now = session["sim_ms"]
    runner_state = session["runner_state"]
    over = runner_state in ("FINISHED", "CANCELLED")
    last = sample_rows[-1] if sample_rows else None
    quiet = any(
        row["code"] == "TELEMETRY_STALE" and row["status"] == "OPEN" for row in finding_rows
    )
    outcome = session["observed_outcome"]
    final = outcome in contract.FINAL_STAGES
    if last is None:
        state = "NONE"
    elif final:
        state = "FINAL"
    elif over:
        state = "ENDED"
    elif quiet:
        state = "STALE"
    else:
        state = "CURRENT"

    if state in ("CURRENT", "STALE", "ENDED"):
        age_ms = now - heartbeat_source_sim_ms if heartbeat_source_sim_ms is not None else now
    else:
        age_ms = None

    evidence = {
        "state": state,
        "last_report_source_sim_ms": last["source_sim_ms"] if last is not None else None,
        "last_report_delivered_sim_ms": last["delivered_sim_ms"] if last is not None else None,
        "age_ms": age_ms,
        "download_started_sim_ms": download_started_sim_ms,
    }

    try:
        window_ms = int(policy.parameters["throughput_low_window_ms"])
        heartbeat_ms = int(policy.parameters["expected_heartbeat_ms"])
    except (KeyError, TypeError, ValueError) as exc:
        raise _refuse("policy parameters", exc) from None

    body: contract.AssessmentBody | None = None
    if assessment_row is not None:
        body = _validate(
            contract.AssessmentBody,
            _json_value(assessment_row["payload"]),
            "assessment",
        )

    readings = _readings(
        last, sample_rows, state, body, window_ms=window_ms, heartbeat_ms=heartbeat_ms
    )

    ended_without_final = over and state != "FINAL"
    findings = tuple(
        finding_from_row(
            row, policy_version=policy.version, ended_without_final=ended_without_final
        )
        for row in finding_rows
    )

    started = session["started_at"] is not None
    why = contract.missing_reason(started, over, state, body is not None)
    if why is None:
        diagnosis: contract.AssessmentBody | None = body
        diagnosis_missing = None
        diagnosis_event_id = assessment_row["event_id"] if assessment_row is not None else None
        diagnosis_since_sim_ms = assessment_row["sim_ms"] if assessment_row is not None else None
        last_diagnosis = None
    else:
        diagnosis = None
        diagnosis_missing = why
        diagnosis_event_id = None
        diagnosis_since_sim_ms = None
        last_diagnosis = (
            {
                "diagnosis": body,
                "event_id": assessment_row["event_id"],
                "since_sim_ms": assessment_row["sim_ms"],
            }
            if why == "RUN_ENDED" and assessment_row is not None and body is not None
            else None
        )

    speed = _speed_value(session["speed"])
    session_data = {
        "id": session["id"],
        "vehicle_id": session["vehicle_id"],
        "synthetic_code": session["synthetic_code"],
        "vehicle_profile": session["vehicle_profile"],
        "starting_version": session["starting_version"],
        "target_version": session["target_version"],
        "runner_state": runner_state,
        "pause_reason": session["pause_reason"],
        "speed": speed,
        "requested_speed": speed,
        "achieved_speed": achieved_speed if runner_state == "RUNNING" else None,
        "sim_ms": now,
        "last_event_id": session["last_event_id"],
        "event_numbering": "public-1",
        "observed_outcome": outcome,
        "duplicate_count": session["duplicate_count"],
        "late_count": session["late_count"],
        "policy_hash": session["policy_hash"],
        "engine_version": session["engine_version"],
        "created_at": session["created_at"],
        "started_at": session["started_at"],
        "finished_at": session["finished_at"],
    }

    return _validate(
        contract.Snapshot,
        {
            "session": session_data,
            "evaluated_sim_ms": now,
            "last_event_id": session["last_event_id"],
            "evidence": evidence,
            "readings": readings,
            "policy": policy,
            "diagnosis": diagnosis,
            "diagnosis_missing": diagnosis_missing,
            "diagnosis_event_id": diagnosis_event_id,
            "diagnosis_since_sim_ms": diagnosis_since_sim_ms,
            "last_diagnosis": last_diagnosis,
            "findings": findings,
        },
        "snapshot",
    )


# ---------------------------------------------------------------------------
# Reading the rows of one moment
# ---------------------------------------------------------------------------


async def _all(
    conn: AsyncConnection, sql: str, params: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    result = await conn.execute(text(sql), dict(params or {}))
    return [dict(row) for row in result.mappings().all()]


async def _first(
    conn: AsyncConnection, sql: str, params: Mapping[str, Any] | None = None
) -> dict[str, Any] | None:
    result = await conn.execute(text(sql), dict(params or {}))
    row = result.mappings().first()
    return dict(row) if row is not None else None


async def session_row(conn: AsyncConnection, session_id: UUID) -> dict[str, Any] | None:
    """The technician session row, or None."""

    return await _first(
        conn,
        f"SELECT {SESSION_COLUMNS} FROM technician.sessions WHERE id = :session_id",
        {"session_id": session_id},
    )


async def session_head(conn: AsyncConnection, session_id: UUID) -> int | None:
    """The public position of a session, or None when it does not exist."""

    row = await _first(
        conn,
        "SELECT last_event_id FROM technician.sessions WHERE id = :session_id",
        {"session_id": session_id},
    )
    return None if row is None else int(row["last_event_id"])


async def _policy_row(conn: AsyncConnection, policy_hash: str) -> dict[str, Any] | None:
    return await _first(
        conn,
        "SELECT hash, version, canonical_json FROM technician.diagnostic_policies "
        "WHERE hash = :policy_hash",
        {"policy_hash": policy_hash},
    )


async def _sample_rows(conn: AsyncConnection, session_id: UUID, limit: int) -> list[dict[str, Any]]:
    rows = await _all(
        conn,
        f"SELECT {', '.join(SAMPLE_COLUMNS)} FROM technician.telemetry_samples "
        "WHERE session_id = :session_id ORDER BY source_sequence DESC LIMIT :limit",
        {"session_id": session_id, "limit": limit},
    )
    rows.reverse()
    return rows


async def _finding_rows(conn: AsyncConnection, session_id: UUID) -> list[dict[str, Any]]:
    return await _all(
        conn,
        f"SELECT {', '.join(FINDING_COLUMNS)} FROM technician.findings "
        "WHERE session_id = :session_id "
        "ORDER BY first_seen_sim_ms, detected_sim_ms, code, occurrence_id",
        {"session_id": session_id},
    )


async def _assessment_row(conn: AsyncConnection, session_id: UUID) -> dict[str, Any] | None:
    return await _first(
        conn,
        "SELECT event_id, sim_ms, payload FROM technician.session_events "
        "WHERE session_id = :session_id AND event_type = 'ASSESSMENT_CHANGED' "
        "ORDER BY event_id DESC LIMIT 1",
        {"session_id": session_id},
    )


async def _sample_scalars(conn: AsyncConnection, session_id: UUID) -> tuple[int | None, int | None]:
    row = await _first(
        conn,
        "SELECT "
        "(SELECT source_sim_ms FROM technician.telemetry_samples "
        " WHERE session_id = :session_id AND heartbeat "
        " ORDER BY source_sequence DESC LIMIT 1) AS heartbeat_source_sim_ms, "
        "(SELECT source_sim_ms FROM technician.telemetry_samples "
        " WHERE session_id = :session_id AND reported_stage = 'DOWNLOADING' "
        " ORDER BY source_sequence LIMIT 1) AS download_started_sim_ms",
        {"session_id": session_id},
    )
    if row is None:
        return None, None
    return row["heartbeat_source_sim_ms"], row["download_started_sim_ms"]


async def build_snapshot(conn: AsyncConnection, session_id: UUID) -> contract.Snapshot:
    """Build the one Snapshot of ``session_id`` in the caller's transaction.

    Raises :class:`SessionAbsent` when the technician view has no such session and
    :class:`ContractRefused` when a stored part cannot be read or the contract model
    refuses the answer. No new transaction is opened here.
    """

    session = await session_row(conn, session_id)
    if session is None:
        raise SessionAbsent(str(session_id))
    policy_row = await _policy_row(conn, session["policy_hash"])
    if policy_row is None:
        raise ContractRefused("policy row")
    policy = policy_from_row(policy_row)
    try:
        window_ms = int(policy.parameters["throughput_low_window_ms"])
        heartbeat_ms = int(policy.parameters["expected_heartbeat_ms"])
    except (KeyError, TypeError, ValueError) as exc:
        raise _refuse("policy parameters", exc) from None
    sample_count = max(8, window_ms // max(1, heartbeat_ms) + 3)
    samples = await _sample_rows(conn, session_id, sample_count)
    findings = await _finding_rows(conn, session_id)
    assessment = await _assessment_row(conn, session_id)
    heartbeat_source, download_started = await _sample_scalars(conn, session_id)
    achieved = achieved_speed_for(session_id) if session["runner_state"] == "RUNNING" else None
    return snapshot_from_rows(
        session,
        samples,
        findings,
        assessment,
        policy_row,
        download_started_sim_ms=download_started,
        heartbeat_source_sim_ms=heartbeat_source,
        achieved_speed=achieved,
    )


async def read_diagnostics(pool: TechnicianPool, session_id: UUID) -> contract.Snapshot:
    """GET /sessions/{id}/diagnostics: one read-only REPEATABLE READ transaction."""

    async with read_moment(pool) as conn:
        return await build_snapshot(conn, session_id)


# ---------------------------------------------------------------------------
# Events (GET /events; the stream reuses the same row reader)
# ---------------------------------------------------------------------------


def _sample_join_columns() -> str:
    return ", ".join(f"t.{name} AS t_{name}" for name in SAMPLE_COLUMNS)


EVENT_SELECT = (
    "SELECT e.session_id, e.event_id, e.sim_ms, e.recorded_at, e.event_type, "
    "e.schema_version, e.payload, "
    + _sample_join_columns()
    + " FROM technician.session_events AS e"
    " LEFT JOIN technician.telemetry_samples AS t"
    " ON e.event_type = 'TELEMETRY_RECEIVED' AND t.session_id = e.session_id"
    " AND t.source_sequence = (e.payload->>'source_sequence')::bigint"
    " WHERE e.session_id = :session_id AND e.event_id > :after AND e.event_id <= :up_to"
    " ORDER BY e.event_id"
)


def event_from_row(row: Mapping[str, Any]) -> contract.Event:
    """One public event, with its report for TELEMETRY_RECEIVED."""

    sample = None
    if row.get("t_source_sequence") is not None:
        sample = sample_from_row(
            {name[2:]: value for name, value in row.items() if name.startswith("t_")}
        )
    data = {
        "session_id": row["session_id"],
        "event_id": row["event_id"],
        "sim_ms": row["sim_ms"],
        "recorded_at": row["recorded_at"],
        "event_type": row["event_type"],
        "schema_version": row["schema_version"],
        "payload": _json_value(row["payload"]),
        "sample": sample,
    }
    return _validate(contract.Event, data, "event")


async def select_events(
    conn: AsyncConnection,
    session_id: UUID,
    *,
    after: int = 0,
    up_to: int | None = None,
    limit: int | None = None,
) -> list[dict[str, Any]]:
    """Public event rows of one session, by public number, with report samples.

    Public numbers have no gaps, so a page that starts after ``after`` can only hold
    numbers up to ``after + limit``. The SQL upper bound is cut there as well as at
    ``up_to``: a page never scans the rows that lie after it, and the caller asks
    for ``limit + 1`` rows when it needs to know whether another page follows.
    """

    sql = EVENT_SELECT
    params: dict[str, Any] = {"session_id": session_id, "after": after}
    head_sql = "(SELECT last_event_id FROM technician.sessions WHERE id = :session_id)"
    if up_to is None:
        if limit is None:
            sql = sql.replace("e.event_id <= :up_to", f"e.event_id <= {head_sql}")
        else:
            sql = sql.replace("e.event_id <= :up_to", f"e.event_id <= LEAST({head_sql}, :page_end)")
            params["page_end"] = after + limit
    else:
        params["up_to"] = up_to if limit is None else min(up_to, after + limit)
    if limit is not None:
        sql += " LIMIT :limit"
        params["limit"] = limit
    return await _all(conn, sql, params)


def _encode_cursor(payload: Mapping[str, Any]) -> str:
    raw = json.dumps(dict(payload), sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return base64.urlsafe_b64encode(raw.encode("ascii")).decode("ascii").rstrip("=")


def _decode_cursor(raw: str) -> dict[str, Any]:
    if not isinstance(raw, str) or not raw or len(raw) > MAX_CURSOR_LENGTH:
        raise BadQuery("query.cursor", "invalid_cursor")
    try:
        padded = raw + "=" * (-len(raw) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (UnicodeError, ValueError, binascii.Error):
        raise BadQuery("query.cursor", "invalid_cursor") from None
    if not isinstance(data, dict):
        raise BadQuery("query.cursor", "invalid_cursor")
    return data


def _cursor_int(
    data: Mapping[str, Any], key: str, *, minimum: int = 0, maximum: int | None = None
) -> int:
    value = data.get(key)
    if type(value) is not int or value < minimum:
        raise BadQuery("query.cursor", "invalid_cursor")
    if maximum is not None and value > maximum:
        raise BadQuery("query.cursor", "invalid_cursor")
    return value


def decode_event_cursor(raw: str, session_id: UUID) -> tuple[int, int]:
    """Return (after_event_id, up_to_event_id) from an events cursor."""

    data = _decode_cursor(raw)
    if set(data) != {"v", "k", "s", "e", "u"}:
        raise BadQuery("query.cursor", "invalid_cursor")
    if type(data.get("v")) is not int or data.get("v") != 1:
        raise BadQuery("query.cursor", "invalid_cursor")
    if data.get("k") != "events" or data.get("s") != str(session_id):
        raise BadQuery("query.cursor", "invalid_cursor")
    after = _cursor_int(data, "e", maximum=MAX_PUBLIC_NUMBER)
    bound = _cursor_int(data, "u", maximum=MAX_PUBLIC_NUMBER)
    if after > bound:
        raise BadQuery("query.cursor", "invalid_cursor")
    return after, bound


def encode_event_cursor(session_id: UUID, event_id: int, up_to: int) -> str:
    return _encode_cursor({"v": 1, "k": "events", "s": str(session_id), "e": event_id, "u": up_to})


def decode_telemetry_cursor(raw: str, session_id: UUID) -> tuple[int, int]:
    """Return (after_source_sequence, up_to_sim_ms) from a telemetry cursor."""

    data = _decode_cursor(raw)
    if set(data) != {"v", "k", "s", "q", "u"}:
        raise BadQuery("query.cursor", "invalid_cursor")
    if type(data.get("v")) is not int or data.get("v") != 1:
        raise BadQuery("query.cursor", "invalid_cursor")
    if data.get("k") != "telemetry" or data.get("s") != str(session_id):
        raise BadQuery("query.cursor", "invalid_cursor")
    after = _cursor_int(data, "q", maximum=MAX_PUBLIC_NUMBER)
    bound = _cursor_int(data, "u", maximum=MAX_PUBLIC_NUMBER)
    return after, bound


def encode_telemetry_cursor(session_id: UUID, source_sequence: int, up_to_sim_ms: int) -> str:
    return _encode_cursor(
        {
            "v": 1,
            "k": "telemetry",
            "s": str(session_id),
            "q": source_sequence,
            "u": up_to_sim_ms,
        }
    )


def _check_limit(limit: int) -> int:
    if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
        raise BadQuery("query.limit", "out_of_range")
    return limit


async def read_events(
    pool: TechnicianPool,
    session_id: UUID,
    *,
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    up_to_event_id: int | None = None,
    after_event_id: int | None = None,
) -> contract.EventPage:
    """GET /sessions/{id}/events: a page of public events, in public number order."""

    limit = _check_limit(limit)
    if after_event_id is not None and cursor is not None:
        raise BadQuery("query.after_event_id", "not_with_a_cursor")
    bound: int | None = None
    after = 0
    if cursor is not None:
        after, bound = decode_event_cursor(cursor, session_id)
    if bound is not None and up_to_event_id is not None and up_to_event_id != bound:
        raise BadQuery("query.up_to_event_id", "differs_from_cursor")
    if after_event_id is not None:
        if after_event_id < 0 or after_event_id > MAX_PUBLIC_NUMBER:
            raise BadQuery("query.after_event_id", "out_of_range")
        after = after_event_id
    requested = bound if bound is not None else up_to_event_id
    if requested is not None and not 0 <= requested <= MAX_PUBLIC_NUMBER:
        raise BadQuery("query.up_to_event_id", "out_of_range")

    async with read_moment(pool) as conn:
        head = await session_head(conn, session_id)
        if head is None:
            raise SessionAbsent(str(session_id))
        bound_now = head if requested is None else min(head, requested)
        rows = await select_events(conn, session_id, after=after, up_to=bound_now, limit=limit + 1)

    if after >= bound_now:
        # Nothing lies after that position up to the bound. The EventPage model
        # accepts an empty page only with bound 0: no event, no bound.
        return _validate(
            contract.EventPage,
            {"items": (), "next_cursor": None, "up_to_event_id": 0},
            "event page",
        )
    page_rows = rows[:limit]
    if not page_rows:
        raise ContractRefused("event page is empty before its bound")
    events = tuple(event_from_row(row) for row in page_rows)
    numbers = [event.event_id for event in events]
    if numbers != list(range(after + 1, after + 1 + len(numbers))):
        raise ContractRefused("event numbers are not consecutive")
    more = len(rows) > limit
    next_cursor = encode_event_cursor(session_id, events[-1].event_id, bound_now) if more else None
    return _validate(
        contract.EventPage,
        {"items": events, "next_cursor": next_cursor, "up_to_event_id": bound_now},
        "event page",
    )


# ---------------------------------------------------------------------------
# Telemetry (GET /telemetry; CSV rows for the comparison renderer)
# ---------------------------------------------------------------------------


async def _telemetry_rows(
    conn: AsyncConnection,
    session_id: UUID,
    *,
    after: int,
    up_to: int,
    limit: int | None,
) -> list[dict[str, Any]]:
    sql = (
        f"SELECT {', '.join(SAMPLE_COLUMNS)} FROM technician.telemetry_samples "
        "WHERE session_id = :session_id AND delivered_sim_ms <= :up_to "
        "AND source_sequence > :after ORDER BY source_sequence"
    )
    params: dict[str, Any] = {
        "session_id": session_id,
        "after": after,
        "up_to": up_to,
    }
    if limit is not None:
        sql += " LIMIT :limit"
        params["limit"] = limit
    return await _all(conn, sql, params)


def _telemetry_position(
    session_id: UUID,
    *,
    cursor: str | None,
    up_to_sim_ms: int | None,
) -> tuple[int, int | None]:
    after = 0
    bound: int | None = None
    if cursor is not None:
        after, bound = decode_telemetry_cursor(cursor, session_id)
    if bound is not None and up_to_sim_ms is not None and up_to_sim_ms != bound:
        raise BadQuery("query.up_to_sim_ms", "differs_from_cursor")
    if up_to_sim_ms is not None and not 0 <= up_to_sim_ms <= MAX_PUBLIC_NUMBER:
        raise BadQuery("query.up_to_sim_ms", "out_of_range")
    return after, bound if bound is not None else up_to_sim_ms


async def read_telemetry(
    pool: TechnicianPool,
    session_id: UUID,
    *,
    limit: int = DEFAULT_LIMIT,
    cursor: str | None = None,
    up_to_sim_ms: int | None = None,
) -> contract.TelemetryPage:
    """GET /sessions/{id}/telemetry: a page of delivered reports by source_sequence."""

    limit = _check_limit(limit)
    after, requested = _telemetry_position(session_id, cursor=cursor, up_to_sim_ms=up_to_sim_ms)
    async with read_moment(pool) as conn:
        session = await session_row(conn, session_id)
        if session is None:
            raise SessionAbsent(str(session_id))
        bound_now = session["sim_ms"] if requested is None else min(session["sim_ms"], requested)
        rows = await _telemetry_rows(
            conn, session_id, after=after, up_to=bound_now, limit=limit + 1
        )

    page_rows = rows[:limit]
    samples = tuple(sample_from_row(row) for row in page_rows)
    more = len(rows) > limit
    next_cursor = (
        encode_telemetry_cursor(session_id, samples[-1].source_sequence, bound_now)
        if more
        else None
    )
    return _validate(
        contract.TelemetryPage,
        {"items": samples, "next_cursor": next_cursor, "up_to_sim_ms": bound_now},
        "telemetry page",
    )


async def read_telemetry_csv_rows(
    pool: TechnicianPool,
    session_id: UUID,
    *,
    cursor: str | None = None,
    up_to_sim_ms: int | None = None,
) -> tuple[str, str, str, list[dict[str, Any]]]:
    """All delivered reports up to the bound for the CSV renderer.

    Returns (synthetic_code, policy_version, policy_hash, rows); each row is first
    validated as a contract Sample so a damaged report is never exported.
    """

    after, requested = _telemetry_position(session_id, cursor=cursor, up_to_sim_ms=up_to_sim_ms)
    async with read_moment(pool) as conn:
        session = await session_row(conn, session_id)
        if session is None:
            raise SessionAbsent(str(session_id))
        policy_row = await _policy_row(conn, session["policy_hash"])
        if policy_row is None:
            raise ContractRefused("policy row")
        policy = policy_from_row(policy_row)
        bound_now = session["sim_ms"] if requested is None else min(session["sim_ms"], requested)
        rows = await _telemetry_rows(conn, session_id, after=after, up_to=bound_now, limit=None)
    for row in rows:
        sample_from_row(row)
    return session["synthetic_code"], policy.version, policy.hash, rows
