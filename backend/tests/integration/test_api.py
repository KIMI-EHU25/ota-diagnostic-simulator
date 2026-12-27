"""First API behaviour: health, reads, writes, validation, pagination and OpenAPI."""

from __future__ import annotations

import asyncio
import concurrent.futures
import json
import threading
import time
import uuid

import httpx
import pytest

from . import support
from .support import DatabaseUrls, assert_error, connected

pytestmark = pytest.mark.integration

SCENARIO_SLUGS = {
    "healthy",
    "actual_stall",
    "stale_display",
    "missing_telemetry",
    "missing_telemetry_recovery",
}


def _run(coroutine):
    return asyncio.run(coroutine)


async def _scalar(db_urls: DatabaseUrls, sql: str, *args: object) -> object:
    async with connected(db_urls.owner_dsn) as connection:
        return await connection.fetchval(sql, *args)


def _session_order(db_urls: DatabaseUrls) -> list[str]:
    async def scenario() -> list[str]:
        async with connected(db_urls.owner_dsn) as connection:
            rows = await connection.fetch(
                "SELECT id::text FROM runner.update_sessions ORDER BY created_at DESC, id DESC"
            )
            return [row["id"] for row in rows]

    return _run(scenario())


def _vehicle_order(db_urls: DatabaseUrls) -> list[str]:
    async def scenario() -> list[str]:
        async with connected(db_urls.owner_dsn) as connection:
            rows = await connection.fetch(
                "SELECT id::text FROM observed.vehicles ORDER BY created_at DESC, id DESC"
            )
            return [row["id"] for row in rows]

    return _run(scenario())


def _collect_pages(
    client: httpx.Client, path: str, *, limit: int
) -> tuple[list[dict[str, object]], int, list[str]]:
    items: list[dict[str, object]] = []
    cursors: list[str] = []
    cursor: str | None = None
    pages = 0
    while True:
        params: dict[str, object] = {"limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        response = client.get(path, params=params)
        assert response.status_code == 200, f"GET {path} {params} -> {response.text[:400]}"
        body = response.json()
        assert set(body) == {"items", "next_cursor"}, body
        items.extend(body["items"])
        pages += 1
        cursor = body["next_cursor"]
        if cursor is None:
            break
        assert isinstance(cursor, str) and cursor
        cursors.append(cursor)
        assert pages < 100, "cursor pagination did not terminate"
    return items, pages, cursors


def test_health_live_and_ready_return_200(api_client: httpx.Client) -> None:
    live = api_client.get("/health/live")
    ready = api_client.get("/health/ready")
    assert live.status_code == 200 and live.json() == {"status": "alive"}
    assert ready.status_code == 200 and ready.json() == {"status": "ready"}


def test_docs_and_openapi_are_served(api_server: support.ApiServer) -> None:
    docs = httpx.get(api_server.base_url + "/docs", timeout=30.0)
    spec = httpx.get(api_server.base_url + "/openapi.json", timeout=30.0)
    assert docs.status_code == 200
    assert "text/html" in docs.headers.get("content-type", "")
    assert "swagger" in docs.text.lower()
    assert spec.status_code == 200
    assert spec.headers.get("content-type", "").startswith("application/json")
    assert "/api/v1/health/live" in spec.json()["paths"]


def test_scenarios_list_and_single_item(api_client: httpx.Client) -> None:
    from ota_sim.simulation.scenarios import (
        ALL_CORE_CASE_VARIANTS,
        core_case_label,
        core_config,
    )

    response = api_client.get("/scenarios")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"items", "next_cursor"}
    assert body["next_cursor"] is None
    items = body["items"]
    assert {item["slug"] for item in items} == set(ALL_CORE_CASE_VARIANTS)
    assert len(items) == 5
    assert [item["slug"] for item in items] == sorted(ALL_CORE_CASE_VARIANTS)
    for item in items:
        assert set(item) == support.SCENARIO_FIELDS, sorted(item)
        assert item["version"] == 1
        assert item["title"] == core_case_label(item["slug"])
        assert item["config"] == json.loads(core_config(item["slug"]).model_dump_json())
        assert uuid.UUID(item["id"])

    by_slug = {item["slug"]: item for item in items}
    single = api_client.get(f"/scenarios/{by_slug['actual_stall']['id']}")
    assert single.status_code == 200
    assert single.json() == by_slug["actual_stall"]
    assert single.json()["config"]["faults"]["transfer_freeze"]["at_download_ms"] == 400000

    assert_error(api_client.get(f"/scenarios/{uuid.uuid4()}"), 404, "NOT_FOUND")
    sentinel = support.new_sentinel("SENT")
    assert_error(
        api_client.get(f"/scenarios/{sentinel}"), 422, "VALIDATION_ERROR", forbidden=[sentinel]
    )


