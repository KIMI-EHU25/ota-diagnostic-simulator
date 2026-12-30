"""comparison: the diagnostic report (JSON and HTML) and ground truth.

The report is made from the same snapshot builder as ``GET /diagnostics`` and from
the public events, samples and gaps read in *one* read-only REPEATABLE READ moment.
Every entry of the timeline is then compared with the stored public events by a
second, independent query in that same moment; a difference is a 500, never a
report. The content hash is SHA-256 over canonical JSON; ``generated_at`` and
``software_version`` stand outside the content.

Only the database reads happen on the event loop. After the rows are read, the
report models, the verification, the hash and the HTML page are built in one
worker thread at a time (a process-wide thread lock), so a very long report cannot
hold up other requests or run twice at once. The content appears once in the HTML.

The telemetry CSV renderer lives in ``ota_sim.api.telemetry_csv``; this module
keeps no second copy of it.

Ground truth reads only through the application pool and is behind the evaluator
token of the process settings. The order of answers is: 403, 404, 409, 200, and a
truth answer is never cached.
"""

from __future__ import annotations

import asyncio
import hmac
import html
import json
import logging
import threading
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, get_args
from uuid import UUID

from fastapi import APIRouter, Header, Request
from fastapi.responses import Response
from sqlalchemy import text

from ota_sim import ENGINE_VERSION
from ota_sim.api import contract_models as contract
from ota_sim.api import schemas
from ota_sim.api import technician_views as views
from ota_sim.api.errors import ApiError
from ota_sim.persistence.pools import ApplicationPool, TechnicianPool

logger = logging.getLogger("ota_sim.api.report")

# ---------------------------------------------------------------------------
# Fixed texts of the report
# ---------------------------------------------------------------------------

NOTICE = "Synthetic data. Not connected to any vehicle or manufacturer."

BASE_LIMITATIONS = (
    "All data are synthetic. Thresholds are design choices, not values of a manufacturer.",
    "A finding describes what the reports show. It does not name a cause.",
    "The end of the simulation is an event of the simulator, not of the vehicle.",
)
STILL_RUNNING = "The simulation is not over. This report shows the state at the cutoff."
ENDED_WITHOUT_FINAL = (
    "The simulation ended without a final report. Nothing is said about the end of the update."
)
NOT_RECORDED_LIMITATION = (
    "This session was recorded before assessments existed. None is added afterwards."
)

_LIFECYCLE_TEXT = {
    "SESSION_CREATED": "Session created",
    "SESSION_STARTED": "Simulation started",
    "SESSION_PAUSED": "Simulation paused",
    "SESSION_RESUMED": "Simulation resumed",
    "SPEED_CHANGED": "Playback speed changed",
    "RESTART_PAUSED": "Backend restarted, simulation paused",
    "SESSION_FINISHED": "Simulation ended",
    "SESSION_CANCELLED": "Simulation cancelled by the operator",
    "RESOURCE_LIMIT": "Simulation ended at a storage limit",
}

PUBLIC_EVENT_TYPES = frozenset(get_args(contract.EventType))
SAMPLE_COLUMNS = tuple(contract.Sample.model_fields)

REPORT_CSP = "default-src 'none'; style-src 'unsafe-inline'"


class ReportIncomplete(ValueError):
    """The report and the stored public events tell different stories."""


def _check_query(request: Request, allowed: frozenset[str]) -> None:
    """Refuse unknown or repeated query parameters without echoing their names."""

    seen: set[str] = set()
    for key, _value in request.query_params.multi_items():
        if key not in allowed:
            raise ApiError.validation("query", "unknown_parameter")
        if key in seen:
            raise ApiError.validation("query", "duplicate_parameter")
        seen.add(key)


def _json(value: Any) -> Any:
    """JSONB arrives decoded through SQLAlchemy; accept text defensively."""

    if isinstance(value, (bytes, bytearray)):
        value = bytes(value).decode("utf-8")
    if isinstance(value, str):
        return json.loads(value)
    return value


def _refuse(what: str, exc: BaseException) -> views.ContractRefused:
    """Log only locations and error types, never a stored or submitted value."""

    errors = getattr(exc, "errors", None)
    parts: list[str] = []
    if callable(errors):
        try:
            for item in errors()[:6]:
                loc = ".".join(
                    str(part) for part in item.get("loc", ()) if isinstance(part, (str, int))
                )
                parts.append(f"{loc or 'answer'}:{item.get('type', 'invalid')}")
        except Exception:  # pragma: no cover - defensive only
            parts = []
    reason = "; ".join(parts)[:300] if parts else type(exc).__name__
    logger.error("contract refused %s: %s", what, reason)
    return views.ContractRefused(what)


async def _rows(conn: Any, sql: str, params: Mapping[str, Any]) -> list[dict[str, Any]]:
    result = await conn.execute(text(sql), dict(params))
    return [dict(row) for row in result.mappings().all()]


async def _one(conn: Any, sql: str, params: Mapping[str, Any]) -> dict[str, Any] | None:
    result = await conn.execute(text(sql), dict(params))
    row = result.mappings().first()
    return dict(row) if row is not None else None


# ---------------------------------------------------------------------------
# Timeline texts
# ---------------------------------------------------------------------------


def _assessment_text(payload: Mapping[str, Any]) -> str:
    reasons: list[str] = []
    for check in payload["checks"]:
        if check["result"] in ("PASSED", "NOT_APPLICABLE"):
            continue
        reason = check["reason"]
        if reason not in reasons:
            reasons.append(reason)
    tail = " ".join(reasons) if reasons else "All applicable checks passed."
    return f"Assessment {payload['assessment']}: {tail}"


