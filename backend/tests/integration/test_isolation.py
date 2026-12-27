"""Negative isolation probes: private markers must never cross the technician boundary."""

from __future__ import annotations

import asyncio
import json
import time
import uuid

import asyncpg
import httpx
import pytest

from . import support
from .support import DatabaseUrls, assert_error, connected

pytestmark = pytest.mark.integration

# Every text/JSON column of the private schema after the first migration.  A new column
# makes this set differ from the catalog and fails the coverage test until somebody
# decides whether it must carry a marker too.
PRIVATE_MARKER_COLUMNS = {
    "private.scenario_presets": ("slug", "title", "config"),
    "private.simulation_configs": ("config",),
    "private.session_checkpoints": ("sim_state", "rng_state", "delivery_state", "rule_memory"),
    "private.state_transitions": ("reason",),
    "private.session_truth": ("failure_reason", "installed_version"),
}
# Closed-set text columns cannot hold an arbitrary marker: a CHECK rejects it.  The test
# proves that by attempting the marker in a rolled-back savepoint.
PRIVATE_CLOSED_SET_COLUMNS = {
    ("private.state_transitions", "from_stage"),
    ("private.state_transitions", "to_stage"),
    ("private.session_truth", "internal_outcome"),
}
VISIBLE_ADMIN_TYPES = (
    "SESSION_CREATED",
    "SESSION_STARTED",
    "SESSION_PAUSED",
    "SESSION_RESUMED",
    "SPEED_CHANGED",
    "RESTART_PAUSED",
    "SESSION_FINISHED",
    "SESSION_CANCELLED",
    "RESOURCE_LIMIT",
)
# Events inserted beyond event 1: private rows, unlisted ADMIN rows, one OBSERVED row and
# all nine listed ADMIN types.  The rows a technician may see are event 1, the OBSERVED
# row and the nine listed ADMIN rows; 0004 numbers them 1..11 in their internal order.
VISIBLE_INTERNAL_EVENT_IDS = {1, 53, *range(60, 69)}
EXPECTED_VISIBLE_EVENT_IDS = set(range(1, len(VISIBLE_INTERNAL_EVENT_IDS) + 1))
HIDDEN_EVENT_IDS = {50, 51, 52, 69}
OWNER_EPOCH_MARKER = "918273645"


def _run(coroutine):
    return asyncio.run(coroutine)


async def _refused(connection: asyncpg.Connection, sql: str, *args: object) -> str | None:
    transaction = connection.transaction()
    await transaction.start()
    try:
        await connection.execute(sql, *args)
        return None
    except asyncpg.PostgresError as exc:
        return type(exc).__name__
    finally:
        await transaction.rollback()


