"""The overview: seven groups that add up, rates, durations, open findings and isolation.

The sessions are rows written by the owner, so that each test has exactly the sessions it
needs. What the answer should be is worked out here a second time, in fractions and by the
definitions in words, and not with the functions of the program.
"""

from __future__ import annotations

import asyncio
import json
import math
import random
import threading
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from datetime import UTC, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal
from fractions import Fraction
from typing import Any

import asyncpg
import httpx
import pytest
from sqlalchemy import event

from ota_sim.api import overview
from ota_sim.api import technician_views as views
from ota_sim.api.schemas import SessionOut
from ota_sim.persistence.events import OwnerChangedPayload, append_event
from ota_sim.persistence.pools import ApplicationPool, TechnicianPool
from ota_sim.runner.store import commit_next_tick, start_session_transaction

from . import support
from .support import DatabaseUrls, connected
from .test_technician_equivalence import _start_read_server

pytestmark = pytest.mark.integration

ACTIVE = ("CREATED", "RUNNING", "OPERATOR_PAUSED", "RESTART_PAUSED")
GROUPS = ("created", "running", "paused", "completed", "failed", "unconfirmed", "cancelled")
BEGAN = datetime(2026, 1, 1, tzinfo=UTC)
# A report: its number, its time and the stage it names.
Report = tuple[int, int, str]


def whole_download(duration_ms: int, began_ms: int = 40_000) -> list[Report]:
    """The reports that say from when to when a download and its installation lasted."""

    return [
        (1, began_ms - 5_000, "CONNECTING"),
        (2, began_ms, "DOWNLOADING"),
        (3, began_ms + 5_000, "DOWNLOADING"),
        (4, began_ms + duration_ms, "COMPLETED"),
    ]


async def _insert(
    connection: asyncpg.Connection,
    state: str,
    outcome: str = "PENDING",
    reports: Sequence[Report] = (),
    *,
    vehicle: uuid.UUID | None = None,
    created_at: datetime | None = None,
    session_id: uuid.UUID | None = None,
    findings: Sequence[tuple[str, str, str]] = (),
) -> uuid.UUID:
    """One stored session; ``findings`` are code, severity and status."""

    session_id = session_id or uuid.uuid4()
    async with connection.transaction():
        if vehicle is None:
            vehicle = uuid.uuid4()
            await connection.execute(
                "INSERT INTO observed.vehicles (id, synthetic_code, profile, "
                "last_confirmed_version) VALUES ($1, $2, 'synthetic', 'SYN-1.4.0')",
                vehicle,
                f"SYN-{vehicle.hex[:10].upper()}",
            )
        await connection.execute(
            "INSERT INTO runner.update_sessions (id, vehicle_id, starting_version, "
            "target_version, policy_hash, engine_version, created_at) "
            "SELECT $1, $2, 'SYN-1.4.0', 'SYN-1.5.0', hash, '0.2.0', $3 "
            "FROM observed.diagnostic_policies WHERE version = '1.1.0'",
            session_id,
            vehicle,
            created_at or datetime.now(UTC),
        )
        over = state in ("FINISHED", "CANCELLED")
        await connection.execute(
            "INSERT INTO runner.runner_states (session_id, runner_state, sim_ms, started_at, "
            "finished_at) VALUES ($1, $2, 1000, $3, $4)",
            session_id,
            state,
            None if state == "CREATED" else BEGAN,
            BEGAN if over else None,
        )
        await connection.execute(
            "INSERT INTO observed.session_summaries (session_id, observed_outcome) VALUES ($1, $2)",
            session_id,
            outcome,
        )
        await connection.executemany(
            "INSERT INTO observed.telemetry_samples (session_id, source_sequence, source_sim_ms, "
            "delivered_sim_ms, heartbeat, terminal_report, reported_stage, retained_bytes, "
            "package_size_bytes, displayed_progress_pct, throughput_mbps, connected, retries, "
            "storage_available_bytes, reported_version, target_version, failure_code) "
            "VALUES ($1, $2, $3, $3, true, $4, $5, 0, 1000, 0, 0, true, 0, 0, 'SYN-1.4.0', "
            "'SYN-1.5.0', $6)",
            [
                (
                    session_id,
                    number,
                    at,
                    stage in ("COMPLETED", "FAILED", "CANCELLED"),
                    stage,
                    "TRANSFER_TIMEOUT" if stage == "FAILED" else None,
                )
                for number, at, stage in reports
            ],
        )
        for code, severity, status in findings:
            closed = status in ("RESOLVED", "ENDED_UNRESOLVED")
            await connection.execute(
                "INSERT INTO observed.findings (session_id, occurrence_id, code, scope, "
                "classification, severity, evidence_grade, status, first_seen_sim_ms, "
                "detected_sim_ms, last_seen_sim_ms, resolved_sim_ms, resolution, sample_refs, "
                "compared_values, threshold, suggested_next_check, uncertainty, "
                "evidence_history) VALUES ($1, $2, $3, 'session', 'OBSERVED_SYMPTOM', $4, "
                "'STRONG', $5, 100, 200, 300, $6, $7, '[1]', '{}', 't', 'n', 'u', '[]')",
                session_id,
                uuid.uuid4().hex,
                code,
                severity,
                status,
                300 if closed else None,
                {"RESOLVED": "RECOVERED", "ENDED_UNRESOLVED": status}.get(status),
            )
    return session_id