def test_vehicles_list_and_single_item(api_client: httpx.Client) -> None:
    response = api_client.get("/vehicles")
    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"items", "next_cursor"}
    assert body["next_cursor"] is None
    assert len(body["items"]) == 1
    vehicle = body["items"][0]
    assert set(vehicle) == support.VEHICLE_FIELDS
    assert vehicle["synthetic_code"] == "SYN-VEH-001"
    assert vehicle["profile"] == "synthetic-sedan-lr-v1"
    assert vehicle["last_confirmed_version"] == "SYN-1.4.0"

    single = api_client.get(f"/vehicles/{vehicle['id']}")
    assert single.status_code == 200
    assert single.json() == vehicle
    assert_error(api_client.get(f"/vehicles/{uuid.uuid4()}"), 404, "NOT_FOUND")
    sentinel = support.new_sentinel("SENT")
    assert_error(
        api_client.get(f"/vehicles/{sentinel}"), 422, "VALIDATION_ERROR", forbidden=[sentinel]
    )


def test_create_vehicle_201_read_back_through_the_view(
    api_client: httpx.Client, db_urls: DatabaseUrls
) -> None:
    sentinel = support.new_sentinel("SENT")
    code = f"SYN-{sentinel}"
    payload = support.vehicle_payload(code=code)
    response = api_client.post("/vehicles", json=payload)
    assert response.status_code == 201, response.text
    body = response.json()
    assert set(body) == support.VEHICLE_FIELDS
    assert body["synthetic_code"] == code
    assert body["profile"] == payload["profile"]
    assert body["last_confirmed_version"] == payload["last_confirmed_version"]
    assert uuid.UUID(body["id"])

    assert api_client.get(f"/vehicles/{body['id']}").json() == body
    assert body in support.list_items(api_client, "/vehicles")
    assert (
        _run(
            _scalar(
                db_urls,
                "SELECT count(*) FROM observed.vehicles WHERE synthetic_code = $1",
                code,
            )
        )
        == 1
    )

    conflict = api_client.post("/vehicles", json=payload)
    assert conflict.status_code == 409
    assert_error(conflict, 409, "CONFLICT", forbidden=[sentinel])
    assert (
        _run(
            _scalar(
                db_urls,
                "SELECT count(*) FROM observed.vehicles WHERE synthetic_code = $1",
                code,
            )
        )
        == 1
    )


def test_create_vehicle_validation_errors_do_not_echo_values(
    api_client: httpx.Client, db_urls: DatabaseUrls
) -> None:
    sentinel = support.new_sentinel("SENT")
    good = support.vehicle_payload()
    cases: dict[str, dict[str, object]] = {
        "missing_code": {k: v for k, v in good.items() if k != "synthetic_code"},
        "missing_profile": {k: v for k, v in good.items() if k != "profile"},
        "missing_version": {k: v for k, v in good.items() if k != "last_confirmed_version"},
        "not_synthetic": {**good, "synthetic_code": sentinel},
        "empty_code": {**good, "synthetic_code": ""},
        "too_long_code": {**good, "synthetic_code": "SYN-" + "a" * 100},
        "bad_profile": {**good, "profile": "bad profile"},
        "null_profile": {**good, "profile": None},
        "empty_version": {**good, "last_confirmed_version": ""},
        "numeric_code": {**good, "synthetic_code": 123},
        "unknown_field": {**good, "extra": sentinel},
        "unknown_field_name": {**good, sentinel: "value"},
    }
    for name, payload in cases.items():
        response = api_client.post("/vehicles", json=payload)
        assert_error(
            response,
            422,
            "VALIDATION_ERROR",
            forbidden=[sentinel, "bad profile"],
        )
        assert name not in response.text, name

    assert _run(_scalar(db_urls, "SELECT count(*) FROM observed.vehicles")) == 1