def timeline_text(kind: str, payload: Mapping[str, Any]) -> str:
    """The one sentence of a timeline entry; the kind decides the wording."""

    if kind == "REPORTED_STAGE":
        return f"The vehicle reports {payload['stage']}"
    if kind == "ASSESSMENT_CHANGED":
        return _assessment_text(payload)
    if kind.startswith("FINDING_"):
        status = kind.removeprefix("FINDING_").lower().replace("_", " ")
        return f"{payload['code']}: {status}"
    return _LIFECYCLE_TEXT[kind]


# ---------------------------------------------------------------------------
# Report content: one moment, then a second independent verification query
# ---------------------------------------------------------------------------

_REPORT_VERIFY_SQL = (
    "SELECT event_id, event_type, sim_ms, recorded_at, "
    "payload->>'occurrence_id' AS occurrence_id, "
    "payload->>'reported_stage' AS reported_stage, "
    "payload->>'reason' AS pause_reason, "
    "payload->>'assessment' AS assessment, "
    "payload->>'code' AS code, "
    "CASE WHEN event_type = 'ASSESSMENT_CHANGED' THEN payload END AS assessment_payload "
    "FROM technician.session_events "
    "WHERE session_id = :session_id AND event_id <= :up_to "
    "ORDER BY event_id"
)


def _stored_timeline_text(row: Mapping[str, Any]) -> str:
    """The one sentence a stored public event decides, or a refusal.

    An ASSESSMENT_CHANGED row must be a valid assessment body: the assessment of
    the line has to follow from its own stored checks, so a stored assessment
    changed from ABNORMAL to NORMAL_SUPPORTED is refused. A finding line is built
    from the stored finding code, never from the line itself.
    """

    kind = row["event_type"]
    if kind == "ASSESSMENT_CHANGED":
        payload = _json(row.get("assessment_payload"))
        try:
            contract.AssessmentBody.model_validate(payload)
            return _assessment_text(payload)  # type: ignore[arg-type]
        except (KeyError, TypeError, ValueError):
            raise ReportIncomplete(
                "timeline: the stored assessment does not follow from its checks"
            ) from None
    if kind.startswith("FINDING_"):
        code = row.get("code")
        if not isinstance(code, str) or not code:
            raise ReportIncomplete("timeline: the stored finding has no code")
        status = kind.removeprefix("FINDING_").lower().replace("_", " ")
        return f"{code}: {status}"
    text = _LIFECYCLE_TEXT.get(kind)
    if text is None:
        raise ReportIncomplete("timeline: the stored public event has no text")
    return text


def verify_report_content(
    content: contract.ReportContent, stored: Sequence[Mapping[str, Any]]
) -> None:
    """Compare every timeline entry with the stored public events of a second query.

    Equal counts are not enough: one entry can be left out and another invented.
    The comparison is on number, type, time, finding, assessment, text, reported
    stage and (for the barrier) the stored pause. Numbers, types, times and texts
    must agree exactly: the assessment and the finding code of a line are read back
    from the stored payload, not taken from the line itself.
    """

    def no(condition: bool, message: str) -> None:
        if condition:
            raise ReportIncomplete(message)

    cutoff = content.cutoff_event_id
    no(
        [row["event_id"] for row in stored] != list(range(1, cutoff + 1)),
        "stored public events: every number once, up to the cutoff",
    )
    no(
        any(row["event_type"] not in PUBLIC_EVENT_TYPES for row in stored),
        "an event type that is not public",
    )

    own = [
        (
            entry.event_id,
            entry.kind,
            entry.sim_ms,
            entry.recorded_at,
            entry.occurrence_id,
            entry.text,
        )
        for entry in content.timeline
        if entry.kind != "REPORTED_STAGE"
    ]
    expected = [
        (
            row["event_id"],
            row["event_type"],
            row["sim_ms"],
            row["recorded_at"],
            row["occurrence_id"],
            _stored_timeline_text(row),
        )
        for row in stored
        if row["event_type"] != "TELEMETRY_RECEIVED"
    ]
    no(
        own != expected,
        "timeline: number, type, time, finding, assessment or text of an entry "
        "differs from the stored event",
    )

    reports = [row for row in stored if row["event_type"] == "TELEMETRY_RECEIVED"]
    no(content.reports_received != len(reports), "number of reports")
    want = [
        (
            row["event_id"],
            row["sim_ms"],
            row["recorded_at"],
            f"The vehicle reports {row['reported_stage']}",
        )
        for index, row in enumerate(reports)
        if index == 0 or reports[index - 1]["reported_stage"] != row["reported_stage"]
    ]
    no(
        [
            (entry.event_id, entry.sim_ms, entry.recorded_at, entry.text)
            for entry in content.timeline
            if entry.kind == "REPORTED_STAGE"
        ]
        != want,
        "timeline: reported stages differ from the stored reports",
    )

    barrier = content.at_barrier
    if barrier is not None:
        pause = [row for row in stored if row["event_id"] == barrier.event_id]
        no(
            not pause
            or pause[0]["event_type"] != "SESSION_PAUSED"
            or pause[0]["sim_ms"] != barrier.barrier_sim_ms
            or pause[0].get("pause_reason") != "BARRIER",
            "the barrier is not a stored pause",
        )


@dataclass
class _ReportMaterial:
    """The rows of one report, read in one moment before any model is built."""

    session_id: UUID
    snapshot: contract.Snapshot
    events: list[dict[str, Any]]
    stored_rows: list[dict[str, Any]]
    barrier_sim_ms: int | None
    barrier_pause_event_id: int | None
    barrier_last_sample: Mapping[str, Any] | None
    sample_rows: list[dict[str, Any]]
    gap_rows: list[dict[str, Any]]
    heartbeat_ms: int