async def _inject_markers(urls: DatabaseUrls, session_id: uuid.UUID) -> dict[str, str]:
    markers = {
        "scenario_slug": support.new_marker("ISOL-SLUG"),
        "scenario_title": support.new_marker("ISOL-TITLE"),
        "scenario_config": support.new_marker("ISOL-SCENARIO-CONFIG"),
        "config": support.new_marker("ISOL-CONFIG"),
        "sim_state": support.new_marker("ISOL-SIMSTATE"),
        "rng_state": support.new_marker("ISOL-RNGSTATE"),
        "delivery_state": support.new_marker("ISOL-DELIVERYSTATE"),
        "rule_memory": support.new_marker("ISOL-RULEMEMORY"),
        "reason": support.new_marker("ISOL-REASON"),
        "failure_reason": support.new_marker("ISOL-FAILURE"),
        "installed_version": support.new_marker("ISOL-INSTALLED"),
        "stop_reason": support.new_marker("ISOL-STOP"),
        "private_event": support.new_marker("ISOL-PRIVATE-EVENT"),
        "private_event_finished": support.new_marker("ISOL-PRIVATE-FINISHED"),
        "admin_event": support.new_marker("ISOL-ADMIN-EVENT"),
        "admin_telemetry_event": support.new_marker("ISOL-ADMIN-TELEMETRY"),
    }
    event_sql = (
        "INSERT INTO runner.session_events "
        "(session_id, event_id, sim_ms, event_type, visibility, schema_version, payload) "
        "VALUES ($1, $2, 0, $3, $4, 1, $5::jsonb)"
    )
    async with connected(urls.owner_dsn) as connection:
        await connection.execute(
            "UPDATE private.scenario_presets SET slug = $1, title = $2, config = $3::jsonb "
            "WHERE slug = 'actual_stall'",
            markers["scenario_slug"],
            markers["scenario_title"],
            json.dumps({"marker": markers["scenario_config"]}),
        )
        await connection.execute(
            "UPDATE private.simulation_configs SET config = config || $2::jsonb "
            "WHERE session_id = $1",
            session_id,
            json.dumps({"marker": markers["config"]}),
        )
        await connection.execute(
            "INSERT INTO private.session_checkpoints "
            "(session_id, sim_ms, last_event_id, last_source_sequence, state_schema_version, "
            " sim_state, rng_state, delivery_state, rule_memory) "
            "VALUES ($1, 0, 1, 0, 1, $2::jsonb, $3::jsonb, $4::jsonb, $5::jsonb)",
            session_id,
            json.dumps({"marker": markers["sim_state"]}),
            json.dumps({"marker": markers["rng_state"]}),
            json.dumps({"marker": markers["delivery_state"]}),
            json.dumps({"marker": markers["rule_memory"]}),
        )
        await connection.execute(
            "INSERT INTO private.state_transitions "
            "(session_id, event_id, sim_ms, from_stage, to_stage, reason) "
            "VALUES ($1, 70, 0, 'IDLE', 'DOWNLOADING', $2)",
            session_id,
            markers["reason"],
        )
        await connection.execute(
            "UPDATE private.session_truth SET internal_outcome = 'FAILED', "
            "failure_reason = $2, installed_version = $3 WHERE session_id = $1",
            session_id,
            markers["failure_reason"],
            markers["installed_version"],
        )
        await connection.execute(
            "UPDATE runner.runner_states SET stop_reason = $2, owner_epoch = $3 "
            "WHERE session_id = $1",
            session_id,
            markers["stop_reason"],
            int(OWNER_EPOCH_MARKER),
        )

        events: list[tuple[int, str, str, dict[str, str]]] = [
            (50, "STAGE_CHANGED", "PRIVATE", {"marker": markers["private_event"]}),
            (51, "SESSION_FINISHED", "PRIVATE", {"marker": markers["private_event_finished"]}),
            (52, "OWNER_CHANGED", "ADMIN", {"marker": markers["admin_event"]}),
            (53, "TELEMETRY_RECEIVED", "OBSERVED", {}),
            (69, "TELEMETRY_RECEIVED", "ADMIN", {"marker": markers["admin_telemetry_event"]}),
        ]
        events.extend(
            (event_id, event_type, "ADMIN", {"note": "visible"})
            for event_id, event_type in enumerate(VISIBLE_ADMIN_TYPES, start=60)
        )
        for event_id, event_type, visibility, payload in events:
            await connection.execute(
                event_sql,
                session_id,
                event_id,
                event_type,
                visibility,
                json.dumps(payload),
            )
    return markers


@pytest.fixture
def marked_session(api_client: httpx.Client, db_urls: DatabaseUrls) -> dict[str, object]:
    vehicle = support.create_vehicle(api_client, code=f"SYN-ISO-{uuid.uuid4().hex[:10].upper()}")
    scenarios = {item["slug"]: item for item in support.list_items(api_client, "/scenarios")}
    session = support.create_session(api_client, vehicle["id"], scenarios["healthy"]["id"])
    session_id = uuid.UUID(session["id"])
    markers = _run(_inject_markers(db_urls, session_id))
    return {
        "vehicle": vehicle,
        "session": session,
        "session_id": session_id,
        "scenario_ids": {slug: item["id"] for slug, item in scenarios.items()},
        "markers": markers,
    }


def _all_markers(marked: dict[str, object]) -> list[str]:
    markers = marked["markers"]
    assert isinstance(markers, dict)
    return list(markers.values())