def test_session_creation_persists_six_rows_and_event_one(
    api_client: httpx.Client, db_urls: DatabaseUrls
) -> None:
    from ota_sim import ENGINE_VERSION
    from ota_sim.diagnostics.policy import load_default_policy
    from ota_sim.simulation.config import SimulationConfig
    from ota_sim.simulation.scenarios import core_config

    profile = "synthetic-sedan-lr-v1"
    vehicle = support.create_vehicle(
        api_client, code=f"SYN-CREATE-{uuid.uuid4().hex[:8].upper()}", profile=profile
    )
    scenario = next(
        item
        for item in support.list_items(api_client, "/scenarios")
        if item["slug"] == "missing_telemetry"
    )
    payload = {
        "vehicle_id": vehicle["id"],
        "scenario_id": scenario["id"],
        "target_version": "SYN-1.5.0",
        "seed": 7,
        "speed": 60,
    }
    response = api_client.post("/sessions", json=payload)
    assert response.status_code == 201, response.text
    session = response.json()
    assert set(session) == support.SESSION_FIELDS, sorted(session)

    assert session["runner_state"] == "CREATED"
    assert session["speed"] == 60
    assert session["sim_ms"] == 0
    assert session["last_event_id"] == 1
    assert session["observed_outcome"] == "PENDING"
    assert session["duplicate_count"] == 0
    assert session["late_count"] == 0
    assert session["pause_reason"] is None
    assert session["started_at"] is None
    assert session["finished_at"] is None
    assert session["vehicle_id"] == vehicle["id"]
    assert session["starting_version"] == "SYN-1.4.0"
    assert session["target_version"] == "SYN-1.5.0"
    assert session["policy_hash"] == load_default_policy().policy_hash
    assert session["engine_version"] == ENGINE_VERSION

    session_id = uuid.UUID(session["id"])
    assert api_client.get(f"/sessions/{session_id}").json() == session
    assert session in support.list_items(api_client, "/sessions")

    async def read_state() -> dict[str, object]:
        async with connected(db_urls.owner_dsn) as connection:
            row = await connection.fetchrow(
                "SELECT id, vehicle_id, starting_version, target_version, policy_hash, "
                "engine_version FROM runner.update_sessions WHERE id = $1",
                session_id,
            )
            state = await connection.fetchrow(
                "SELECT runner_state, pause_reason, stop_reason, speed, sim_ms, "
                "last_event_id, owner_epoch, started_at, finished_at "
                "FROM runner.runner_states WHERE session_id = $1",
                session_id,
            )
            summary = await connection.fetchrow(
                "SELECT observed_outcome, duplicate_count, late_count "
                "FROM observed.session_summaries WHERE session_id = $1",
                session_id,
            )
            config = await connection.fetchrow(
                "SELECT scenario_preset_id, seed, config, config_schema_version "
                "FROM private.simulation_configs WHERE session_id = $1",
                session_id,
            )
            truth = await connection.fetchrow(
                "SELECT internal_outcome, failure_reason, installed_version "
                "FROM private.session_truth WHERE session_id = $1",
                session_id,
            )
            events = [
                dict(event)
                for event in await connection.fetch(
                    "SELECT event_id, sim_ms, recorded_at, event_type, visibility, "
                    "schema_version, payload FROM runner.session_events "
                    "WHERE session_id = $1 ORDER BY event_id",
                    session_id,
                )
            ]
            counts = {}
            for table in (
                "observed.telemetry_samples",
                "observed.findings",
                "private.state_transitions",
                "private.session_checkpoints",
            ):
                counts[table] = await connection.fetchval(
                    f"SELECT count(*) FROM {table} WHERE session_id = $1", session_id
                )
            totals = {}
            for table in (
                "runner.update_sessions",
                "runner.runner_states",
                "observed.session_summaries",
                "private.simulation_configs",
                "private.session_truth",
                "runner.session_events",
            ):
                totals[table] = await connection.fetchval(f"SELECT count(*) FROM {table}")
            return {
                "session": dict(row),
                "state": dict(state),
                "summary": dict(summary),
                "config": dict(config),
                "truth": dict(truth),
                "events": events,
                "counts": counts,
                "totals": totals,
            }

    state = _run(read_state())
    assert state["session"]["vehicle_id"] == uuid.UUID(vehicle["id"])
    assert state["session"]["starting_version"] == "SYN-1.4.0"
    assert state["session"]["target_version"] == "SYN-1.5.0"
    assert state["session"]["policy_hash"] == load_default_policy().policy_hash
    assert state["session"]["engine_version"] == ENGINE_VERSION

    assert state["state"] == {
        "runner_state": "CREATED",
        "pause_reason": None,
        "stop_reason": None,
        "speed": "60",
        "sim_ms": 0,
        "last_event_id": 1,
        "owner_epoch": 0,
        "started_at": None,
        "finished_at": None,
    }, state["state"]
    assert state["summary"] == {
        "observed_outcome": "PENDING",
        "duplicate_count": 0,
        "late_count": 0,
    }, state["summary"]

    stored_config = state["config"]
    assert stored_config["scenario_preset_id"] == uuid.UUID(scenario["id"])
    assert stored_config["seed"] == 7
    assert stored_config["config_schema_version"] == 1
    loaded = SimulationConfig.model_validate(json.loads(stored_config["config"]))
    expected = core_config("missing_telemetry").model_copy(
        update={
            "vehicle_id": vehicle["synthetic_code"],
            "vehicle_profile": profile,
            "initial_version": "SYN-1.4.0",
            "target_version": "SYN-1.5.0",
            "seed": 7,
        }
    )
    assert loaded == expected
    assert loaded.faults.telemetry_suppression is not None
    assert loaded.faults.telemetry_suppression.after_download_ms == 400000

    assert state["truth"] == {
        "internal_outcome": "PENDING",
        "failure_reason": None,
        "installed_version": "SYN-1.4.0",
    }, state["truth"]

    events = state["events"]
    assert len(events) == 1
    event = events[0]
    assert (event["event_id"], event["sim_ms"], event["event_type"], event["visibility"]) == (
        1,
        0,
        "SESSION_CREATED",
        "ADMIN",
    )
    assert event["schema_version"] == 1
    payload_json = event["payload"]
    event_payload = json.loads(payload_json) if isinstance(payload_json, str) else payload_json
    assert event_payload == {
        "vehicle_id": vehicle["id"],
        "starting_version": "SYN-1.4.0",
        "target_version": "SYN-1.5.0",
    }
    lowered = json.dumps(event_payload).lower()
    assert "scenario" not in lowered and "seed" not in lowered
    assert scenario["id"] not in payload_json and scenario["slug"] not in payload_json

    assert state["counts"] == {
        "observed.telemetry_samples": 0,
        "observed.findings": 0,
        "private.state_transitions": 0,
        "private.session_checkpoints": 0,
    }
    assert state["totals"] == {
        "runner.update_sessions": 1,
        "runner.runner_states": 1,
        "observed.session_summaries": 1,
        "private.simulation_configs": 1,
        "private.session_truth": 1,
        "runner.session_events": 1,
    }, state["totals"]

    # Nothing starts a runner: waiting wall time changes neither state nor event count.
    time.sleep(0.35)
    assert api_client.get(f"/sessions/{session_id}").json() == session
    assert (
        _run(
            _scalar(
                db_urls,
                "SELECT count(*) FROM runner.session_events WHERE session_id = $1",
                session_id,
            )
        )
        == 1
    )