@pytest.fixture(scope="module")
def overview_urls(db_urls: DatabaseUrls, database_ready: DatabaseUrls) -> Iterator[DatabaseUrls]:
    database = support.derived_database_name(db_urls, "overview")
    support.drop_database(db_urls, database)
    try:
        support.bootstrap_session_database(db_urls.with_database(database))
        yield db_urls.with_database(database)
    finally:
        support.drop_database(db_urls, database)


@pytest.fixture(scope="module")
def reader(
    overview_urls: DatabaseUrls, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[httpx.Client]:
    """The real server without a runner: it reads, and no session moves."""

    server = _start_read_server(overview_urls, tmp_path_factory.mktemp("overview") / "log")
    try:
        with httpx.Client(base_url=server.api_url, timeout=30.0) as client:
            yield client
    finally:
        server.stop()


@pytest.fixture(autouse=True)
def empty_database(overview_urls: DatabaseUrls) -> None:
    support.reset_database(overview_urls)


def _store(urls: DatabaseUrls, write: Callable[[asyncpg.Connection], Any]) -> Any:
    async def scenario() -> Any:
        async with connected(urls.owner_dsn) as connection:
            return await write(connection)

    return asyncio.run(scenario())


def _read(client: httpx.Client) -> dict[str, Any]:
    response = client.get("/overview")
    assert response.status_code == 200, response.text[:500]
    assert response.headers["cache-control"] == "no-store"
    answer = response.json()
    groups = answer["sessions"]
    assert sum(groups[name] for name in GROUPS) == groups["total"]
    return answer


# --------------------------------------------------------------------------------------
# The groups
# --------------------------------------------------------------------------------------


def test_without_a_session_there_is_no_data_and_not_zero_percent(reader: httpx.Client) -> None:
    answer = _read(reader)
    datetime.fromisoformat(answer.pop("as_of"))
    assert answer == {
        "vehicles": 0,
        "sessions": dict.fromkeys(("total", *GROUPS), 0),
        "rates": {"denominator": 0, "completed_pct": None, "failed_pct": None},
        "durations": {"sample": 0, "left_out": 0, "median_ms": None, "p95_ms": None},
        "open_findings": {"total": 0, "critical": 0, "high": 0, "medium": 0, "low": 0, "items": []},
        "recent": [],
    }


@pytest.mark.parametrize(
    ("states", "group", "rate"),
    [
        ([("FINISHED", "COMPLETED")] * 2, "completed", ("100.0", "0.0")),
        ([("FINISHED", "FAILED")] * 2, "failed", ("0.0", "100.0")),
        ([("FINISHED", "UNCONFIRMED")] * 2, "unconfirmed", (None, None)),
        # A vehicle that reports CANCELLED has neither completed nor failed.
        ([("FINISHED", "CANCELLED")] * 2, "unconfirmed", (None, None)),
        # A cancelled session is cancelled, whatever the vehicle had said before.
        ([("CANCELLED", "PENDING"), ("CANCELLED", "COMPLETED")], "cancelled", (None, None)),
        ([("CREATED", "PENDING")] * 2, "created", (None, None)),
        # The final report is there, but the session still runs: it is not over.
        ([("RUNNING", "PENDING"), ("RUNNING", "COMPLETED")], "running", (None, None)),
        ([("OPERATOR_PAUSED", "PENDING"), ("RESTART_PAUSED", "FAILED")], "paused", (None, None)),
    ],
    ids=lambda value: value if isinstance(value, str) else "",
)
def test_sessions_of_one_kind_are_in_one_group(
    reader: httpx.Client,
    overview_urls: DatabaseUrls,
    states: list[tuple[str, str]],
    group: str,
    rate: tuple[str | None, str | None],
) -> None:
    async def write(connection: asyncpg.Connection) -> None:
        for state, outcome in states:
            await _insert(connection, state, outcome)

    _store(overview_urls, write)
    answer = _read(reader)
    assert answer["sessions"] == dict.fromkeys(GROUPS, 0) | {"total": 2, group: 2}
    rates = answer["rates"]
    assert (rates["completed_pct"], rates["failed_pct"]) == rate
    assert rates["denominator"] == (2 if group in ("completed", "failed") else 0)
    assert answer["vehicles"] == 2


def test_three_completed_one_failed_two_unconfirmed_and_one_cancelled(
    reader: httpx.Client, overview_urls: DatabaseUrls
) -> None:
    async def write(connection: asyncpg.Connection) -> list[uuid.UUID]:
        ids = []
        kinds = ["COMPLETED"] * 3 + ["FAILED"] + ["UNCONFIRMED"] * 2
        for n, outcome in enumerate(kinds):
            reports = whole_download(1_055_000) if outcome == "COMPLETED" else []
            stall = [("DOWNLOAD_STALLED", "HIGH", "OPEN")] if n == 4 else []
            ids.append(await _insert(connection, "FINISHED", outcome, reports, findings=stall))
        shared = await connection.fetchval(
            "SELECT vehicle_id FROM runner.update_sessions WHERE id = $1", ids[0]
        )
        ids.append(await _insert(connection, "CANCELLED", vehicle=shared))
        return ids

    ids = [str(one) for one in _store(overview_urls, write)]
    answer = _read(reader)
    listed = reader.get("/sessions").json()["items"]
    assert answer["recent"] == listed
    assert [one["id"] for one in listed] == ids[::-1]
    assert answer["vehicles"] == 6
    assert answer["sessions"] == {
        "total": 7,
        "created": 0,
        "running": 0,
        "paused": 0,
        "completed": 3,
        "failed": 1,
        "unconfirmed": 2,
        "cancelled": 1,
    }
    assert answer["rates"] == {"denominator": 4, "completed_pct": "75.0", "failed_pct": "25.0"}
    assert answer["durations"] == {
        "sample": 3,
        "left_out": 0,
        "median_ms": 1_055_000,
        "p95_ms": 1_055_000,
    }
    found = answer["open_findings"]
    assert found.pop("items") == [
        {
            "session_id": ids[4],
            "synthetic_code": next(s["synthetic_code"] for s in listed if s["id"] == ids[4]),
            "code": "DOWNLOAD_STALLED",
            "severity": "HIGH",
            "detected_sim_ms": 200,
        }
    ]
    assert found == {"total": 1, "critical": 0, "high": 1, "medium": 0, "low": 0}


def test_a_parameter_is_refused(reader: httpx.Client) -> None:
    assert reader.get("/overview", params={"limit": 5}).status_code == 422


# --------------------------------------------------------------------------------------
# Rates and durations, against a second calculation
# --------------------------------------------------------------------------------------


def _expected_rates(completed: int, failed: int) -> dict[str, Any]:
    denominator = completed + failed
    if not denominator:
        return {"denominator": 0, "completed_pct": None, "failed_pct": None}
    exact = Fraction(100 * completed, denominator)
    share = (Decimal(exact.numerator) / Decimal(exact.denominator)).quantize(
        Decimal("0.1"), rounding=ROUND_HALF_UP
    )
    return {
        "denominator": denominator,
        "completed_pct": str(share),
        "failed_pct": str(Decimal("100.0") - share),
    }


def _expected_durations(values: Sequence[int], left_out: int) -> dict[str, Any]:
    if not values:
        return {"sample": 0, "left_out": left_out, "median_ms": None, "p95_ms": None}
    # The median: as many values are below it as above it.
    ordered = sorted(values)
    while len(ordered) > 2:
        ordered = ordered[1:-1]
    mean = Fraction(sum(ordered), len(ordered))
    # Nearest rank: the smallest value that at least 95 of 100 do not exceed.
    p95 = min(
        v for v in values if Fraction(sum(w <= v for w in values), len(values)) >= Fraction(95, 100)
    )
    return {
        "sample": len(values),
        "left_out": left_out,
        "median_ms": math.floor(mean + Fraction(1, 2)),
        "p95_ms": p95,
    }


@pytest.mark.parametrize(
    ("completed", "failed", "shares"),
    [
        (0, 0, (None, None)),
        (0, 7, ("0.0", "100.0")),
        (3, 1, ("75.0", "25.0")),
        (1, 2, ("33.3", "66.7")),
        (2, 1, ("66.7", "33.3")),
        (1, 15, ("6.3", "93.7")),  # 6.25 is rounded up
        (1, 1999, ("0.1", "99.9")),  # 0.05 is rounded up
        (1, 2000, ("0.0", "100.0")),
    ],
)
def test_rates(completed: int, failed: int, shares: tuple[str | None, str | None]) -> None:
    answer = overview.rates(completed, failed).model_dump()
    assert (answer["completed_pct"], answer["failed_pct"]) == shares
    assert answer == _expected_rates(completed, failed)


@pytest.mark.parametrize(
    ("values", "median", "p95"),
    [
        ([], None, None),
        ([7], 7, 7),
        ([10, 21], 16, 21),  # 15.5 is rounded up
        ([1, 2, 9, 1000], 6, 1000),
        ([5] * 9, 5, 5),
        (range(1, 21), 11, 19),  # 20 values: place 19
        (range(1, 22), 11, 20),  # 21 values: place 20
    ],
)
def test_durations(values: Sequence[int], median: int | None, p95: int | None) -> None:
    mixed = random.Random(1).sample(list(values), len(values))
    answer = overview.durations(mixed, 3).model_dump()
    assert (answer["median_ms"], answer["p95_ms"]) == (median, p95)
    assert answer == _expected_durations(list(values), 3)


@pytest.mark.parametrize(
    ("reports", "duration"),
    [
        (whole_download(900_000), 900_000),
        # The very first report of all names the download already.
        ([(1, 2_000, "DOWNLOADING"), (2, 9_000, "COMPLETED")], 7_000),
        # A later loss does not matter, and a second download does not begin it anew.
        (
            [
                (1, 0, "CONNECTING"),
                (2, 5_000, "DOWNLOADING"),
                (7, 30_000, "TRANSFER_PAUSED"),
                (9, 40_000, "DOWNLOADING"),
                (30, 90_000, "COMPLETED"),
            ],
            85_000,
        ),
        # The report before the first one of the download never came.
        ([(1, 0, "CONNECTING"), (3, 10_000, "DOWNLOADING"), (4, 20_000, "COMPLETED")], None),
        ([(4, 10_000, "DOWNLOADING"), (5, 20_000, "COMPLETED")], None),
        # No report of the download at all.
        ([(1, 0, "CONNECTING"), (9, 20_000, "COMPLETED")], None),
        ([(9, 20_000, "COMPLETED")], None),
        # Completed, but the report that says so is not stored.
        ([(1, 0, "CONNECTING"), (2, 5_000, "DOWNLOADING")], None),
    ],
)
def test_a_download_without_a_known_begin_is_left_out_and_never_zero(
    reader: httpx.Client,
    overview_urls: DatabaseUrls,
    reports: list[Report],
    duration: int | None,
) -> None:
    _store(overview_urls, lambda c: _insert(c, "FINISHED", "COMPLETED", reports))
    known = [] if duration is None else [duration]
    assert _read(reader)["durations"] == _expected_durations(known, 1 - len(known))


def _random_population(seed: int) -> list[dict[str, Any]]:
    rng = random.Random(f"overview-{seed}")
    sessions = []
    vehicles = [uuid.UUID(int=rng.getrandbits(128), version=4) for _ in range(6)]
    for _ in range(rng.choice([5, 40, 90])):
        state = rng.choice([*ACTIVE, "CANCELLED", *["FINISHED"] * 6])
        outcome = rng.choice(["COMPLETED", "COMPLETED", "FAILED", "UNCONFIRMED", "CANCELLED"])
        if state in ACTIVE and rng.random() < 0.8:
            outcome = "PENDING"
        reports, number, at = [], 0, 0
        stages = ["CONNECTING"] * rng.randint(0, 2) + ["DOWNLOADING"] * rng.randint(0, 4)
        final = outcome if outcome in ("COMPLETED", "FAILED", "CANCELLED") else "VERIFYING"
        for stage in [*stages, final]:
            number, at = number + 1, at + rng.randint(1, 400_000)
            if stage == final or rng.random() > 0.15:
                reports.append((number, at, stage))
        severities = {"DOWNLOAD_STALLED": "HIGH", "TELEMETRY_STALE": "MEDIUM"} | {
            "VERIFICATION_FAILED": "CRITICAL",
            "EXCESSIVE_RETRIES": "LOW",
        }
        findings = [
            (code, severity, rng.choice(["OPEN", "SUSPENDED", "RESOLVED", "ENDED_UNRESOLVED"]))
            for code, severity in severities.items()
            if rng.random() < 0.3
        ]
        sessions.append(
            {
                "state": state,
                "outcome": outcome,
                "reports": reports,
                "vehicle": rng.choice(vehicles),
                # Several sessions have the same time, so that the ID decides their order.
                "created_at": BEGAN + timedelta(seconds=rng.randint(0, 20)),
                "session_id": uuid.UUID(int=rng.getrandbits(128), version=4),
                "findings": findings,
            }
        )
    return sessions


@pytest.mark.parametrize("seed", range(6))
def test_random_sessions_against_a_second_calculation(
    reader: httpx.Client, overview_urls: DatabaseUrls, seed: int
) -> None:
    sessions = _random_population(seed)

    async def write(connection: asyncpg.Connection) -> None:
        for vehicle in {one["vehicle"] for one in sessions}:
            await connection.execute(
                "INSERT INTO observed.vehicles (id, synthetic_code, profile, "
                "last_confirmed_version) VALUES ($1, $2, 'synthetic', 'SYN-1.4.0')",
                vehicle,
                f"SYN-{vehicle.hex[:10].upper()}",
            )
        for one in sessions:
            await _insert(connection, **one)

    _store(overview_urls, write)
    answer = _read(reader)

    def group(one: dict[str, Any]) -> str:
        if one["state"] in ("CREATED", "RUNNING", "CANCELLED"):
            return one["state"].lower()
        if one["state"] != "FINISHED":
            return "paused"
        return {"COMPLETED": "completed", "FAILED": "failed"}.get(one["outcome"], "unconfirmed")

    groups = Counter(map(group, sessions))
    assert answer["sessions"] == {"total": len(sessions)} | {name: groups[name] for name in GROUPS}
    assert answer["vehicles"] == len({one["vehicle"] for one in sessions})
    assert answer["rates"] == _expected_rates(groups["completed"], groups["failed"])
    known, unknown = [], 0
    for one in sessions:
        if group(one) == "completed":
            at = {number: ms for number, ms, _ in one["reports"]}
            download = [n for n, _, stage in one["reports"] if stage == "DOWNLOADING"]
            if download and (download[0] == 1 or download[0] - 1 in at):
                known.append(one["reports"][-1][1] - at[download[0]])
            else:
                unknown += 1
    assert answer["durations"] == _expected_durations(known, unknown)

    newest = sorted(sessions, key=lambda o: (o["created_at"], o["session_id"]), reverse=True)
    assert [one["id"] for one in answer["recent"]] == [str(o["session_id"]) for o in newest[:10]]
    rank = ["CRITICAL", "HIGH", "MEDIUM", "LOW"]
    found = [
        (rank.index(severity), place, code, str(one["session_id"]))
        for place, one in enumerate(newest)
        for code, severity, status in one["findings"]
        if status == "OPEN"
    ]
    numbers = Counter(rank[one[0]].lower() for one in found)
    named = answer["open_findings"].pop("items")
    assert answer["open_findings"] == {"total": len(found)} | {
        name.lower(): numbers[name.lower()] for name in rank
    }
    assert [(rank.index(f["severity"]), f["code"], f["session_id"]) for f in named] == [
        (severity, code, session) for severity, _, code, session in sorted(found)[:20]
    ]


# --------------------------------------------------------------------------------------
# One moment, and nothing but the technician's views
# --------------------------------------------------------------------------------------


def _session_out(row: dict[str, Any]) -> SessionOut:
    return SessionOut.model_validate(
        row | {"requested_speed": row["speed"], "event_numbering": "public-1"}
    )


def _read_here(urls: DatabaseUrls, statement: Callable[[str], None]) -> overview.Overview:
    """The overview in this process; ``statement`` hears of each statement when it is done."""

    async def scenario() -> overview.Overview:
        pool = TechnicianPool(urls.raw_env()["OTA_TECHNICIAN_DATABASE_URL"])

        @event.listens_for(pool.engine.sync_engine, "after_cursor_execute")
        def done(_c: Any, _cursor: Any, sql: str, *_rest: Any) -> None:
            statement(sql)

        try:
            return await overview.read_overview(pool, _session_out)
        finally:
            await pool.dispose()

    return asyncio.run(scenario())


def test_numbers_belong_to_one_moment_while_others_write(overview_urls: DatabaseUrls) -> None:
    async def write(connection: asyncpg.Connection) -> None:
        stall = [("DOWNLOAD_STALLED", "HIGH", "OPEN")]
        await _insert(connection, "FINISHED", "COMPLETED", whole_download(500), findings=stall)
        await _insert(connection, "RUNNING")

    def another_connection() -> None:
        """Commits a new session, and ends the one that was running."""

        async def change(connection: asyncpg.Connection) -> None:
            await write(connection)
            await connection.execute(
                "WITH over AS (UPDATE runner.runner_states SET runner_state = 'FINISHED', "
                "finished_at = now() WHERE runner_state = 'RUNNING' RETURNING session_id) "
                "UPDATE observed.session_summaries SET observed_outcome = 'FAILED' "
                "WHERE session_id IN (SELECT session_id FROM over)"
            )

        # The reader waits in its own event loop, so this needs a thread with another one.
        thread = threading.Thread(target=lambda: _store(overview_urls, change))
        thread.start()
        thread.join(timeout=30)
        assert not thread.is_alive()

    _store(overview_urls, write)
    statements: list[str] = []

    def heard(sql: str) -> None:
        statements.append(sql)
        # The moment begins with the first statement that reads something.
        if "technician." in sql:
            another_connection()

    answer = _read_here(overview_urls, heard)
    assert sum("technician." in sql for sql in statements) >= 4
    assert answer.sessions.model_dump() == dict.fromkeys(GROUPS, 0) | {
        "total": 2,
        "completed": 1,
        "running": 1,
    }
    assert answer.durations.sample == 1 and answer.open_findings.total == 1
    assert {one.runner_state for one in answer.recent} == {"FINISHED", "RUNNING"}
    # The others did write meanwhile.
    later = _read_here(overview_urls, lambda _: None)
    assert later.sessions.total == 2 * sum("technician." in sql for sql in statements) + 2


def test_only_views_of_the_technician_are_read(overview_urls: DatabaseUrls) -> None:
    _store(overview_urls, lambda c: _insert(c, "FINISHED", "COMPLETED", whole_download(500)))
    statements: list[str] = []
    _read_here(overview_urls, statements.append)
    read = " ".join(statements)
    for view in ("sessions", "telemetry_samples", "findings"):
        assert f"technician.{view}" in read, view
    for schema in ("private.", "runner.", "observed."):
        assert schema not in read, schema


@pytest.mark.parametrize("view", ["sessions", "telemetry_samples", "findings"])
def test_a_missing_right_gives_no_answer_at_all(
    reader: httpx.Client, overview_urls: DatabaseUrls, view: str
) -> None:
    _store(overview_urls, lambda c: _insert(c, "FINISHED", "COMPLETED", whole_download(500)))
    assert _read(reader)["sessions"]["total"] == 1

    def right(change: str) -> None:
        _store(overview_urls, lambda c: c.execute(change.format(f"technician.{view}")))

    right("REVOKE SELECT ON {} FROM ota_technician")
    try:
        refused = reader.get("/overview")
        assert refused.status_code == 503, refused.text
        assert set(refused.json()) == {"code", "message", "request_id", "details"}
        assert refused.json()["code"] == "SCHEMA_MISMATCH"
    finally:
        right("GRANT SELECT ON {} TO ota_technician")
    assert _read(reader)["sessions"]["total"] == 1


def test_a_value_that_does_not_fit_refuses_the_answer(
    reader: httpx.Client, overview_urls: DatabaseUrls
) -> None:
    """A severity that no rule has cannot be left out without a word."""

    _store(
        overview_urls,
        lambda c: _insert(c, "RUNNING", findings=[("EXCESSIVE_RETRIES", "INFO", "OPEN")]),
    )
    assert reader.get("/overview").status_code == 500


def test_of_many_open_findings_the_twenty_most_severe_and_newest_are_named(
    reader: httpx.Client, overview_urls: DatabaseUrls
) -> None:
    """31 open ones in 16 sessions of which most have ended; the closed ones do not count."""

    places = {"CRITICAL": 3, "HIGH": 9, "MEDIUM": 19}

    async def write(connection: asyncpg.Connection) -> list[uuid.UUID]:
        ids = []
        for n in range(16):
            # Two of the same time each, so that the ID decides between them.
            first = "CRITICAL" if n < 3 else "HIGH" if n < 12 else "MEDIUM"
            findings = [("DOWNLOAD_STALLED", first, "OPEN")]
            if n > 0:
                findings.append(("EXCESSIVE_RETRIES", "MEDIUM", "OPEN"))
            findings.append(("TELEMETRY_STALE", "CRITICAL", "ENDED_UNRESOLVED"))
            state, outcome = [("FINISHED", "UNCONFIRMED"), ("CANCELLED", "PENDING")][n % 2]
            if n == 5:
                state, outcome = "RUNNING", "PENDING"
            at = BEGAN + timedelta(seconds=n // 2)
            ids.append(await _insert(connection, state, outcome, created_at=at, findings=findings))
        return ids

    ids = _store(overview_urls, write)
    found = _read(reader)["open_findings"]
    assert {name: found[name] for name in ("total", "critical", "high", "medium", "low")} == {
        "total": 31,
        "critical": places["CRITICAL"],
        "high": places["HIGH"],
        "medium": places["MEDIUM"],
        "low": 0,
    }
    newest = sorted(range(16), key=lambda n: (n // 2, ids[n]), reverse=True)
    expected = [("CRITICAL", n, "DOWNLOAD_STALLED") for n in newest if n < 3]
    expected += [("HIGH", n, "DOWNLOAD_STALLED") for n in newest if 3 <= n < 12]
    for n in newest:
        expected += [("MEDIUM", n, "DOWNLOAD_STALLED")] if n >= 12 else []
        expected += [("MEDIUM", n, "EXCESSIVE_RETRIES")] if n > 0 else []
    assert [(f["severity"], f["session_id"], f["code"]) for f in found["items"]] == [
        (severity, str(ids[n]), code) for severity, n, code in expected[:20]
    ]


def test_an_ended_session_with_an_open_finding_is_named(
    reader: httpx.Client, overview_urls: DatabaseUrls
) -> None:
    """What was open at the end stays open; the session and its vehicle are in the lists."""

    stale = [("TELEMETRY_STALE", "MEDIUM", "OPEN")]
    session = _store(overview_urls, lambda c: _insert(c, "FINISHED", "UNCONFIRMED", findings=stale))
    answer = _read(reader)
    (named,) = answer["open_findings"]["items"]
    (listed,) = reader.get("/sessions").json()["items"]
    assert listed["runner_state"] == "FINISHED"
    assert named == {
        "session_id": str(session),
        "synthetic_code": listed["synthetic_code"],
        "code": "TELEMETRY_STALE",
        "severity": "MEDIUM",
        "detected_sim_ms": 200,
    }


def test_a_severity_beyond_the_named_findings_is_not_left_out_either(
    reader: httpx.Client, overview_urls: DatabaseUrls
) -> None:
    """Twenty findings are named; the one that does not fit is the next."""

    async def write(connection: asyncpg.Connection) -> None:
        for severity in ["HIGH"] * overview.NAMED_FINDINGS + ["INFO"]:
            await _insert(connection, "RUNNING", findings=[("DOWNLOAD_STALLED", severity, "OPEN")])

    _store(overview_urls, write)
    assert reader.get("/overview").status_code == 500


def test_pages_of_equal_times_lose_and_repeat_nothing_while_sessions_are_added(
    reader: httpx.Client, overview_urls: DatabaseUrls
) -> None:
    rng = random.Random(7)

    async def add(connection: asyncpg.Connection) -> None:
        """Four sessions, of the same time as the others and of later ones."""

        for seconds in (0, 0, 1, 2):
            new = uuid.UUID(int=rng.getrandbits(128), version=4)
            at = BEGAN + timedelta(seconds=seconds)
            await _insert(connection, "CREATED", created_at=at, session_id=new)

    for _ in range(4):
        _store(overview_urls, add)
    there = [one["id"] for one in reader.get("/sessions").json()["items"]]
    seen: list[str] = []
    cursor: str | None = None
    while True:
        params = {"limit": 3} | ({} if cursor is None else {"cursor": cursor})
        page = reader.get("/sessions", params=params).json()
        seen += [one["id"] for one in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
        _store(overview_urls, add)
    assert len(seen) == len(set(seen))
    # New ones of the same time may come between; those that were there all come, in order.
    assert [one for one in seen if one in there] == there


# --------------------------------------------------------------------------------------
# Equal reports, different hidden histories
# --------------------------------------------------------------------------------------

SILENT_AFTER_MS = 300_000
HIDDEN = {
    "as it is": {},
    "more hidden events": {},
    "fails unseen": {"transfer_freeze": {"at_download_ms": 400_000, "timeout_ms": 130_000}},
}


async def _overview_of(
    urls: DatabaseUrls, client: httpx.Client, hidden: str, checks: Sequence[int]
) -> tuple[list[dict[str, Any]], list[tuple[Any, ...]], int]:
    """Run one session whose reports stop early, and look at the overview on the way."""

    created = support.create_session(
        client,
        support.seeded_vehicle(client)["id"],
        support.scenario_id_by_slug(client, "healthy"),
        speed=60,
    )
    session_id = uuid.UUID(created["id"])
    faults = {"telemetry_suppression": {"after_download_ms": SILENT_AFTER_MS}} | HIDDEN[hidden]
    pool = ApplicationPool(urls.raw_env()["OTA_DATABASE_URL"])
    seen = []

    def look() -> None:
        answer = _read(client)
        text = json.dumps(answer).replace(str(session_id), "<session>")
        answer = json.loads(text)
        del answer["as_of"]
        for one in answer["recent"]:
            for name in ("created_at", "started_at", "finished_at"):
                one[name] = one[name] is not None
        seen.append(answer)

    try:
        async with connected(urls.owner_dsn) as owner:
            await owner.execute(
                "UPDATE private.simulation_configs SET config = config || $2::jsonb "
                "WHERE session_id = $1",
                session_id,
                json.dumps({"faults": faults}),
            )
            epoch = int(await owner.fetchval("SELECT epoch FROM runner.runner_ownership"))
            if hidden == "more hidden events":
                async with pool.begin() as connection:
                    for n in range(3):
                        payload = OwnerChangedPayload(owner_epoch=n + 2, previous_epoch=n + 1)
                        await append_event(
                            connection, session_id, payload, visibility="PRIVATE", sim_ms=0
                        )
            started = await start_session_transaction(
                pool, session_id=session_id, owner_epoch=epoch
            )
            runtime = started.runtime
            assert runtime is not None
            over = False
            while not over:
                over = (await commit_next_tick(pool, runtime)).finished
                if runtime.runner.sim_ms in checks:
                    look()
            look()
            reports = await owner.fetch(
                "SELECT source_sequence, source_sim_ms, delivered_sim_ms, reported_stage, "
                "retained_bytes, retries FROM observed.telemetry_samples WHERE session_id = $1 "
                "ORDER BY source_sequence",
                session_id,
            )
            events = await owner.fetchval(
                "SELECT count(*) FROM runner.session_events "
                "WHERE session_id = $1 AND public_id IS NULL",
                session_id,
            )
    finally:
        await pool.dispose()
    return seen, [tuple(row) for row in reports], int(events)


def test_equal_reports_with_other_hidden_histories_give_the_same_overview(
    reader: httpx.Client, overview_urls: DatabaseUrls
) -> None:
    checks = (200_000, 345_000, 500_000)
    results = {}
    for hidden in HIDDEN:
        support.reset_database(overview_urls)
        results[hidden] = asyncio.run(_overview_of(overview_urls, reader, hidden, checks))
    first, reports, events = results["as it is"]
    assert first[-1]["sessions"]["unconfirmed"] == 1
    assert first[-1]["open_findings"]["medium"] == 1
    for hidden, (seen, other_reports, other_events) in results.items():
        assert other_reports == reports, hidden
        if hidden != "as it is":
            assert other_events != events, "the hidden histories are not different"
        if hidden == "fails unseen":
            # Known and accepted: an ended session says at which time of the simulation it
            # ended, in every answer with a session. Nothing else may differ.
            assert seen[-1]["recent"][0]["sim_ms"] != first[-1]["recent"][0]["sim_ms"]
            seen[-1]["recent"][0]["sim_ms"] = first[-1]["recent"][0]["sim_ms"]
        assert seen == first, hidden


def test_what_the_program_reads_is_what_the_sessions_list_gives(
    reader: httpx.Client, overview_urls: DatabaseUrls
) -> None:
    """Twelve sessions of the same time: the newest ten are the first ten of the list."""

    async def write(connection: asyncpg.Connection) -> None:
        for _ in range(12):
            await _insert(connection, "CREATED", created_at=BEGAN)

    _store(overview_urls, write)
    listed = reader.get("/sessions").json()["items"]
    assert len({one["created_at"] for one in listed}) == 1
    assert [one["id"] for one in listed] == sorted((o["id"] for o in listed), reverse=True)
    assert _read(reader)["recent"] == listed[:10]
    assert views.SESSION_COLUMNS