async def _read_report_material(conn: Any, session_id: UUID) -> _ReportMaterial:
    """Read every row a report needs, in the caller's REPEATABLE READ moment.

    Only database reads happen here. The rows are assembled into models, checked,
    hashed and rendered by :func:`_build_report` in one worker thread at a time.
    """

    snapshot = await views.build_snapshot(conn, session_id)
    cutoff = snapshot.last_event_id
    cutoff_sim_ms = snapshot.evaluated_sim_ms

    events = await _rows(
        conn,
        "SELECT event_id, sim_ms, recorded_at, event_type, payload "
        "FROM technician.session_events "
        "WHERE session_id = :session_id AND event_id <= :up_to ORDER BY event_id",
        {"session_id": session_id, "up_to": cutoff},
    )

    # The barrier: only a bundle session that was paused at its barrier second has
    # an "at the barrier" part, and it is made only from what was known before the
    # pause. A later change of a finding cannot reach it.
    comparison = await _one(
        conn,
        "SELECT comparison_id, barrier_sim_ms FROM technician.comparison_sessions "
        "WHERE session_id = :session_id",
        {"session_id": session_id},
    )
    barrier_sim_ms: int | None = None
    barrier_pause_event_id: int | None = None
    barrier_last_sample: Mapping[str, Any] | None = None
    if comparison is not None:
        barrier_sim_ms = int(comparison["barrier_sim_ms"])
        pause = None
        for row in events:
            if (
                row["event_type"] == "SESSION_PAUSED"
                and int(row["sim_ms"]) == barrier_sim_ms
                and _json(row["payload"]).get("reason") == "BARRIER"
            ):
                pause = row
                break
        if pause is not None:
            barrier_pause_event_id = int(pause["event_id"])
            barrier_last_sample = await _one(
                conn,
                f"SELECT {', '.join(SAMPLE_COLUMNS)} FROM technician.telemetry_samples "
                "WHERE session_id = :session_id AND delivered_sim_ms <= :barrier "
                "ORDER BY source_sequence DESC LIMIT 1",
                {"session_id": session_id, "barrier": barrier_sim_ms},
            )

    # Every report a finding refers to, the last report, and the last report before
    # the barrier.
    refs: set[int] = set()
    for finding in snapshot.findings:
        refs.update(int(value) for value in finding.sample_refs)
        for entry in finding.evidence_history:
            refs.update(int(value) for value in entry.sample_refs)
    if snapshot.evidence.state != "NONE":
        last = await _one(
            conn,
            "SELECT source_sequence FROM technician.telemetry_samples "
            "WHERE session_id = :session_id AND source_sim_ms = :source_sim_ms "
            "AND delivered_sim_ms = :delivered_sim_ms "
            "ORDER BY source_sequence DESC LIMIT 1",
            {
                "session_id": session_id,
                "source_sim_ms": snapshot.evidence.last_report_source_sim_ms,
                "delivered_sim_ms": snapshot.evidence.last_report_delivered_sim_ms,
            },
        )
        if last is not None:
            refs.add(int(last["source_sequence"]))
    if barrier_last_sample is not None and barrier_last_sample.get("source_sequence") is not None:
        refs.add(int(barrier_last_sample["source_sequence"]))

    sample_rows = (
        await _rows(
            conn,
            f"SELECT {', '.join(SAMPLE_COLUMNS)} FROM technician.telemetry_samples "
            "WHERE session_id = :session_id AND source_sequence = ANY(:refs) "
            "AND delivered_sim_ms <= :cutoff ORDER BY source_sequence",
            {"session_id": session_id, "refs": sorted(refs), "cutoff": cutoff_sim_ms},
        )
        if refs
        else []
    )

    heartbeat_ms = int(snapshot.policy.parameters["expected_heartbeat_ms"])
    gap_rows = await _rows(
        conn,
        "SELECT a, b FROM ("
        " SELECT source_sim_ms AS a, lead(source_sim_ms) OVER (ORDER BY source_sequence) AS b"
        " FROM technician.telemetry_samples"
        " WHERE session_id = :session_id AND heartbeat AND delivered_sim_ms <= :cutoff"
        ") AS gaps WHERE b - a > :heartbeat_ms ORDER BY a",
        {"session_id": session_id, "cutoff": cutoff_sim_ms, "heartbeat_ms": heartbeat_ms},
    )

    stored_rows = await _rows(conn, _REPORT_VERIFY_SQL, {"session_id": session_id, "up_to": cutoff})
    return _ReportMaterial(
        session_id=session_id,
        snapshot=snapshot,
        events=events,
        stored_rows=stored_rows,
        barrier_sim_ms=barrier_sim_ms,
        barrier_pause_event_id=barrier_pause_event_id,
        barrier_last_sample=barrier_last_sample,
        sample_rows=sample_rows,
        gap_rows=gap_rows,
        heartbeat_ms=heartbeat_ms,
    )