def test_session_defaults_allowed_speeds_and_seed(
    api_client: httpx.Client, db_urls: DatabaseUrls
) -> None:
    vehicle = support.seeded_vehicle(api_client)
    scenario_id = support.scenario_id_by_slug(api_client, "healthy")
    base = {
        "vehicle_id": vehicle["id"],
        "scenario_id": scenario_id,
        "target_version": "SYN-1.5.0",
    }

    default_response = api_client.post("/sessions", json=base)
    assert default_response.status_code == 201, default_response.text
    default_session = default_response.json()
    assert default_session["speed"] == 1
    assert default_session["runner_state"] == "CREATED"

    instant_response = api_client.post("/sessions", json={**base, "speed": "instant"})
    assert instant_response.status_code == 201, instant_response.text
    assert instant_response.json()["speed"] == "instant"

    zero_seed = api_client.post("/sessions", json={**base, "seed": 0})
    assert zero_seed.status_code == 201, zero_seed.text

    speeds = [1, 5, 10, 30, 60, 120]
    created: dict[str, int | str] = {}
    for speed in speeds:
        response = api_client.post("/sessions", json={**base, "speed": speed, "seed": 3})
        assert response.status_code == 201, (speed, response.text)
        body = response.json()
        assert body["speed"] == speed, (speed, body["speed"])
        created[body["id"]] = speed

    default_id = uuid.UUID(default_session["id"])
    instant_id = uuid.UUID(instant_response.json()["id"])
    zero_id = uuid.UUID(zero_seed.json()["id"])

    async def read_speeds() -> dict[str, tuple[str, int]]:
        async with connected(db_urls.owner_dsn) as connection:
            rows = await connection.fetch(
                "SELECT s.id::text AS id, r.speed, c.seed "
                "FROM runner.update_sessions AS s "
                "JOIN runner.runner_states AS r ON r.session_id = s.id "
                "JOIN private.simulation_configs AS c ON c.session_id = s.id"
            )
            return {row["id"]: (row["speed"], row["seed"]) for row in rows}

    stored = _run(read_speeds())
    assert stored[str(default_id)] == ("1", 42)
    assert stored[str(instant_id)] == ("instant", 42)
    assert stored[str(zero_id)] == ("1", 0)
    for session_id, speed in created.items():
        assert stored[session_id] == (str(speed), 3), (session_id, stored[session_id])


