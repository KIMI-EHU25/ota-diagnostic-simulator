"""Database constraint behaviour: events, telemetry, findings, sessions and truth."""

from __future__ import annotations

import asyncio
import json
import uuid

import asyncpg
import pytest

from .support import DatabaseUrls, connected

pytestmark = pytest.mark.integration

EVENT_COLUMNS = [
    "session_id",
    "event_id",
    "sim_ms",
    "event_type",
    "visibility",
    "schema_version",
    "payload",
]
TELEMETRY_COLUMNS = [
    "session_id",
    "source_sequence",
    "source_sim_ms",
    "delivered_sim_ms",
    "heartbeat",
    "terminal_report",
    "reported_stage",
    "retained_bytes",
    "package_size_bytes",
    "displayed_progress_pct",
    "throughput_mbps",
    "connected",
    "retries",
    "latency_ms",
    "storage_available_bytes",
    "reported_version",
    "target_version",
    "failure_code",
]
FINDING_COLUMNS = [
    "id",
    "session_id",
    "occurrence_id",
    "code",
    "scope",
    "classification",
    "severity",
    "evidence_grade",
    "status",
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
]
TRANSITION_COLUMNS = [
    "session_id",
    "event_id",
    "sim_ms",
    "from_stage",
    "to_stage",
    "reason",
]


def _run(coroutine):
    return asyncio.run(coroutine)


def _insert_sql(table: str, columns: list[str]) -> str:
    placeholders = ", ".join(f"${index + 1}" for index in range(len(columns)))
    return f"INSERT INTO {table} ({', '.join(columns)}) VALUES ({placeholders})"


async def _attempt(connection: asyncpg.Connection, sql: str, *args: object) -> str | None:
    """Run one statement; commit an accepted row, roll back a refused one."""

    transaction = connection.transaction()
    await transaction.start()
    try:
        await connection.execute(sql, *args)
    except asyncpg.PostgresError as exc:
        await transaction.rollback()
        return type(exc).__name__
    await transaction.commit()
    return None


async def _baseline_session(connection: asyncpg.Connection) -> dict[str, object]:
    """Insert one complete, unstarted session directly as the owner."""

    code = f"SYN-BASE-{uuid.uuid4().hex[:10].upper()}"
    vehicle_id = await connection.fetchval(
        "INSERT INTO observed.vehicles (synthetic_code, profile, last_confirmed_version) "
        "VALUES ($1, 'synthetic-sedan-lr-v1', 'SYN-1.4.0') RETURNING id",
        code,
    )
    policy_hash = await connection.fetchval("SELECT hash FROM observed.diagnostic_policies")
    scenario_id = await connection.fetchval(
        "SELECT id FROM private.scenario_presets WHERE slug = 'healthy'"
    )
    session_id = await connection.fetchval(
        "INSERT INTO runner.update_sessions "
        "(vehicle_id, starting_version, target_version, policy_hash, engine_version) "
        "VALUES ($1, 'SYN-1.4.0', 'SYN-1.5.0', $2, '0.1.0') RETURNING id",
        vehicle_id,
        policy_hash,
    )
    await connection.execute(
        "INSERT INTO runner.runner_states (session_id) VALUES ($1)", session_id
    )
    await connection.execute(
        "INSERT INTO observed.session_summaries (session_id) VALUES ($1)", session_id
    )
    await connection.execute(
        "INSERT INTO private.simulation_configs "
        "(session_id, scenario_preset_id, seed, config, config_schema_version) "
        "VALUES ($1, $2, 42, '{}', 1)",
        session_id,
        scenario_id,
    )
    await connection.execute(
        "INSERT INTO private.session_truth (session_id, installed_version) "
        "VALUES ($1, 'SYN-1.4.0')",
        session_id,
    )
    return {
        "session_id": session_id,
        "vehicle_id": vehicle_id,
        "scenario_id": scenario_id,
        "policy_hash": policy_hash,
    }