def _assemble_report_content(material: _ReportMaterial) -> contract.ReportContent:
    """Build the content model from the read rows; runs in the report worker thread."""

    snapshot = material.snapshot
    events = material.events
    timeline: list[dict[str, Any]] = []
    reports_received = 0
    previous_stage: str | None = None
    for row in events:
        kind = row["event_type"]
        payload = _json(row["payload"])
        if kind == "TELEMETRY_RECEIVED":
            reports_received += 1
            stage = payload["reported_stage"]
            if stage != previous_stage:
                timeline.append(
                    {
                        "event_id": row["event_id"],
                        "sim_ms": row["sim_ms"],
                        "recorded_at": row["recorded_at"],
                        "kind": "REPORTED_STAGE",
                        "text": f"The vehicle reports {stage}",
                        "occurrence_id": None,
                    }
                )
                previous_stage = stage
            continue
        occurrence_id = payload.get("occurrence_id") if kind.startswith("FINDING_") else None
        try:
            entry_text = timeline_text(kind, payload)
        except (KeyError, TypeError, ValueError) as exc:
            raise _refuse("timeline text", exc) from None
        timeline.append(
            {
                "event_id": row["event_id"],
                "sim_ms": row["sim_ms"],
                "recorded_at": row["recorded_at"],
                "kind": kind,
                "text": entry_text,
                "occurrence_id": occurrence_id,
            }
        )

    at_barrier: dict[str, Any] | None = None
    if material.barrier_pause_event_id is not None:
        barrier_sim_ms = int(material.barrier_sim_ms or 0)
        pause_id = material.barrier_pause_event_id
        last_report = (
            views.sample_from_row(material.barrier_last_sample)
            if material.barrier_last_sample is not None
            else None
        )
        barrier_diagnosis: Any = None
        for row in events:
            if row["event_type"] == "ASSESSMENT_CHANGED" and int(row["event_id"]) < pause_id:
                barrier_diagnosis = _json(row["payload"])
        at_barrier = {
            "barrier_sim_ms": barrier_sim_ms,
            "event_id": pause_id,
            "last_report": last_report,
            "report_age_ms": (
                barrier_sim_ms - last_report.source_sim_ms if last_report is not None else None
            ),
            "diagnosis": barrier_diagnosis,
        }

    samples = [views.sample_from_row(row) for row in material.sample_rows]
    gaps: list[dict[str, Any]] = [
        {
            "from_source_sim_ms": int(row["a"]),
            "to_source_sim_ms": int(row["b"]),
            "duration_ms": int(row["b"]) - int(row["a"]),
        }
        for row in material.gap_rows
    ]
    quiet = any(
        finding.code == "TELEMETRY_STALE" and finding.status == "OPEN"
        for finding in snapshot.findings
    )
    if quiet and snapshot.evidence.age_ms is not None:
        # An open silence is an open gap, also after an end without a final report.
        gaps.append(
            {
                "from_source_sim_ms": snapshot.evaluated_sim_ms - snapshot.evidence.age_ms,
                "to_source_sim_ms": None,
                "duration_ms": snapshot.evidence.age_ms,
            }
        )

    limitations: list[str] = list(BASE_LIMITATIONS)
    if snapshot.session.runner_state == "FINISHED" and snapshot.evidence.state in (
        "ENDED",
        "NONE",
    ):
        limitations.append(ENDED_WITHOUT_FINAL)
    if snapshot.session.runner_state not in ("FINISHED", "CANCELLED"):
        limitations.append(STILL_RUNNING)
    if snapshot.diagnosis_missing == "NOT_RECORDED":
        limitations.append(NOT_RECORDED_LIMITATION)

    session = snapshot.session
    report_session = {name: getattr(session, name) for name in contract.ReportSession.model_fields}
    data = {
        "report_version": 1,
        "data_label": "SYNTHETIC",
        "notice": NOTICE,
        "session": report_session,
        "cutoff_event_id": snapshot.last_event_id,
        "cutoff_sim_ms": snapshot.evaluated_sim_ms,
        "evidence": snapshot.evidence,
        "readings": snapshot.readings,
        "policy": snapshot.policy,
        "at_barrier": at_barrier,
        "diagnosis": snapshot.diagnosis,
        "diagnosis_missing": snapshot.diagnosis_missing,
        "diagnosis_event_id": snapshot.diagnosis_event_id,
        "diagnosis_since_sim_ms": snapshot.diagnosis_since_sim_ms,
        "last_diagnosis": snapshot.last_diagnosis,
        "findings": snapshot.findings,
        "reports_received": reports_received,
        "timeline": timeline,
        "samples": samples,
        "gaps": gaps,
        "limitations": limitations,
    }
    try:
        return contract.ReportContent.model_validate(data)
    except ValueError as exc:
        raise _refuse("report content", exc) from None


# The report work is CPU heavy for a very long session: one report at a time, from
# its reads to its HTML, with the CPU part in a worker thread and never on the event
# loop. The lock is process-wide (not per event loop) so several event loops in tests
# share the same limit, and it guards no data.
_REPORT_WORKER_LOCK = threading.Lock()


@asynccontextmanager
async def _report_slot() -> AsyncIterator[None]:
    """Hold the one report place; waiting requests only read their rows when it is free.

    Polling acquires the thread lock without blocking a worker thread (or an event
    loop), so a cancelled waiter can never leave the lock held.
    """

    while not _REPORT_WORKER_LOCK.acquire(blocking=False):
        await asyncio.sleep(0.005)
    try:
        yield
    finally:
        _REPORT_WORKER_LOCK.release()


def _build_report(
    material: _ReportMaterial, *, as_html: bool
) -> tuple[contract.Report, str | None]:
    """Models, check, hash and HTML of one report; called in a worker thread."""

    content = _assemble_report_content(material)
    verify_report_content(content, material.stored_rows)
    try:
        report = contract.Report(
            generated_at=datetime.now(UTC),
            software_version=ENGINE_VERSION,
            content_sha256=contract.digest(content.model_dump(mode="json")),
            content=content,
        )
    except ValueError as exc:
        raise _refuse("report", exc) from None
    page = render_report_html(report) if as_html else None
    return report, page