def test_session_validation_errors_do_not_echo_values_and_store_nothing(
    api_client: httpx.Client, db_urls: DatabaseUrls
) -> None:
    sentinel = support.new_sentinel("SENT")
    vehicle = support.create_vehicle(api_client)
    scenario_id = support.scenario_id_by_slug(api_client, "healthy")
    base = {
        "vehicle_id": vehicle["id"],
        "scenario_id": scenario_id,
        "target_version": "SYN-1.5.0",
    }
    created = support.create_session(api_client, vehicle["id"], scenario_id)
    before = support.snapshot_database(db_urls)

    cases: dict[str, dict[str, object]] = {
        "speed_2": {**base, "speed": 2},
        "speed_true": {**base, "speed": True},
        "speed_fast": {**base, "speed": "fast"},
        "speed_numeric_string": {**base, "speed": "1"},
        "speed_float": {**base, "speed": 1.5},
        "speed_zero": {**base, "speed": 0},
        "speed_negative": {**base, "speed": -1},
        "seed_negative": {**base, "seed": -1},
        "seed_fraction": {**base, "seed": 1.5},
        "seed_string": {**base, "seed": "7"},
        "seed_true": {**base, "seed": True},
        "seed_too_large": {**base, "seed": 2_147_483_648},
        "target_same_as_start": {**base, "target_version": "SYN-1.4.0"},
        "target_empty": {**base, "target_version": ""},
        "target_invalid_identifier": {**base, "target_version": f"{sentinel}/bad"},
        "vehicle_unknown": {**base, "vehicle_id": str(uuid.uuid4())},
        "scenario_unknown": {**base, "scenario_id": str(uuid.uuid4())},
        "vehicle_sentinel": {**base, "vehicle_id": sentinel},
        "scenario_sentinel": {**base, "scenario_id": sentinel},
        "vehicle_integer": {**base, "vehicle_id": 123},
        "unknown_faults": {**base, "faults": {}},
        "unknown_field_sentinel": {**base, sentinel: sentinel},
        "missing_target": {k: v for k, v in base.items() if k != "target_version"},
        "missing_vehicle": {k: v for k, v in base.items() if k != "vehicle_id"},
        "missing_scenario": {k: v for k, v in base.items() if k != "scenario_id"},
        "seed_sentinel": {**base, "seed": sentinel},
    }
    for name, payload in cases.items():
        response = api_client.post("/sessions", json=payload)
        assert_error(
            response,
            422,
            "VALIDATION_ERROR",
            forbidden=[sentinel, "not-a-uuid"],
        )
        assert name not in response.text, name

    assert support.snapshot_database(db_urls) == before
    assert _run(_scalar(db_urls, "SELECT count(*) FROM runner.update_sessions")) == 1
    assert _run(_scalar(db_urls, "SELECT count(*) FROM runner.session_events")) == 1
    assert api_client.get(f"/sessions/{created['id']}").status_code == 200


def test_unknown_ids_and_routes_return_the_error_envelope(api_client: httpx.Client) -> None:
    for path in (
        f"/vehicles/{uuid.uuid4()}",
        f"/sessions/{uuid.uuid4()}",
        f"/scenarios/{uuid.uuid4()}",
        "/not-a-route",
    ):
        response = api_client.get(path)
        assert_error(response, 404, "NOT_FOUND")

    sentinel = support.new_sentinel("SENT")
    for path in (f"/sessions/{sentinel}", f"/vehicles/{sentinel}", f"/scenarios/{sentinel}"):
        assert_error(api_client.get(path), 422, "VALIDATION_ERROR", forbidden=[sentinel])