def test_private_text_and_json_columns_are_covered_by_markers_or_closed_checks(
    marked_session: dict[str, object], db_urls: DatabaseUrls
) -> None:
    markers = marked_session["markers"]
    assert isinstance(markers, dict)
    session_id = marked_session["session_id"]
    assert isinstance(session_id, uuid.UUID)

    async def scenario() -> dict[str, object]:
        async with connected(db_urls.owner_dsn) as connection:
            catalog = await connection.fetch(
                """
                SELECT table_schema || '.' || table_name AS table_name, column_name
                FROM information_schema.columns
                WHERE table_schema = 'private'
                  AND data_type IN ('text', 'character varying', 'jsonb')
                ORDER BY 1, ordinal_position
                """
            )
            catalog_columns = {(row["table_name"], row["column_name"]) for row in catalog}

            marker_columns = [
                (table, column)
                for table, columns in PRIVATE_MARKER_COLUMNS.items()
                for column in columns
            ]
            uncovered = catalog_columns - set(marker_columns) - PRIVATE_CLOSED_SET_COLUMNS
            missing = (set(marker_columns) | PRIVATE_CLOSED_SET_COLUMNS) - catalog_columns

            marker_hits: dict[str, int] = {}
            for table, column in marker_columns:
                marker = {
                    ("private.scenario_presets", "slug"): markers["scenario_slug"],
                    ("private.scenario_presets", "title"): markers["scenario_title"],
                    ("private.scenario_presets", "config"): markers["scenario_config"],
                    ("private.simulation_configs", "config"): markers["config"],
                    ("private.session_checkpoints", "sim_state"): markers["sim_state"],
                    ("private.session_checkpoints", "rng_state"): markers["rng_state"],
                    ("private.session_checkpoints", "delivery_state"): markers["delivery_state"],
                    ("private.session_checkpoints", "rule_memory"): markers["rule_memory"],
                    ("private.state_transitions", "reason"): markers["reason"],
                    ("private.session_truth", "failure_reason"): markers["failure_reason"],
                    ("private.session_truth", "installed_version"): markers["installed_version"],
                }[(table, column)]
                marker_hits[f"{table}.{column}"] = await connection.fetchval(
                    f"SELECT count(*) FROM {table} WHERE {column}::text LIKE '%' || $1 || '%'",
                    marker,
                )

            closed_set_results = {
                "internal_outcome": await _refused(
                    connection,
                    "UPDATE private.session_truth SET internal_outcome = $1 WHERE session_id = $2",
                    markers["reason"],
                    session_id,
                ),
                "from_stage": await _refused(
                    connection,
                    "INSERT INTO private.state_transitions "
                    "(session_id, event_id, sim_ms, from_stage, to_stage, reason) "
                    "VALUES ($1, 71, 0, $2, 'IDLE', 'r')",
                    session_id,
                    markers["reason"],
                ),
                "to_stage": await _refused(
                    connection,
                    "INSERT INTO private.state_transitions "
                    "(session_id, event_id, sim_ms, from_stage, to_stage, reason) "
                    "VALUES ($1, 72, 0, 'IDLE', $2, 'r')",
                    session_id,
                    markers["reason"],
                ),
            }
            return {
                "uncovered": sorted(uncovered),
                "missing": sorted(missing),
                "marker_hits": marker_hits,
                "closed_set_results": closed_set_results,
                "catalog_count": len(catalog_columns),
                "stop_reason": await connection.fetchval(
                    "SELECT count(*) FROM runner.runner_states "
                    "WHERE session_id = $1 AND stop_reason = $2",
                    session_id,
                    markers["stop_reason"],
                ),
                "hidden_events": sorted(
                    row["event_id"]
                    for row in await connection.fetch(
                        "SELECT event_id FROM runner.session_events "
                        "WHERE session_id = $1 AND visibility IN ('PRIVATE')",
                        session_id,
                    )
                ),
            }

    state = _run(scenario())
    assert state["uncovered"] == [], (
        f"new private text/JSON columns are not covered: {state['uncovered']}"
    )
    assert state["missing"] == [], f"expected private columns do not exist: {state['missing']}"
    assert state["marker_hits"] and all(count > 0 for count in state["marker_hits"].values()), (
        state["marker_hits"]
    )
    assert state["closed_set_results"] == {
        "internal_outcome": "CheckViolationError",
        "from_stage": "CheckViolationError",
        "to_stage": "CheckViolationError",
    }, state["closed_set_results"]
    assert state["stop_reason"] == 1
    assert state["hidden_events"] == [50, 51]