async def _report(
    material: _ReportMaterial, *, as_html: bool
) -> tuple[contract.Report, str | None]:
    """Do all report work after the rows are read in a worker thread; the caller holds the slot."""

    return await asyncio.to_thread(_build_report, material, as_html=as_html)


# ---------------------------------------------------------------------------
# HTML: one self-contained page, dark on screen, black on white in print
# ---------------------------------------------------------------------------

_CSS = """
:root {
  color-scheme: dark;
  --bg: #0e1318; --fg: #e7edf3; --muted: #9fb0bf; --line: #2b3a47;
  --panel: #151d25; --accent: #7cc4ff; --warn: #ffcf70;
}
* { box-sizing: border-box; }
html { background: var(--bg); }
body {
  margin: 0 auto; max-width: 1180px; padding: 28px 24px 72px;
  background: var(--bg); color: var(--fg);
  font: 15px/1.55 system-ui, -apple-system, "Segoe UI", sans-serif;
  overflow-wrap: anywhere;
}
h1 { margin: 0 0 4px; font-size: 30px; letter-spacing: .01em; }
h2 {
  margin: 40px 0 10px; padding-bottom: 6px; font-size: 21px;
  border-bottom: 1px solid var(--line);
}
h3 { margin: 26px 0 8px; font-size: 17px; }
p { margin: 8px 0; }
.sub, .muted { color: var(--muted); }
.notice {
  padding: 12px 14px; border: 1px solid var(--line);
  border-left: 4px solid var(--accent); background: var(--panel);
}
table { width: 100%; border-collapse: collapse; margin: 10px 0 18px; font-size: 13.5px; }
th, td { padding: 6px 9px; border: 1px solid var(--line); text-align: left; vertical-align: top; }
th { background: var(--panel); color: var(--fg); font-weight: 600; }
code, pre { font-family: ui-monospace, "SFMono-Regular", Consolas, monospace; font-size: 12.5px; }
pre {
  white-space: pre-wrap; overflow-wrap: anywhere; background: var(--panel);
  border: 1px solid var(--line); padding: 12px;
}
ul { margin: 8px 0; padding-left: 22px; }
.finding {
  border: 1px solid var(--line); background: var(--panel);
  padding: 10px 16px; margin: 14px 0;
}
.hash { font-size: 14px; }
footer { margin-top: 40px; color: var(--muted); font-size: 12.5px; }
@media print {
  :root {
    color-scheme: light;
    --bg: #ffffff; --fg: #000000; --muted: #000000; --line: #000000;
    --panel: #ffffff; --accent: #000000; --warn: #000000;
  }
  html, body { background: #ffffff; color: #000000; }
  body { max-width: none; padding: 0; }
  th { background: #ffffff; color: #000000; }
  pre { background: #ffffff; }
  h2 { break-after: avoid; }
  table, tr, .finding { break-inside: avoid; }
}
"""


def _e(value: Any) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _display(value: Any) -> str:
    if value is None:
        return "—"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return str(value)


def _table(headers: Sequence[str], rows: Sequence[Sequence[Any]]) -> str:
    parts = ["<table><thead><tr>"]
    parts.extend(f"<th>{_e(header)}</th>" for header in headers)
    parts.append("</tr></thead><tbody>")
    for row in rows:
        parts.append("<tr>" + "".join(f"<td>{_e(_display(value))}</td>" for value in row) + "</tr>")
    parts.append("</tbody></table>")
    return "".join(parts)


def _pairs_table(pairs: Sequence[tuple[str, Any]]) -> str:
    return _table(("field", "value"), pairs)


def _readings_table(readings: Mapping[str, Any]) -> str:
    rows = []
    for name, reading in readings.items():
        last = reading.get("last")
        rows.append(
            [
                name,
                reading["state"],
                reading.get("value"),
                reading.get("at_sim_ms"),
                last.get("value") if last else None,
                last.get("at_sim_ms") if last else None,
            ]
        )
    return _table(("reading", "state", "value", "at_sim_ms", "last value", "last at_sim_ms"), rows)


def _diagnosis_html(diagnosis: Mapping[str, Any] | None, missing: str | None) -> str:
    if diagnosis is None:
        return f'<p class="muted">No present diagnosis ({_e(missing or "none")}).</p>'
    parts = [
        _pairs_table(
            [
                ("assessment", diagnosis["assessment"]),
                ("summary", diagnosis["summary"]),
                ("summary detail", diagnosis["summary_detail"]),
                ("summary evidence grade", diagnosis["summary_evidence_grade"]),
                ("suspended", diagnosis["suspended"]),
            ]
        ),
        "<h3>Checks</h3>",
        _table(
            (
                "code",
                "result",
                "reason code",
                "reason",
                "window start sim_ms",
                "required ms",
                "finding",
            ),
            [
                [
                    check["code"],
                    check["result"],
                    check["reason_code"],
                    check["reason"],
                    check.get("window_start_sim_ms"),
                    check.get("required_ms"),
                    check.get("occurrence_id"),
                ]
                for check in diagnosis["checks"]
            ],
        ),
    ]
    return "".join(parts)