def test_pagination_is_newest_first_and_cursors_are_opaque_and_kind_scoped(
    api_client: httpx.Client, db_urls: DatabaseUrls
) -> None:
    support.create_vehicle(api_client)
    vehicle = support.seeded_vehicle(api_client)
    scenario_id = support.scenario_id_by_slug(api_client, "healthy")
    created_ids = [
        support.create_session(api_client, vehicle["id"], scenario_id)["id"] for _ in range(4)
    ]

    full_sessions = support.list_items(api_client, "/sessions")
    full_ids = [item["id"] for item in full_sessions]
    assert full_ids == _session_order(db_urls)
    assert set(full_ids) == set(created_ids)
    timestamps = [item["created_at"] for item in full_sessions]
    assert timestamps == sorted(timestamps, reverse=True)

    paged_one, pages_one, cursors_one = _collect_pages(api_client, "/sessions", limit=1)
    assert [item["id"] for item in paged_one] == full_ids
    assert pages_one == len(full_ids)
    assert len(cursors_one) == len(full_ids) - 1
    paged_two, pages_two, _ = _collect_pages(api_client, "/sessions", limit=2)
    assert [item["id"] for item in paged_two] == full_ids
    assert pages_two == 2

    full_vehicles = support.list_items(api_client, "/vehicles")
    assert [item["id"] for item in full_vehicles] == _vehicle_order(db_urls)
    paged_vehicles, _, _ = _collect_pages(api_client, "/vehicles", limit=1)
    assert [item["id"] for item in paged_vehicles] == [item["id"] for item in full_vehicles]

    full_scenarios = support.list_items(api_client, "/scenarios")
    paged_scenarios, scenario_pages, _ = _collect_pages(api_client, "/scenarios", limit=2)
    assert [item["id"] for item in paged_scenarios] == [item["id"] for item in full_scenarios]
    assert scenario_pages == 3
    assert [item["slug"] for item in full_scenarios] == sorted(
        item["slug"] for item in full_scenarios
    )

    session_cursor = cursors_one[0]
    assert session_cursor and session_cursor not in {item["id"] for item in full_sessions}
    assert "created_at" not in session_cursor and " " not in session_cursor

    vehicle_page = api_client.get("/vehicles", params={"limit": 1}).json()
    vehicle_cursor = vehicle_page["next_cursor"]
    assert vehicle_cursor
    scenario_cursor = api_client.get("/scenarios", params={"limit": 1}).json()["next_cursor"]
    assert scenario_cursor

    # A cursor is tied to its list: another list's cursor is a validation error.
    for path, cursor in (
        ("/vehicles", session_cursor),
        ("/scenarios", session_cursor),
        ("/sessions", vehicle_cursor),
        ("/sessions", scenario_cursor),
    ):
        response = api_client.get(path, params={"limit": 1, "cursor": cursor})
        assert_error(response, 422, "VALIDATION_ERROR", forbidden=[cursor])

    # Valid limits 1 and 200 are accepted.
    assert api_client.get("/sessions", params={"limit": 1}).status_code == 200
    assert api_client.get("/sessions", params={"limit": 200}).status_code == 200
    assert api_client.get("/vehicles", params={"limit": 1}).status_code == 200


def test_list_query_validation_rejects_malformed_limits_and_cursors(
    api_client: httpx.Client,
) -> None:
    sentinel = support.new_sentinel("SENT")
    malformed: list[tuple[str, object]] = [
        ("limit", 0),
        ("limit", 201),
        ("limit", -1),
        ("limit", "a"),
        ("limit", 1.5),
        ("cursor", "not-a-cursor"),
        ("cursor", "e30="),
        ("cursor", sentinel),
        ("cursor", ""),
        ("cursor", "A" * 513),
        ("sort", sentinel),
    ]
    for key, value in malformed:
        response = api_client.get("/sessions", params={key: value})
        assert_error(response, 422, "VALIDATION_ERROR", forbidden=[sentinel, "not-a-cursor"])

    duplicated = api_client.get("/sessions", params=[("limit", "1"), ("limit", "2")])
    assert_error(duplicated, 422, "VALIDATION_ERROR")

    vehicle = support.seeded_vehicle(api_client)
    unknown_query = api_client.get(f"/sessions/{vehicle['id']}", params={"x": sentinel})
    # The seeded vehicle is not a session id; whatever the outcome it must be an envelope,
    # and the unknown parameter is refused before the lookup.
    assert_error(unknown_query, 422, "VALIDATION_ERROR", forbidden=[sentinel])