def _event(session_id: object, event_id: int, **overrides: object) -> tuple[object, ...]:
    row: dict[str, object] = {
        "session_id": session_id,
        "event_id": event_id,
        "sim_ms": 0,
        "event_type": "SESSION_CREATED",
        "visibility": "ADMIN",
        "schema_version": 1,
        "payload": json.dumps({}),
    }
    row.update(overrides)
    return tuple(row[column] for column in EVENT_COLUMNS)


def _telemetry(
    session_id: object, source_sequence: int = 1, **overrides: object
) -> tuple[object, ...]:
    row: dict[str, object] = {
        "session_id": session_id,
        "source_sequence": source_sequence,
        "source_sim_ms": 5000,
        "delivered_sim_ms": 5000,
        "heartbeat": True,
        "terminal_report": False,
        "reported_stage": "DOWNLOADING",
        "retained_bytes": 500,
        "package_size_bytes": 1000,
        "displayed_progress_pct": 50,
        "throughput_mbps": 10,
        "connected": True,
        "retries": 0,
        "latency_ms": 35,
        "storage_available_bytes": 5000,
        "reported_version": "SYN-1.4.0",
        "target_version": "SYN-1.5.0",
        "failure_code": None,
    }
    row.update(overrides)
    return tuple(row[column] for column in TELEMETRY_COLUMNS)


def _finding(
    session_id: object, occurrence_id: str, status: str, **overrides: object
) -> tuple[object, ...]:
    resolved = status in {"RESOLVED", "ENDED_UNRESOLVED"}
    resolution = overrides.pop(
        "resolution",
        "RECOVERED" if status == "RESOLVED" else ("ENDED_UNRESOLVED" if resolved else None),
    )
    row: dict[str, object] = {
        "id": uuid.uuid4(),
        "session_id": session_id,
        "occurrence_id": occurrence_id,
        "code": "DOWNLOAD_STALLED",
        "scope": "vehicle",
        "classification": "OBSERVED_SYMPTOM",
        "severity": "HIGH",
        "evidence_grade": "STRONG",
        "status": status,
        "first_seen_sim_ms": 1,
        "detected_sim_ms": 2,
        "last_seen_sim_ms": 3,
        "resolved_sim_ms": 9 if resolved else None,
        "resolution": resolution,
        "sample_refs": json.dumps([1]),
        "compared_values": json.dumps({"bytes": 1}),
        "threshold": "t",
        "suggested_next_check": "s",
        "uncertainty": "u",
        "evidence_history": json.dumps([]),
    }
    row.update(overrides)
    return tuple(row[column] for column in FINDING_COLUMNS)


async def _try_finding_combo(
    connection: asyncpg.Connection, session_id: object, statuses: list[str]
) -> str:
    transaction = connection.transaction()
    await transaction.start()
    try:
        for index, status in enumerate(statuses):
            await connection.execute(
                _insert_sql("observed.findings", FINDING_COLUMNS),
                *_finding(session_id, f"o{index}", status),
            )
        return "accepted"
    except asyncpg.PostgresError:
        return "refused"
    finally:
        await transaction.rollback()