def _session_section(content: Mapping[str, Any]) -> str:
    session = content["session"]
    return (
        '<section id="session"><h2>Session</h2>'
        + _pairs_table(
            [
                ("synthetic code", session["synthetic_code"]),
                ("vehicle profile", session["vehicle_profile"]),
                ("session id", session["id"]),
                ("vehicle id", session["vehicle_id"]),
                ("starting version", session["starting_version"]),
                ("target version", session["target_version"]),
                ("runner state", session["runner_state"]),
                ("observed outcome", session["observed_outcome"]),
                ("engine version", session["engine_version"]),
                ("created at", session["created_at"]),
                ("started at", session.get("started_at")),
                ("finished at", session.get("finished_at")),
            ]
        )
        + "</section>"
    )


def _present_section(content: Mapping[str, Any]) -> str:
    evidence = content["evidence"]
    policy = content["policy"]
    parts = [
        '<section id="present-state"><h2>Present state</h2>',
        _pairs_table(
            [
                ("cutoff event id", content["cutoff_event_id"]),
                ("cutoff sim_ms", content["cutoff_sim_ms"]),
                ("evidence state", evidence["state"]),
                ("last report source sim_ms", evidence.get("last_report_source_sim_ms")),
                ("last report delivered sim_ms", evidence.get("last_report_delivered_sim_ms")),
                ("report age ms", evidence.get("age_ms")),
                ("download started sim_ms", evidence.get("download_started_sim_ms")),
                ("policy version", policy["version"]),
                ("policy hash", policy["hash"]),
                ("policy parameters", policy["parameters"]),
                ("diagnosis missing", content.get("diagnosis_missing")),
                ("diagnosis event id", content.get("diagnosis_event_id")),
                ("diagnosis since sim_ms", content.get("diagnosis_since_sim_ms")),
            ]
        ),
        "<h3>Diagnosis</h3>",
        _diagnosis_html(content.get("diagnosis"), content.get("diagnosis_missing")),
    ]
    if content.get("last_diagnosis"):
        last = content["last_diagnosis"]
        parts.append("<h3>Last diagnosis before the end</h3>")
        parts.append(
            _pairs_table(
                [
                    ("event id", last["event_id"]),
                    ("since sim_ms", last["since_sim_ms"]),
                ]
            )
        )
        parts.append(_diagnosis_html(last["diagnosis"], None))
    parts.append("<h3>Readings</h3>")
    parts.append(_readings_table(content["readings"]))
    parts.append("</section>")
    return "".join(parts)


def _findings_section(content: Mapping[str, Any]) -> str:
    findings = content["findings"]
    parts = ['<section id="findings"><h2>Findings</h2>']
    if not findings:
        parts.append('<p class="muted">No finding was recorded for this session.</p>')
    for finding in findings:
        parts.append('<article class="finding">')
        parts.append(f"<h3>{_e(finding['code'])} — {_e(finding['status'])}</h3>")
        parts.append(
            _pairs_table(
                [
                    ("occurrence id", finding["occurrence_id"]),
                    ("code", finding["code"]),
                    ("scope", finding["scope"]),
                    ("classification", finding["classification"]),
                    ("severity", finding["severity"]),
                    ("evidence grade", finding["evidence_grade"]),
                    ("status", finding["status"]),
                    ("status reason", finding.get("status_reason")),
                    ("present support", finding["present_support"]),
                    ("first seen sim_ms", finding["first_seen_sim_ms"]),
                    ("detected sim_ms", finding["detected_sim_ms"]),
                    ("last seen sim_ms", finding["last_seen_sim_ms"]),
                    ("resolved sim_ms", finding.get("resolved_sim_ms")),
                    ("resolution", finding.get("resolution")),
                    ("sample refs", finding["sample_refs"]),
                    ("compared values", finding["compared_values"]),
                    ("threshold", finding["threshold"]),
                    ("suggested next check", finding["suggested_next_check"]),
                    ("uncertainty", finding["uncertainty"]),
                    ("policy version", finding["policy_version"]),
                ]
            )
        )
        parts.append("<h4>Evidence history</h4>")
        parts.append(
            _table(
                (
                    "phase",
                    "sim_ms",
                    "sample refs",
                    "compared values",
                    "threshold",
                    "reason",
                ),
                [
                    [
                        entry["phase"],
                        entry["sim_ms"],
                        entry["sample_refs"],
                        entry["compared_values"],
                        entry["threshold"],
                        entry.get("reason"),
                    ]
                    for entry in finding["evidence_history"]
                ],
            )
        )
        parts.append("</article>")
    parts.append("</section>")
    return "".join(parts)


def _barrier_section(content: Mapping[str, Any]) -> str:
    barrier = content.get("at_barrier")
    parts = ['<section id="at-barrier"><h2>At the barrier</h2>']
    if barrier is None:
        parts.append(
            '<p class="muted">This session was not paused at a bundle observation barrier.</p>'
        )
    else:
        parts.append(
            _pairs_table(
                [
                    ("barrier sim_ms", barrier["barrier_sim_ms"]),
                    ("pause event id", barrier["event_id"]),
                    ("report age ms", barrier.get("report_age_ms")),
                ]
            )
        )
        parts.append("<h3>Last report before the barrier</h3>")
        last_report = barrier.get("last_report")
        if last_report is None:
            parts.append('<p class="muted">No report was delivered before the barrier.</p>')
        else:
            parts.append(_pairs_table([(name, last_report.get(name)) for name in SAMPLE_COLUMNS]))
        parts.append("<h3>Diagnosis at the barrier</h3>")
        parts.append(_diagnosis_html(barrier.get("diagnosis"), None))
    parts.append("</section>")
    return "".join(parts)