def test_technician_routes_never_expose_private_markers(
    marked_session: dict[str, object],
    api_client: httpx.Client,
    api_server: support.ApiServer,
    db_urls: DatabaseUrls,
) -> None:
    markers = _all_markers(marked_session)
    session = marked_session["session"]
    session_id = marked_session["session_id"]
    vehicle = marked_session["vehicle"]
    scenario_ids = marked_session["scenario_ids"]
    assert isinstance(session, dict) and isinstance(vehicle, dict)
    assert isinstance(session_id, uuid.UUID) and isinstance(scenario_ids, dict)

    checked: list[httpx.Response] = []

    def check(
        response: httpx.Response,
        status: int,
        code: str | None = None,
    ) -> httpx.Response:
        assert response.status_code == status, (
            f"expected {status} got {response.status_code}: {response.text[:400]}"
        )
        if code is not None:
            assert_error(response, status, code)
        hits = support.response_marker_hits(response, markers)
        assert not hits, f"marker(s) {hits} reached a technician response/header"
        assert OWNER_EPOCH_MARKER not in response.text
        assert OWNER_EPOCH_MARKER not in support.header_text(response)
        checked.append(response)
        return response

    check(api_client.get("/health/live"), 200)
    check(api_client.get("/health/ready"), 200)

    listed_sessions = check(api_client.get("/sessions"), 200).json()
    assert set(listed_sessions) == {"items", "next_cursor"}
    assert session["id"] in [item["id"] for item in listed_sessions["items"]]
    session_response = check(api_client.get(f"/sessions/{session_id}"), 200)
    # The injected public events moved the public last_event_id from 1 to 11.
    assert session_response.json() == {
        **session,
        "last_event_id": len(EXPECTED_VISIBLE_EVENT_IDS),
    }
    assert "stop_reason" not in session_response.text
    assert "owner_epoch" not in session_response.text

    listed_vehicles = check(api_client.get("/vehicles"), 200).json()
    assert vehicle["id"] in [item["id"] for item in listed_vehicles["items"]]
    check(api_client.get(f"/vehicles/{vehicle['id']}"), 200)
    check(api_client.get("/sessions", params={"limit": 1}), 200)

    # Failing technician routes: missing resources, malformed identifiers and query input.
    check(api_client.get(f"/sessions/{uuid.uuid4()}"), 404, "NOT_FOUND")
    check(api_client.get(f"/vehicles/{uuid.uuid4()}"), 404, "NOT_FOUND")
    check(api_client.get("/sessions/x"), 422, "VALIDATION_ERROR")
    check(api_client.get("/vehicles/x"), 422, "VALIDATION_ERROR")
    check(api_client.get("/sessions", params={"limit": 0}), 422, "VALIDATION_ERROR")
    check(api_client.get("/sessions", params={"limit": 201}), 422, "VALIDATION_ERROR")
    check(api_client.get("/sessions", params={"cursor": "bad"}), 422, "VALIDATION_ERROR")
    check(api_client.get("/vehicles", params={"cursor": "e30="}), 422, "VALIDATION_ERROR")
    check(api_client.get("/not-a-route"), 404, "NOT_FOUND")

    # Successful and failing writes: both responses are read back through the view.
    new_vehicle = support.vehicle_payload(code=f"SYN-ISO2-{uuid.uuid4().hex[:8].upper()}")
    created_vehicle = check(api_client.post("/vehicles", json=new_vehicle), 201)
    assert set(created_vehicle.json()) == support.VEHICLE_FIELDS

    session_payload = {
        "vehicle_id": vehicle["id"],
        "scenario_id": scenario_ids["healthy"],
        "target_version": "SYN-1.5.0",
        "seed": 5,
    }
    created_session = check(api_client.post("/sessions", json=session_payload), 201)
    assert set(created_session.json()) == support.SESSION_FIELDS
    check(api_client.get(f"/sessions/{created_session.json()['id']}"), 200)
    check(api_client.get("/sessions"), 200)

    bad_session = {**session_payload, "speed": 2}
    check(api_client.post("/sessions", json=bad_session), 422, "VALIDATION_ERROR")
    bad_vehicle = {**new_vehicle, "synthetic_code": "NOT-SYNTHETIC"}
    check(api_client.post("/vehicles", json=bad_vehicle), 422, "VALIDATION_ERROR")

    assert checked, "no technician responses were checked"

    # The server log may name the exception type, request id and path only.
    time.sleep(0.35)
    log = api_server.read_log()
    log_hits = [marker for marker in markers if marker in log]
    assert not log_hits, f"private markers reached the server log: {log_hits}"
    assert OWNER_EPOCH_MARKER not in log
    assert "Traceback" not in log

    # No data table changed its private content just by serving technician requests.
    stops = _run(
        _scalar(
            db_urls,
            "SELECT count(*) FROM runner.runner_states WHERE session_id = $1 AND stop_reason = $2",
            session_id,
            marked_session["markers"]["stop_reason"],
        )
    )
    assert stops == 1