def test_event_constraints_reject_every_invalid_row(db_urls: DatabaseUrls) -> None:
    async def scenario() -> dict[str, str | None]:
        async with connected(db_urls.owner_dsn) as connection:
            state = await _baseline_session(connection)
            session_id = state["session_id"]
            sql = _insert_sql("runner.session_events", EVENT_COLUMNS)
            results: dict[str, str | None] = {}
            results["good"] = await _attempt(connection, sql, *_event(session_id, 1))
            results["duplicate"] = await _attempt(connection, sql, *_event(session_id, 1))
            results["zero_id"] = await _attempt(connection, sql, *_event(session_id, 0))
            # A non-public event has no public_id to allocate from a foreign session row:
            # the foreign key is the constraint that must refuse it.
            results["foreign_session"] = await _attempt(
                connection,
                sql,
                *_event(uuid.uuid4(), 90, event_type="STAGE_CHANGED"),
            )
            results["bad_visibility"] = await _attempt(
                connection, sql, *_event(session_id, 91, visibility="OTHER")
            )
            results["bad_type"] = await _attempt(
                connection, sql, *_event(session_id, 92, event_type="NOT_A_TYPE")
            )
            results["negative_sim_ms"] = await _attempt(
                connection, sql, *_event(session_id, 93, sim_ms=-1)
            )
            results["array_payload"] = await _attempt(
                connection, sql, *_event(session_id, 94, payload=json.dumps([]))
            )
            results["huge_payload"] = await _attempt(
                connection,
                sql,
                *_event(session_id, 95, payload=json.dumps({"x": "y" * 17000})),
            )
            results["assessment_changed"] = await _attempt(
                connection,
                sql,
                *_event(
                    session_id,
                    96,
                    event_type="ASSESSMENT_CHANGED",
                    visibility="OBSERVED",
                    payload=json.dumps({"summary": "s"}),
                ),
            )
            results["private_stage_changed"] = await _attempt(
                connection,
                sql,
                *_event(session_id, 97, event_type="STAGE_CHANGED"),
            )
            results["public_id_cleared"] = await _attempt(
                connection,
                "UPDATE runner.session_events SET public_id = NULL "
                "WHERE session_id = $1 AND public_id IS NOT NULL",
                session_id,
            )
            results["public_id_on_non_public"] = await _attempt(
                connection,
                "UPDATE runner.session_events SET public_id = 99 "
                "WHERE session_id = $1 AND event_type = 'STAGE_CHANGED'",
                session_id,
            )
            return results

    results = _run(scenario())
    assert results == {
        "good": None,
        "duplicate": "UniqueViolationError",
        "zero_id": "CheckViolationError",
        "foreign_session": "ForeignKeyViolationError",
        "bad_visibility": "CheckViolationError",
        "bad_type": "CheckViolationError",
        "negative_sim_ms": "CheckViolationError",
        "array_payload": "CheckViolationError",
        "huge_payload": "CheckViolationError",
        "assessment_changed": None,
        "private_stage_changed": None,
        "public_id_cleared": "CheckViolationError",
        "public_id_on_non_public": "CheckViolationError",
    }, results


def test_event_payload_size_accepts_16384_bytes_and_refuses_one_more(
    db_urls: DatabaseUrls,
) -> None:
    empty = json.dumps({"x": ""})
    at_limit = json.dumps({"x": "y" * (16384 - len(empty))})
    over_limit = json.dumps({"x": "y" * (16385 - len(empty))})
    assert len(at_limit) == 16384
    assert len(over_limit) == 16385

    async def scenario() -> dict[str, str | None]:
        async with connected(db_urls.owner_dsn) as connection:
            state = await _baseline_session(connection)
            session_id = state["session_id"]
            sql = _insert_sql("runner.session_events", EVENT_COLUMNS)
            return {
                "at_limit": await _attempt(
                    connection, sql, *_event(session_id, 100, payload=at_limit)
                ),
                "over_limit": await _attempt(
                    connection, sql, *_event(session_id, 101, payload=over_limit)
                ),
            }

    results = _run(scenario())
    assert results == {"at_limit": None, "over_limit": "CheckViolationError"}, results