def _timeline_section(content: Mapping[str, Any]) -> str:
    return (
        '<section id="timeline"><h2>Timeline</h2>'
        + _table(
            ("event id", "sim_ms", "recorded_at", "kind", "text", "occurrence id"),
            [
                [
                    entry["event_id"],
                    entry["sim_ms"],
                    entry["recorded_at"],
                    entry["kind"],
                    entry["text"],
                    entry.get("occurrence_id"),
                ]
                for entry in content["timeline"]
            ],
        )
        + "</section>"
    )


def _samples_section(content: Mapping[str, Any]) -> str:
    samples = content["samples"]
    parts = ['<section id="reports-used"><h2>Reports used</h2>']
    if not samples:
        parts.append('<p class="muted">No report is used in this report.</p>')
    else:
        parts.append(
            _table(
                SAMPLE_COLUMNS,
                [[sample.get(name) for name in SAMPLE_COLUMNS] for sample in samples],
            )
        )
    parts.append("</section>")
    return "".join(parts)


def _gaps_section(content: Mapping[str, Any]) -> str:
    gaps = content["gaps"]
    parts = ['<section id="gaps"><h2>Gaps</h2>']
    if not gaps:
        parts.append('<p class="muted">No gap between heartbeats was observed.</p>')
    else:
        parts.append(
            _table(
                ("from source sim_ms", "to source sim_ms", "duration ms"),
                [
                    [gap["from_source_sim_ms"], gap.get("to_source_sim_ms"), gap["duration_ms"]]
                    for gap in gaps
                ],
            )
        )
        if gaps[-1].get("to_source_sim_ms") is None:
            parts.append('<p class="muted">The last gap is still open at the cutoff.</p>')
    parts.append("</section>")
    return "".join(parts)


def _limitations_section(content: Mapping[str, Any]) -> str:
    items = "".join(f"<li>{_e(text)}</li>" for text in content["limitations"])
    return f'<section id="limitations"><h2>Limitations</h2><ul>{items}</ul></section>'


def _hash_section(report: Mapping[str, Any]) -> str:
    content = report["content"]
    canonical = json.dumps(
        content, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )
    return (
        '<section id="hash"><h2>Content hash</h2>'
        + _pairs_table(
            [
                ("content_sha256", report["content_sha256"]),
                ("generated_at", report["generated_at"]),
                ("software_version", report["software_version"]),
                ("report_version", content["report_version"]),
                (
                    "hash covers",
                    "canonical JSON of content: keys sorted by code point, no spaces, UTF-8",
                ),
            ]
        )
        + f'<p class="hash">Canonical content: <code>{_e(canonical)}</code></p>'
        + "</section>"
    )


def render_report_html(report: contract.Report) -> str:
    """One self-contained HTML page, in the contract's section order."""

    data = report.model_dump(mode="json")
    content = data["content"]
    parts = [
        "<!doctype html>",
        '<html lang="en">',
        "<head>",
        '<meta charset="utf-8">',
        '<meta name="viewport" content="width=device-width, initial-scale=1">',
        f"<title>Diagnostic report — {_e(content['session']['synthetic_code'])}</title>",
        f"<style>{_CSS}</style>",
        "</head>",
        "<body>",
        "<header>",
        "<h1>Diagnostic report</h1>",
        f'<p class="sub">{_e(content["session"]["synthetic_code"])} · '
        f"synthetic data · report version {_e(content['report_version'])} "
        f"· cutoff event {_e(content['cutoff_event_id'])} "
        f"at {_e(content['cutoff_sim_ms'])} ms</p>",
        "</header>",
        f'<section id="notice"><h2>Notice</h2>'
        f'<p class="notice">{_e(content["notice"])}</p></section>',
        _session_section(content),
        _present_section(content),
        _findings_section(content),
        _barrier_section(content),
        _timeline_section(content),
        _samples_section(content),
        _gaps_section(content),
        _limitations_section(content),
        _hash_section(data),
        "<footer>Generated from stored synthetic data only. "
        "No script, no external resource.</footer>",
        "</body>",
        "</html>",
    ]
    return "".join(parts)


# ---------------------------------------------------------------------------
# Ground truth
# ---------------------------------------------------------------------------

_GROUND_TRUTH_SQL = (
    "SELECT r.runner_state, p.slug, p.title, c.seed, c.config, "
    "t.internal_outcome, t.failure_reason, t.installed_version "
    "FROM runner.runner_states AS r "
    "JOIN private.simulation_configs AS c ON c.session_id = r.session_id "
    "JOIN private.scenario_presets AS p ON p.id = c.scenario_preset_id "
    "JOIN private.session_truth AS t ON t.session_id = r.session_id "
    "WHERE r.session_id = :session_id"
)
_TRANSITIONS_SQL = (
    "SELECT event_id, sim_ms, from_stage, to_stage, reason "
    "FROM private.state_transitions WHERE session_id = :session_id ORDER BY event_id"
)


def require_evaluator(token: str | None, expected: str | None) -> None:
    """Constant-time token check; an unset or empty configured token always refuses.

    ``expected`` comes from the process settings, never from the request. An empty
    setting is not a password that matches an empty header: it always answers 403.
    """

    supplied = token or ""
    wanted = expected or ""
    ok = bool(wanted) and hmac.compare_digest(supplied.encode("utf-8"), wanted.encode("utf-8"))
    if not ok:
        raise ApiError(403, "FORBIDDEN", message="Evaluator access is required.")


