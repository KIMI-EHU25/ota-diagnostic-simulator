"""The overview of all sessions: numbers, rates, durations and open findings.

Everything is read from the technician views in one ``REPEATABLE READ READ ONLY``
transaction, so the numbers belong to one moment and add up while other connections
write. Durations are virtual time as the vehicles reported it. Where the reports do not
say when a download began, its duration is unknown; it is counted and never guessed.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Annotated, Any, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from ota_sim.api import schemas
from ota_sim.api import technician_views as views
from ota_sim.persistence.pools import TechnicianPool

RECENT_SESSIONS = 10
NAMED_FINDINGS = 20
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW")

Count = Annotated[int, Field(ge=0)]
# A share with exactly one decimal place, from 0.0 to 100.0.
Share = Annotated[str, StringConstraints(pattern=r"^(100\.0|[1-9]?[0-9]\.[0-9])$")]


class _Part(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class SessionGroups(_Part):
    """Every session is in exactly one of the seven groups."""

    total: Count
    created: Count
    running: Count
    paused: Count
    completed: Count
    failed: Count
    unconfirmed: Count
    cancelled: Count

    @model_validator(mode="after")
    def _adds_up(self) -> Self:
        groups = self.model_dump()
        if groups.pop("total") != sum(groups.values()):
            raise ValueError("the groups do not add up")
        return self


class Rates(_Part):
    """Of the sessions with a confirmed end; the others are not part of it."""

    denominator: Count
    completed_pct: Share | None
    failed_pct: Share | None


class Durations(_Part):
    """Virtual time from the first report of the download to the final report."""

    sample: Count
    left_out: Count
    median_ms: Count | None
    p95_ms: Count | None


class OpenFinding(_Part):
    session_id: str
    synthetic_code: str
    code: str
    severity: Literal["CRITICAL", "HIGH", "MEDIUM", "LOW"]
    detected_sim_ms: Count


class OpenFindings(_Part):
    total: Count
    critical: Count
    high: Count
    medium: Count
    low: Count
    items: list[OpenFinding] = Field(max_length=NAMED_FINDINGS)

    @model_validator(mode="after")
    def _adds_up(self) -> Self:
        if self.total != self.critical + self.high + self.medium + self.low:
            raise ValueError("the severities do not add up")
        if len(self.items) != min(self.total, NAMED_FINDINGS):
            raise ValueError("the named findings do not fit the number")
        return self


class Overview(_Part):
    as_of: datetime
    vehicles: Count
    sessions: SessionGroups
    rates: Rates
    durations: Durations
    open_findings: OpenFindings
    recent: list[schemas.SessionOut] = Field(max_length=RECENT_SESSIONS)

    @model_validator(mode="after")
    def _fits(self) -> Self:
        if self.durations.sample + self.durations.left_out != self.sessions.completed:
            raise ValueError("the durations do not fit the completed sessions")
        if self.rates.denominator != self.sessions.completed + self.sessions.failed:
            raise ValueError("the rates do not fit the confirmed ends")
        if len(self.recent) != min(self.sessions.total, RECENT_SESSIONS):
            raise ValueError("the newest sessions do not fit the number")
        return self


# ---------------------------------------------------------------------------
# Arithmetic, in whole numbers only
# ---------------------------------------------------------------------------


def rates(completed: int, failed: int) -> Rates:
    """One decimal place, half up; the second share is the rest, so both add up."""

    denominator = completed + failed
    if denominator == 0:
        return Rates(denominator=0, completed_pct=None, failed_pct=None)
    tenths = (2000 * completed + denominator) // (2 * denominator)

    def share(value: int) -> str:
        return f"{value // 10}.{value % 10}"

    return Rates(
        denominator=denominator, completed_pct=share(tenths), failed_pct=share(1000 - tenths)
    )


def durations(known: Sequence[int], left_out: int) -> Durations:
    """Median (the mean of the two middle values, half up) and nearest-rank P95."""

    values = sorted(known)
    n = len(values)
    if n == 0:
        return Durations(sample=0, left_out=left_out, median_ms=None, p95_ms=None)
    # With an odd number both middle places are the same one.
    median = (values[(n - 1) // 2] + values[n // 2] + 1) // 2
    rank = (95 * n + 99) // 100
    return Durations(sample=n, left_out=left_out, median_ms=median, p95_ms=values[rank - 1])


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------

_GROUPS = """
SELECT now() AS as_of,
       count(DISTINCT vehicle_id) AS vehicles,
       count(*) AS total,
       count(*) FILTER (WHERE runner_state = 'CREATED') AS created,
       count(*) FILTER (WHERE runner_state = 'RUNNING') AS running,
       count(*) FILTER (WHERE runner_state IN ('OPERATOR_PAUSED', 'RESTART_PAUSED')) AS paused,
       count(*) FILTER (WHERE runner_state = 'CANCELLED') AS cancelled,
       count(*) FILTER (
           WHERE runner_state = 'FINISHED' AND observed_outcome = 'COMPLETED') AS completed,
       count(*) FILTER (
           WHERE runner_state = 'FINISHED' AND observed_outcome = 'FAILED') AS failed,
       count(*) FILTER (
           WHERE runner_state = 'FINISHED'
             AND observed_outcome NOT IN ('COMPLETED', 'FAILED')) AS unconfirmed