def test_telemetry_constraints_reject_every_invalid_row(db_urls: DatabaseUrls) -> None:
    async def scenario() -> dict[str, str | None]:
        async with connected(db_urls.owner_dsn) as connection:
            state = await _baseline_session(connection)
            session_id = state["session_id"]
            sql = _insert_sql("observed.telemetry_samples", TELEMETRY_COLUMNS)
            results: dict[str, str | None] = {
                "good": await _attempt(connection, sql, *_telemetry(session_id, 1)),
                "duplicate": await _attempt(connection, sql, *_telemetry(session_id, 1)),
                "delivered_early": await _attempt(
                    connection,
                    sql,
                    *_telemetry(session_id, 10, delivered_sim_ms=4000),
                ),
                "retained_above_package": await _attempt(
                    connection,
                    sql,
                    *_telemetry(session_id, 11, retained_bytes=1001),
                ),
                "retained_negative": await _attempt(
                    connection, sql, *_telemetry(session_id, 12, retained_bytes=-1)
                ),
                "package_zero": await _attempt(
                    connection,
                    sql,
                    *_telemetry(session_id, 13, package_size_bytes=0, retained_bytes=0),
                ),
                "percent_above": await _attempt(
                    connection,
                    sql,
                    *_telemetry(session_id, 14, displayed_progress_pct=101),
                ),
                "percent_negative": await _attempt(
                    connection,
                    sql,
                    *_telemetry(session_id, 15, displayed_progress_pct=-1),
                ),
                "source_sequence_zero": await _attempt(connection, sql, *_telemetry(session_id, 0)),
                "unknown_stage": await _attempt(
                    connection,
                    sql,
                    *_telemetry(session_id, 16, reported_stage="BOGUS"),
                ),
                "foreign_session": await _attempt(connection, sql, *_telemetry(uuid.uuid4(), 17)),
            }
            return results

    results = _run(scenario())
    assert results == {
        "good": None,
        "duplicate": "UniqueViolationError",
        "delivered_early": "CheckViolationError",
        "retained_above_package": "CheckViolationError",
        "retained_negative": "CheckViolationError",
        "package_zero": "CheckViolationError",
        "percent_above": "CheckViolationError",
        "percent_negative": "CheckViolationError",
        "source_sequence_zero": "CheckViolationError",
        "unknown_stage": "CheckViolationError",
        "foreign_session": "ForeignKeyViolationError",
    }, results


def test_findings_allow_one_active_occurrence_per_code_and_scope(
    db_urls: DatabaseUrls,
) -> None:
    async def scenario() -> list[str]:
        async with connected(db_urls.owner_dsn) as connection:
            state = await _baseline_session(connection)
            session_id = state["session_id"]
            return [
                await _try_finding_combo(connection, session_id, statuses)
                for statuses in (
                    ["OPEN", "OPEN"],
                    ["OPEN", "SUSPENDED"],
                    ["SUSPENDED", "SUSPENDED"],
                    ["RESOLVED", "RESOLVED", "OPEN"],
                    ["RESOLVED", "ENDED_UNRESOLVED", "OPEN"],
                )
            ]

    assert _run(scenario()) == [
        "refused",
        "refused",
        "refused",
        "accepted",
        "accepted",
    ]