async def _scalar(db_urls: DatabaseUrls, sql: str, *args: object) -> object:
    async with connected(db_urls.owner_dsn) as connection:
        return await connection.fetchval(sql, *args)


def test_technician_views_hide_private_columns_and_unlisted_admin_events(
    marked_session: dict[str, object], db_urls: DatabaseUrls
) -> None:
    markers = _all_markers(marked_session)
    session_id = marked_session["session_id"]
    assert isinstance(session_id, uuid.UUID)

    async def scenario() -> dict[str, object]:
        async with connected(db_urls.technician_dsn) as connection:
            events = await connection.fetch(
                "SELECT event_id, event_type, payload "
                "FROM technician.session_events WHERE session_id = $1 ORDER BY event_id",
                session_id,
            )
            view_texts: dict[str, str] = {}
            view_columns: dict[str, list[str]] = {}
            for view in (
                "technician.vehicles",
                "technician.diagnostic_policies",
                "technician.sessions",
                "technician.telemetry_samples",
                "technician.session_events",
                "technician.findings",
            ):
                view_texts[view] = "\n".join(
                    row["row_text"]
                    for row in await connection.fetch(
                        f"SELECT row_to_json(v)::text AS row_text FROM {view} AS v"
                    )
                )
                columns = await connection.fetch(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_schema = 'technician' AND table_name = $1 "
                    "ORDER BY ordinal_position",
                    view.split(".", 1)[1],
                )
                view_columns[view] = [row["column_name"] for row in columns]

            session_row = await connection.fetchrow(
                "SELECT * FROM technician.sessions WHERE id = $1", session_id
            )
            return {
                "event_ids": [row["event_id"] for row in events],
                "event_types": [(row["event_id"], row["event_type"]) for row in events],
                "visible_payloads": [row["payload"] for row in events],
                "view_texts": view_texts,
                "view_columns": view_columns,
                "session_row": dict(session_row) if session_row is not None else None,
            }

    state = _run(scenario())
    visible_ids = set(state["event_ids"])
    assert visible_ids == EXPECTED_VISIBLE_EVENT_IDS, sorted(visible_ids)
    assert not (visible_ids & HIDDEN_EVENT_IDS)
    assert all(
        event_type in VISIBLE_ADMIN_TYPES or event_type == "TELEMETRY_RECEIVED"
        for _, event_type in state["event_types"]
    )

    for view, text in state["view_texts"].items():
        hits = [marker for marker in markers if marker in text]
        assert not hits, f"marker(s) {hits} visible through {view}"
        assert "987654321" not in text
    assert state["session_row"] is not None
    assert set(state["session_row"]) == support.SESSION_VIEW_FIELDS
    assert state["session_row"]["runner_state"] == "CREATED"
    assert state["session_row"]["pause_reason"] is None
    assert state["session_row"]["last_event_id"] == len(EXPECTED_VISIBLE_EVENT_IDS)
    assert state["view_columns"]["technician.session_events"] == [
        "session_id",
        "event_id",
        "sim_ms",
        "recorded_at",
        "event_type",
        "schema_version",
        "payload",
    ]

    # The PRIVATE and unlisted-ADMIN payloads exist in the table but not in the view.
    async def hidden_payloads() -> list[dict[str, object]]:
        async with connected(db_urls.owner_dsn) as connection:
            rows = await connection.fetch(
                "SELECT event_id, payload::text AS payload FROM runner.session_events "
                "WHERE session_id = $1 AND event_id = ANY($2::int[]) ORDER BY event_id",
                session_id,
                sorted(HIDDEN_EVENT_IDS),
            )
            return [dict(row) for row in rows]

    hidden = _run(hidden_payloads())
    assert {row["event_id"] for row in hidden} == HIDDEN_EVENT_IDS
    hidden_blob = "\n".join(str(row["payload"]) for row in hidden)
    for key in ("private_event", "private_event_finished", "admin_event", "admin_telemetry_event"):
        assert marked_session["markers"][key] in hidden_blob