def test_session_creation_rolls_back_every_row_when_event_insert_fails(
    api_client: httpx.Client, api_server: support.ApiServer, db_urls: DatabaseUrls
) -> None:
    marker = support.new_marker("TRIGGER")
    vehicle = support.create_vehicle(api_client)
    scenario_id = support.scenario_id_by_slug(api_client, "healthy")
    before = support.snapshot_database(db_urls)

    async def install_trigger() -> None:
        async with connected(db_urls.owner_dsn) as connection:
            await connection.execute(
                "CREATE OR REPLACE FUNCTION private.r10_fail_event() RETURNS trigger "
                "LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION '%', '" + marker + "'; END $$"
            )
            await connection.execute(
                "CREATE TRIGGER r10_fail_event_trigger BEFORE INSERT ON runner.session_events "
                "FOR EACH ROW EXECUTE FUNCTION private.r10_fail_event()"
            )

    async def drop_trigger() -> None:
        async with connected(db_urls.owner_dsn) as connection:
            await connection.execute(
                "DROP TRIGGER IF EXISTS r10_fail_event_trigger ON runner.session_events"
            )
            await connection.execute("DROP FUNCTION IF EXISTS private.r10_fail_event()")

    payload = {
        "vehicle_id": vehicle["id"],
        "scenario_id": scenario_id,
        "target_version": "SYN-1.5.0",
    }
    _run(install_trigger())
    try:
        response = api_client.post("/sessions", json=payload)
        assert_error(response, 500, "INTERNAL_ERROR", forbidden=[marker])
        assert marker not in response.text
        assert support.snapshot_database(db_urls) == before
        for table in (
            "runner.update_sessions",
            "runner.runner_states",
            "observed.session_summaries",
            "private.simulation_configs",
            "private.session_truth",
            "runner.session_events",
        ):
            assert _run(_scalar(db_urls, f"SELECT count(*) FROM {table}")) == 0, table
        time.sleep(0.25)
        log = api_server.read_log()
        assert marker not in log, "the trigger message reached the server log"
        assert "Traceback" not in log
    finally:
        _run(drop_trigger())

    retry = api_client.post("/sessions", json=payload)
    assert retry.status_code == 201, retry.text
    assert retry.json()["runner_state"] == "CREATED"
    assert _run(_scalar(db_urls, "SELECT count(*) FROM runner.session_events")) == 1


def test_concurrent_vehicle_creation_has_exactly_one_winner(
    api_server: support.ApiServer, db_urls: DatabaseUrls
) -> None:
    code = f"SYN-RACE-{uuid.uuid4().hex[:10].upper()}"
    payload = support.vehicle_payload(code=code)
    workers = 8
    barrier = threading.Barrier(workers)

    def post(_: int) -> httpx.Response:
        barrier.wait(timeout=20)
        return httpx.post(f"{api_server.api_url}/vehicles", json=payload, timeout=30.0)

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        responses = list(pool.map(post, range(workers)))

    statuses = sorted(response.status_code for response in responses)
    assert statuses == [201] + [409] * (workers - 1), [
        (response.status_code, response.text[:200]) for response in responses
    ]
    winners = [response for response in responses if response.status_code == 201]
    assert len(winners) == 1
    assert set(winners[0].json()) == support.VEHICLE_FIELDS
    for response in responses:
        if response.status_code == 409:
            assert_error(response, 409, "CONFLICT")

    assert (
        _run(
            _scalar(
                db_urls,
                "SELECT count(*) FROM observed.vehicles WHERE synthetic_code = $1",
                code,
            )
        )
        == 1
    )
    assert _run(_scalar(db_urls, "SELECT count(*) FROM observed.vehicles")) == 2


def test_concurrent_session_creation_yields_unique_sessions_and_events(
    api_server: support.ApiServer, db_urls: DatabaseUrls
) -> None:
    vehicle = support.seeded_vehicle(httpx.Client(base_url=api_server.api_url))
    scenario_id = support.scenario_id_by_slug(httpx.Client(base_url=api_server.api_url), "healthy")
    payload = {
        "vehicle_id": vehicle["id"],
        "scenario_id": scenario_id,
        "target_version": "SYN-1.5.0",
        "seed": 11,
    }
    workers = 8
    barrier = threading.Barrier(workers)

    def post(_: int) -> httpx.Response:
        barrier.wait(timeout=20)
        return httpx.post(f"{api_server.api_url}/sessions", json=payload, timeout=30.0)

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        responses = list(pool.map(post, range(workers)))

    assert all(response.status_code == 201 for response in responses), [
        (response.status_code, response.text[:200]) for response in responses
    ]
    bodies = [response.json() for response in responses]
    ids = {body["id"] for body in bodies}
    assert len(ids) == workers
    for body in bodies:
        assert set(body) == support.SESSION_FIELDS
        assert body["runner_state"] == "CREATED"
        assert body["last_event_id"] == 1

    async def check() -> tuple[int, int, int]:
        async with connected(db_urls.owner_dsn) as connection:
            sessions = await connection.fetchval("SELECT count(*) FROM runner.update_sessions")
            events = await connection.fetchval("SELECT count(*) FROM runner.session_events")
            states = await connection.fetchval("SELECT count(*) FROM runner.runner_states")
            return sessions, events, states

    assert _run(check()) == (workers, workers, workers)
    assert (
        _run(
            _scalar(
                db_urls,
                "SELECT count(*) FROM runner.session_events WHERE event_type = 'SESSION_CREATED' "
                "AND event_id = 1 AND visibility = 'ADMIN'",
            )
        )
        == workers
    )