def test_findings_occurrence_key_and_value_checks(db_urls: DatabaseUrls) -> None:
    async def scenario() -> dict[str, str | None]:
        async with connected(db_urls.owner_dsn) as connection:
            state = await _baseline_session(connection)
            session_id = state["session_id"]
            sql = _insert_sql("observed.findings", FINDING_COLUMNS)
            results: dict[str, str | None] = {
                "good": await _attempt(connection, sql, *_finding(session_id, "good", "OPEN")),
                "duplicate_occurrence": await _attempt(
                    connection, sql, *_finding(session_id, "good", "RESOLVED")
                ),
                "bad_code": await _attempt(
                    connection,
                    sql,
                    *_finding(session_id, "bad-code", "OPEN", code="NOT_A_CODE"),
                ),
                "bad_classification": await _attempt(
                    connection,
                    sql,
                    *_finding(session_id, "bad-class", "OPEN", classification="OTHER"),
                ),
                "bad_severity": await _attempt(
                    connection,
                    sql,
                    *_finding(session_id, "bad-sev", "OPEN", severity="EXTREME"),
                ),
                "bad_grade": await _attempt(
                    connection,
                    sql,
                    *_finding(session_id, "bad-grade", "OPEN", evidence_grade="WEAK"),
                ),
                "bad_status": await _attempt(
                    connection,
                    sql,
                    *_finding(session_id, "bad-status", "CLOSED"),
                ),
                "resolved_without_resolution": await _attempt(
                    connection,
                    sql,
                    *_finding(
                        session_id,
                        "resolved-no-resolution",
                        "RESOLVED",
                        resolution=None,
                    ),
                ),
                "resolved_with_wrong_resolution": await _attempt(
                    connection,
                    sql,
                    *_finding(
                        session_id,
                        "resolved-wrong-resolution",
                        "RESOLVED",
                        resolution="ENDED_UNRESOLVED",
                    ),
                ),
                "detected_before_first_seen": await _attempt(
                    connection,
                    sql,
                    *_finding(
                        session_id,
                        "bad-order",
                        "OPEN",
                        first_seen_sim_ms=10,
                        detected_sim_ms=5,
                    ),
                ),
                "sample_refs_not_array": await _attempt(
                    connection,
                    sql,
                    *_finding(session_id, "bad-refs", "OPEN", sample_refs=json.dumps({})),
                ),
                "compared_values_not_object": await _attempt(
                    connection,
                    sql,
                    *_finding(
                        session_id,
                        "bad-compared",
                        "OPEN",
                        compared_values=json.dumps([]),
                    ),
                ),
            }
            return results

    results = _run(scenario())
    assert results == {
        "good": None,
        "duplicate_occurrence": "UniqueViolationError",
        "bad_code": "CheckViolationError",
        "bad_classification": "CheckViolationError",
        "bad_severity": "CheckViolationError",
        "bad_grade": "CheckViolationError",
        "bad_status": "CheckViolationError",
        "resolved_without_resolution": "CheckViolationError",
        "resolved_with_wrong_resolution": "CheckViolationError",
        "detected_before_first_seen": "CheckViolationError",
        "sample_refs_not_array": "CheckViolationError",
        "compared_values_not_object": "CheckViolationError",
    }, results


def test_runner_state_checks_and_finished_at_rule(db_urls: DatabaseUrls) -> None:
    async def scenario() -> dict[str, str | None]:
        async with connected(db_urls.owner_dsn) as connection:
            state = await _baseline_session(connection)
            session_id = state["session_id"]
            base = "UPDATE runner.runner_states SET {assignment} WHERE session_id = $1"
            results: dict[str, str | None] = {
                "unknown_state": await _attempt(
                    connection,
                    base.format(assignment="runner_state = 'STOPPED'"),
                    session_id,
                ),
                "finished_without_time": await _attempt(
                    connection,
                    base.format(assignment="runner_state = 'FINISHED'"),
                    session_id,
                ),
                "time_without_end": await _attempt(
                    connection,
                    base.format(assignment="finished_at = now()"),
                    session_id,
                ),
                "bad_speed": await _attempt(
                    connection,
                    base.format(assignment="speed = '2'"),
                    session_id,
                ),
                "finished_with_time": await _attempt(
                    connection,
                    base.format(assignment="runner_state = 'FINISHED', finished_at = now()"),
                    session_id,
                ),
                "cancelled_with_time": await _attempt(
                    connection,
                    base.format(assignment="runner_state = 'CANCELLED', finished_at = now()"),
                    session_id,
                ),
            }
            return results

    results = _run(scenario())
    assert results == {
        "unknown_state": "CheckViolationError",
        "finished_without_time": "CheckViolationError",
        "time_without_end": "CheckViolationError",
        "bad_speed": "CheckViolationError",
        "finished_with_time": None,
        "cancelled_with_time": None,
    }, results