async def read_ground_truth(app_pool: ApplicationPool, session_id: UUID) -> contract.GroundTruth:
    """The evaluator-only truth, read through the application pool."""

    async with app_pool.connect() as conn:
        row = await _one(conn, _GROUND_TRUTH_SQL, {"session_id": session_id})
        if row is None:
            raise ApiError.not_found()
        state = row["runner_state"]
        if state not in ("FINISHED", "CANCELLED"):
            raise ApiError(
                409,
                "CONFLICT",
                message="The session has not ended.",
                details={"state": state},
            )
        transitions = await _rows(conn, _TRANSITIONS_SQL, {"session_id": session_id})
    data = {
        "session_id": session_id,
        "scenario_slug": row["slug"],
        "scenario_title": row["title"],
        "seed": int(row["seed"]),
        "config": _json(row["config"]),
        "internal_outcome": row["internal_outcome"],
        "failure_reason": row["failure_reason"],
        "installed_version": row["installed_version"],
        "transitions": tuple(transitions),
    }
    try:
        return contract.GroundTruth.model_validate(data)
    except ValueError as exc:
        raise _refuse("ground truth", exc) from None


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------

_ERROR_408 = {
    "model": schemas.ErrorEnvelope,
    "description": "The body was not complete within 10 s; nothing was done.",
}
_ERROR_413 = {"model": schemas.ErrorEnvelope, "description": "Body above 64 KiB."}
_ERROR_422 = {"model": schemas.ErrorEnvelope, "description": "Malformed input."}
_ERROR_500 = {"model": schemas.ErrorEnvelope, "description": "Unexpected error."}
_ERROR_503 = {
    "model": schemas.ErrorEnvelope,
    "description": ("The database is unavailable or its schema is not at the expected revision."),
}
# Only readiness and the two routes that create sessions need the default policy.
NEW_SESSION_503 = {
    "model": schemas.ErrorEnvelope,
    "description": (
        "The database is unavailable, its schema is not at the expected revision, or the "
        "default policy is missing (`DEFAULT_POLICY_MISSING`: run "
        "`python -m ota_sim.manage seed`)."
    ),
}
_ERROR_404 = {"model": schemas.ErrorEnvelope, "description": "Unknown id."}
_ERROR_403 = {"model": schemas.ErrorEnvelope, "description": "Evaluator access is required."}
_ERROR_409 = {
    "model": schemas.ErrorEnvelope,
    "description": "The state or an earlier request does not allow this; details say why.",
}

BASE_ERRORS: dict[int | str, dict[str, Any]] = {
    408: _ERROR_408,
    413: _ERROR_413,
    422: _ERROR_422,
    500: _ERROR_500,
    503: _ERROR_503,
}


def _responses(
    *,
    not_found: bool = False,
    forbidden: bool = False,
    conflict: bool = False,
    extra: dict[int | str, dict[str, Any]] | None = None,
) -> dict[int | str, dict[str, Any]]:
    responses = dict(BASE_ERRORS)
    if not_found:
        responses[404] = _ERROR_404
    if forbidden:
        responses[403] = _ERROR_403
    if conflict:
        responses[409] = _ERROR_409
    if extra:
        responses.update(extra)
    return responses


def build_router(
    technician_pool: TechnicianPool,
    app_pool: ApplicationPool,
    *,
    evaluator_token: str | None = None,
) -> APIRouter:
    """Build the report and ground-truth router for one configured evaluator token."""

    router = APIRouter(prefix="/api/v1")

    @router.get(
        "/sessions/{session_id}/report",
        response_model=contract.Report,
        responses=_responses(
            not_found=True,
            extra={
                200: {
                    "content": {
                        "application/json": {"schema": {"$ref": "#/components/schemas/Report"}},
                        "text/html": {"schema": {"type": "string"}},
                    },
                    "description": "JSON, or with format=html one self-contained page",
                }
            },
        ),
        tags=["reports"],
    )
    async def report(
        session_id: UUID, request: Request, format: Literal["json", "html"] = "json"
    ) -> Response:
        """The complete diagnostic report of one session, JSON or HTML."""

        _check_query(request, frozenset({"format"}))
        async with _report_slot():
            try:
                async with views.read_moment(technician_pool) as conn:
                    material = await _read_report_material(conn, session_id)
                built, page = await _report(material, as_html=format == "html")
            except views.SessionAbsent:
                raise ApiError.not_found() from None
            except ReportIncomplete as exc:
                # The check's fixed text says which comparison failed; no stored or
                # submitted value is in it and the report itself is never sent.
                logger.error("report verification refused: %s", exc)
                raise ApiError(500, "INTERNAL_ERROR") from None
            except views.ContractRefused:
                raise ApiError(500, "INTERNAL_ERROR") from None
            if format == "json":
                return Response(built.model_dump_json(), media_type="application/json")
            if page is None:  # pragma: no cover - as_html is true for format=html
                raise ApiError(500, "INTERNAL_ERROR")
            return Response(
                page,
                media_type="text/html; charset=utf-8",
                headers={
                    "Content-Security-Policy": REPORT_CSP,
                    "X-Content-Type-Options": "nosniff",
                    "Cache-Control": "no-store",
                },
            )

    @router.get(
        "/sessions/{session_id}/ground-truth",
        response_model=contract.GroundTruth,
        responses=_responses(not_found=True, forbidden=True, conflict=True),
        tags=["evaluation"],
    )
    async def truth(
        session_id: UUID,
        request: Request,
        x_evaluator_token: Annotated[str | None, Header()] = None,
    ) -> Response:
        """Evaluator-only truth, only after the session has ended."""

        _check_query(request, frozenset())
        require_evaluator(x_evaluator_token, evaluator_token)
        try:
            answer = await read_ground_truth(app_pool, session_id)
        except views.ContractRefused:
            raise ApiError(500, "INTERNAL_ERROR") from None
        return Response(
            answer.model_dump_json(),
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    return router