FROM technician.sessions
"""

# For each completed session its final report, and the first report of the download when the
# report with the number before it is there as well. Without that one nobody knows whether the
# download began earlier.
_COMPLETED = """
SELECT (
           SELECT t.source_sim_ms FROM technician.telemetry_samples AS t
           WHERE t.session_id = s.id AND t.reported_stage = 'COMPLETED'
           ORDER BY t.source_sequence DESC LIMIT 1
       ) AS completed_ms,
       CASE WHEN first.source_sequence = 1 OR EXISTS (
           SELECT 1 FROM technician.telemetry_samples AS before
           WHERE before.session_id = s.id
             AND before.source_sequence = first.source_sequence - 1
       ) THEN first.source_sim_ms END AS began_ms
FROM technician.sessions AS s
LEFT JOIN LATERAL (
    SELECT t.source_sequence, t.source_sim_ms FROM technician.telemetry_samples AS t
    WHERE t.session_id = s.id AND t.reported_stage = 'DOWNLOADING'
    ORDER BY t.source_sequence LIMIT 1
) AS first ON true
WHERE s.runner_state = 'FINISHED' AND s.observed_outcome = 'COMPLETED'
"""

_SEVERITIES = """
SELECT severity, count(*) AS number FROM technician.findings
WHERE status = 'OPEN' GROUP BY severity
"""

_FINDINGS = """
SELECT CAST(f.session_id AS text) AS session_id, s.synthetic_code, f.code, f.severity,
       f.detected_sim_ms
FROM technician.findings AS f
JOIN technician.sessions AS s ON s.id = f.session_id
WHERE f.status = 'OPEN'
ORDER BY CASE f.severity WHEN 'CRITICAL' THEN 0 WHEN 'HIGH' THEN 1 WHEN 'MEDIUM' THEN 2 ELSE 3 END,
         s.created_at DESC, s.id DESC, f.code
LIMIT :limit
"""

_RECENT = f"""
SELECT {views.SESSION_COLUMNS} FROM technician.sessions
ORDER BY created_at DESC, id DESC LIMIT :limit
"""


async def _rows(
    conn: AsyncConnection, query: str, values: Mapping[str, Any] | None = None
) -> list[dict[str, Any]]:
    return [dict(row) for row in (await conn.execute(text(query), values or {})).mappings()]


async def read_overview(
    pool: TechnicianPool, session_out: Callable[[dict[str, Any]], schemas.SessionOut]
) -> Overview:
    """One overview of one moment; a stored value that does not fit refuses the answer."""

    async with views.read_moment(pool) as conn:
        (groups,) = await _rows(conn, _GROUPS)
        ends = await _rows(conn, _COMPLETED)
        severities = {row["severity"]: row["number"] for row in await _rows(conn, _SEVERITIES)}
        findings = await _rows(conn, _FINDINGS, {"limit": NAMED_FINDINGS})
        recent = await _rows(conn, _RECENT, {"limit": RECENT_SESSIONS})
    as_of, vehicles = groups.pop("as_of"), groups.pop("vehicles")
    known = [
        row["completed_ms"] - row["began_ms"]
        for row in ends
        if None not in row.values() and row["completed_ms"] >= row["began_ms"]
    ]
    try:
        return Overview(
            as_of=as_of,
            vehicles=vehicles,
            sessions=SessionGroups(**groups),
            rates=rates(groups["completed"], groups["failed"]),
            durations=durations(known, len(ends) - len(known)),
            open_findings=OpenFindings(
                total=sum(severities.values()),
                **{name.lower(): severities.get(name, 0) for name in SEVERITIES},
                items=[OpenFinding(**row) for row in findings],
            ),
            recent=[session_out(row) for row in recent],
        )
    except ValueError as exc:
        raise views._refuse("overview", exc) from None