def test_session_version_outcome_and_foreign_key_checks(db_urls: DatabaseUrls) -> None:
    async def scenario() -> dict[str, str | None]:
        async with connected(db_urls.owner_dsn) as connection:
            state = await _baseline_session(connection)
            session_id = state["session_id"]
            vehicle_id = state["vehicle_id"]
            policy_hash = state["policy_hash"]
            results: dict[str, str | None] = {}
            results["equal_versions"] = await _attempt(
                connection,
                "UPDATE runner.update_sessions SET target_version = starting_version WHERE id = $1",
                session_id,
            )
            results["bad_outcome"] = await _attempt(
                connection,
                "UPDATE observed.session_summaries SET observed_outcome = 'GOOD' "
                "WHERE session_id = $1",
                session_id,
            )
            results["negative_count"] = await _attempt(
                connection,
                "UPDATE observed.session_summaries SET duplicate_count = -1 WHERE session_id = $1",
                session_id,
            )
            results["missing_policy_update"] = await _attempt(
                connection,
                "UPDATE runner.update_sessions SET policy_hash = 'no-such-policy' WHERE id = $1",
                session_id,
            )
            results["missing_vehicle_update"] = await _attempt(
                connection,
                "UPDATE runner.update_sessions SET vehicle_id = $2 WHERE id = $1",
                session_id,
                uuid.uuid4(),
            )
            results["delete_parent"] = await _attempt(
                connection,
                "DELETE FROM runner.update_sessions WHERE id = $1",
                session_id,
            )
            results["missing_policy_insert"] = await _attempt(
                connection,
                "INSERT INTO runner.update_sessions "
                "(vehicle_id, starting_version, target_version, policy_hash, engine_version) "
                "VALUES ($1, 'SYN-1.4.0', 'SYN-1.5.0', 'no-such-policy', '0.1.0')",
                vehicle_id,
            )
            results["missing_vehicle_insert"] = await _attempt(
                connection,
                "INSERT INTO runner.update_sessions "
                "(vehicle_id, starting_version, target_version, policy_hash, engine_version) "
                "VALUES ($1, 'SYN-1.4.0', 'SYN-1.5.0', $2, '0.1.0')",
                uuid.uuid4(),
                policy_hash,
            )
            results["equal_versions_insert"] = await _attempt(
                connection,
                "INSERT INTO runner.update_sessions "
                "(vehicle_id, starting_version, target_version, policy_hash, engine_version) "
                "VALUES ($1, 'SYN-1.5.0', 'SYN-1.5.0', $2, '0.1.0')",
                vehicle_id,
                policy_hash,
            )
            return results

    results = _run(scenario())
    assert results == {
        "equal_versions": "CheckViolationError",
        "bad_outcome": "CheckViolationError",
        "negative_count": "CheckViolationError",
        "missing_policy_update": "ForeignKeyViolationError",
        "missing_vehicle_update": "ForeignKeyViolationError",
        "delete_parent": "ForeignKeyViolationError",
        "missing_policy_insert": "ForeignKeyViolationError",
        "missing_vehicle_insert": "ForeignKeyViolationError",
        "equal_versions_insert": "CheckViolationError",
    }, results


def test_vehicle_code_and_scenario_preset_uniqueness(db_urls: DatabaseUrls) -> None:
    async def scenario() -> dict[str, str | None]:
        async with connected(db_urls.owner_dsn) as connection:
            vehicle_sql = (
                "INSERT INTO observed.vehicles (synthetic_code, profile, "
                "last_confirmed_version) VALUES ($1, 'p', 'SYN-1.4.0')"
            )
            preset_sql = (
                "INSERT INTO private.scenario_presets (slug, version, title, config) "
                "VALUES ($1, $2, 't', '{}')"
            )
            return {
                "bad_vehicle_code": await _attempt(connection, vehicle_sql, "5YJ3E1EA7KF000000"),
                "seeded_vehicle_duplicate": await _attempt(connection, vehicle_sql, "SYN-VEH-001"),
                "seeded_preset_duplicate": await _attempt(connection, preset_sql, "healthy", 1),
                "new_preset_version": await _attempt(connection, preset_sql, "healthy", 2),
                "bad_preset_version": await _attempt(connection, preset_sql, "fresh-slug", 0),
            }

    results = _run(scenario())
    assert results == {
        "bad_vehicle_code": "CheckViolationError",
        "seeded_vehicle_duplicate": "UniqueViolationError",
        "seeded_preset_duplicate": "UniqueViolationError",
        "new_preset_version": None,
        "bad_preset_version": "CheckViolationError",
    }, results