def _openapi_response_names(spec: dict[str, object]) -> set[str]:
    """Collect every response property name a technician route can expose.

    Lab scenario paths are excluded: scenario configuration is Lab-only. The evaluator
    ground truth is excluded too: it is the one response that deliberately carries
    private fields and is guarded by its own token. References are followed through
    ``components.schemas`` (with a cycle guard), like a client would.
    """

    def names(node: object, seen: set[str]) -> set[str]:
        found: set[str] = set()
        if isinstance(node, dict):
            reference = node.get("$ref")
            if isinstance(reference, str):
                name = reference.split("/")[-1]
                if name not in seen:
                    seen.add(name)
                    found |= names(spec["components"]["schemas"].get(name, {}), seen)
            properties = node.get("properties", {})
            if isinstance(properties, dict):
                found |= set(properties)
                for value in properties.values():
                    found |= names(value, seen)
            for key, value in node.items():
                if key in {"properties", "$ref"}:
                    continue
                found |= names(value, seen)
        elif isinstance(node, list):
            for item in node:
                found |= names(item, seen)
        return found

    collected: set[str] = set()
    paths = spec["paths"]
    assert isinstance(paths, dict)
    for path, operations in paths.items():
        if "scenarios" in path or "ground-truth" in path:
            continue
        for operation in operations.values():
            if not isinstance(operation, dict):
                continue
            for response in operation.get("responses", {}).values():
                collected |= names(response.get("content", {}), set())
    return collected


def _response_schema(
    spec: dict[str, object], path: str, method: str, status: str
) -> dict[str, object]:
    schema: object = spec["paths"][path][method]["responses"][status]["content"][
        "application/json"
    ]["schema"]
    seen: set[str] = set()
    while isinstance(schema, dict) and "$ref" in schema:
        name = str(schema["$ref"]).split("/")[-1]
        assert name not in seen, name
        seen.add(name)
        schema = spec["components"]["schemas"][name]
    assert isinstance(schema, dict)
    return schema


def test_openapi_technician_responses_expose_no_private_properties(
    api_server: support.ApiServer,
) -> None:
    spec = httpx.get(api_server.base_url + "/openapi.json", timeout=30.0).json()
    paths = spec["paths"]
    assert all(path.startswith("/api/v1/") for path in paths), sorted(paths)
    for required in (
        "/api/v1/health/live",
        "/api/v1/health/ready",
        "/api/v1/vehicles",
        "/api/v1/vehicles/{vehicle_id}",
        "/api/v1/scenarios",
        "/api/v1/scenarios/{scenario_id}",
        "/api/v1/sessions",
        "/api/v1/sessions/{session_id}",
    ):
        assert required in paths, required
    assert set(paths["/api/v1/vehicles"]) == {"get", "post"}
    assert set(paths["/api/v1/sessions"]) == {"get", "post"}

    names = _openapi_response_names(spec)
    assert {"runner_state", "synthetic_code"} <= names, sorted(names)
    forbidden = [
        name
        for name in names
        if any(marker in name.lower() for marker in support.FORBIDDEN_RESPONSE_PROPERTIES)
    ]
    assert not forbidden, f"private property names in technician schemas: {forbidden}"

    session_schema = _response_schema(spec, "/api/v1/sessions/{session_id}", "get", "200")
    assert set(session_schema["properties"]) == support.SESSION_FIELDS, sorted(
        session_schema["properties"]
    )
    vehicle_schema = _response_schema(spec, "/api/v1/vehicles/{vehicle_id}", "get", "200")
    assert set(vehicle_schema["properties"]) == support.VEHICLE_FIELDS
    scenario_schema = _response_schema(spec, "/api/v1/scenarios/{scenario_id}", "get", "200")
    assert set(scenario_schema["properties"]) == support.SCENARIO_FIELDS
    assert "config" in scenario_schema["properties"]

    error_schema = spec["components"]["schemas"]["ErrorEnvelope"]["properties"]
    assert set(error_schema) == support.ERROR_FIELDS