def test_state_transition_stage_checks_and_primary_key(db_urls: DatabaseUrls) -> None:
    async def scenario() -> dict[str, str | None]:
        async with connected(db_urls.owner_dsn) as connection:
            state = await _baseline_session(connection)
            session_id = state["session_id"]
            sql = _insert_sql("private.state_transitions", TRANSITION_COLUMNS)
            good = (
                session_id,
                1,
                0,
                "IDLE",
                "DOWNLOADING",
                "reason",
            )
            results: dict[str, str | None] = {
                "good": await _attempt(connection, sql, *good),
                "duplicate_pk": await _attempt(connection, sql, *good),
                "bad_from_stage": await _attempt(
                    connection, sql, session_id, 2, 0, "BOGUS", "IDLE", "r"
                ),
                "bad_to_stage": await _attempt(
                    connection, sql, session_id, 3, 0, "IDLE", "BOGUS", "r"
                ),
                "zero_event_id": await _attempt(
                    connection, sql, session_id, 0, 0, "IDLE", "IDLE", "r"
                ),
                "negative_sim_ms": await _attempt(
                    connection, sql, session_id, 4, -1, "IDLE", "IDLE", "r"
                ),
            }
            return results

    results = _run(scenario())
    assert results == {
        "good": None,
        "duplicate_pk": "UniqueViolationError",
        "bad_from_stage": "CheckViolationError",
        "bad_to_stage": "CheckViolationError",
        "zero_event_id": "CheckViolationError",
        "negative_sim_ms": "CheckViolationError",
    }, results


def test_session_truth_internal_outcome_is_nullable_and_checked(db_urls: DatabaseUrls) -> None:
    async def scenario() -> dict[str, str | None]:
        async with connected(db_urls.owner_dsn) as connection:
            state = await _baseline_session(connection)
            session_id = state["session_id"]
            initial = await connection.fetchval(
                "SELECT internal_outcome FROM private.session_truth WHERE session_id = $1",
                session_id,
            )
            assert initial is None
            results: dict[str, str | None] = {
                "valid_outcome": await _attempt(
                    connection,
                    "UPDATE private.session_truth SET internal_outcome = 'FAILED' "
                    "WHERE session_id = $1",
                    session_id,
                ),
                "bad_outcome": await _attempt(
                    connection,
                    "UPDATE private.session_truth SET internal_outcome = 'SOMETHING' "
                    "WHERE session_id = $1",
                    session_id,
                ),
                "null_outcome_allowed": await _attempt(
                    connection,
                    "UPDATE private.session_truth SET internal_outcome = NULL "
                    "WHERE session_id = $1",
                    session_id,
                ),
                "null_installed_version": await _attempt(
                    connection,
                    "UPDATE private.session_truth SET installed_version = NULL "
                    "WHERE session_id = $1",
                    session_id,
                ),
            }
            return results

    results = _run(scenario())
    assert results == {
        "valid_outcome": None,
        "bad_outcome": "CheckViolationError",
        "null_outcome_allowed": None,
        "null_installed_version": "NotNullViolationError",
    }, results


def test_simulation_config_seed_is_non_negative_and_references_a_preset(
    db_urls: DatabaseUrls,
) -> None:
    async def scenario() -> dict[str, str | None]:
        async with connected(db_urls.owner_dsn) as connection:
            state = await _baseline_session(connection)
            session_id = state["session_id"]
            return {
                "negative_seed": await _attempt(
                    connection,
                    "UPDATE private.simulation_configs SET seed = -1 WHERE session_id = $1",
                    session_id,
                ),
                "missing_preset": await _attempt(
                    connection,
                    "UPDATE private.simulation_configs SET scenario_preset_id = $2 "
                    "WHERE session_id = $1",
                    session_id,
                    uuid.uuid4(),
                ),
                "bad_schema_version": await _attempt(
                    connection,
                    "UPDATE private.simulation_configs SET config_schema_version = 0 "
                    "WHERE session_id = $1",
                    session_id,
                ),
            }

    results = _run(scenario())
    assert results == {
        "negative_seed": "CheckViolationError",
        "missing_preset": "ForeignKeyViolationError",
        "bad_schema_version": "CheckViolationError",
    }, results


def test_comparison_bundle_constraints_and_membership_uniqueness(
    db_urls: DatabaseUrls,
) -> None:
    async def scenario() -> dict[str, str | None]:
        async with connected(db_urls.owner_dsn) as connection:
            first = await _baseline_session(connection)
            second = await _baseline_session(connection)
            third = await _baseline_session(connection)
            comparison_sql = (
                "INSERT INTO runner.comparisons (id, idempotency_key, request_sha256, "
                "barrier_sim_ms) VALUES ($1, $2, $3, $4)"
            )
            member_sql = (
                "INSERT INTO runner.comparison_sessions (comparison_id, position, session_id) "
                "VALUES ($1, $2, $3)"
            )
            bundle = uuid.uuid4()
            other_bundle = uuid.uuid4()
            sha = "a" * 64
            results: dict[str, str | None] = {
                "good_bundle": await _attempt(
                    connection, comparison_sql, bundle, "bundle-key-0001", sha, 1000
                ),
                "duplicate_idempotency_key": await _attempt(
                    connection,
                    comparison_sql,
                    uuid.uuid4(),
                    "bundle-key-0001",
                    sha,
                    1000,
                ),
                "short_idempotency_key": await _attempt(
                    connection, comparison_sql, uuid.uuid4(), "short", sha, 1000
                ),
                "bad_idempotency_key_characters": await _attempt(
                    connection, comparison_sql, uuid.uuid4(), "bundle key bad!", sha, 1000
                ),
                "bad_request_sha256": await _attempt(
                    connection,
                    comparison_sql,
                    uuid.uuid4(),
                    "bundle-key-0002",
                    "A" * 64,
                    1000,
                ),
                "zero_barrier": await _attempt(
                    connection, comparison_sql, uuid.uuid4(), "bundle-key-0003", sha, 0
                ),
                "misaligned_barrier": await _attempt(
                    connection, comparison_sql, uuid.uuid4(), "bundle-key-0004", sha, 1500
                ),
                "good_member": await _attempt(
                    connection, member_sql, bundle, 1, first["session_id"]
                ),
                "duplicate_position": await _attempt(
                    connection, member_sql, bundle, 1, second["session_id"]
                ),
                "position_zero": await _attempt(
                    connection, member_sql, bundle, 0, second["session_id"]
                ),
                "position_four": await _attempt(
                    connection, member_sql, bundle, 4, second["session_id"]
                ),
                "unknown_comparison": await _attempt(
                    connection, member_sql, uuid.uuid4(), 2, second["session_id"]
                ),
                "unknown_session": await _attempt(connection, member_sql, bundle, 2, uuid.uuid4()),
                "second_bundle": await _attempt(
                    connection, comparison_sql, other_bundle, "bundle-key-0005", sha, 2000
                ),
                "session_only_in_one_bundle": await _attempt(
                    connection, member_sql, other_bundle, 1, first["session_id"]
                ),
                "second_session": await _attempt(
                    connection, member_sql, other_bundle, 2, second["session_id"]
                ),
                "third_session": await _attempt(
                    connection, member_sql, other_bundle, 3, third["session_id"]
                ),
            }
            return results

    results = _run(scenario())
    assert results == {
        "good_bundle": None,
        "duplicate_idempotency_key": "UniqueViolationError",
        "short_idempotency_key": "CheckViolationError",
        "bad_idempotency_key_characters": "CheckViolationError",
        "bad_request_sha256": "CheckViolationError",
        "zero_barrier": "CheckViolationError",
        "misaligned_barrier": "CheckViolationError",
        "good_member": None,
        "duplicate_position": "UniqueViolationError",
        "position_zero": "CheckViolationError",
        "position_four": "CheckViolationError",
        "unknown_comparison": "ForeignKeyViolationError",
        "unknown_session": "ForeignKeyViolationError",
        "second_bundle": None,
        "session_only_in_one_bundle": "UniqueViolationError",
        "second_session": None,
        "third_session": None,
    }, results
