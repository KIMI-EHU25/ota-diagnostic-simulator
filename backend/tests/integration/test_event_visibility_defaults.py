"""Visibility defaults for event types that may be recorded as PRIVATE.

A forgotten ``visibility`` argument must never turn an internal stage change into an
OBSERVED row. ``STAGE_CHANGED`` and ``OWNER_CHANGED`` may be PRIVATE, so neither has a
default visibility: the writer refuses an unnamed call before anything is stored.
"""

from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from sqlalchemy import text

from . import support
from .support import DatabaseUrls, connected

pytestmark = pytest.mark.integration


def _run(coroutine):
    return asyncio.run(coroutine)


def _app_pool(db_urls: DatabaseUrls):
    from ota_sim.persistence.pools import ApplicationPool

    return ApplicationPool(db_urls.raw_env()["OTA_DATABASE_URL"])


@pytest.fixture
def created_session(api_client) -> dict:
    vehicle = support.create_vehicle(api_client, code=f"SYN-VIS-{uuid.uuid4().hex[:8].upper()}")
    scenario_id = support.scenario_id_by_slug(api_client, "healthy")
    return support.create_session(api_client, vehicle["id"], scenario_id)


async def _event_rows(connection, session_id: uuid.UUID) -> list[tuple[object, ...]]:
    rows = await connection.fetch(
        "SELECT event_id, event_type, visibility FROM runner.session_events "
        "WHERE session_id = $1 ORDER BY event_id",
        session_id,
    )
    return [tuple(row) for row in rows]


async def _transaction_event_rows(connection, session_id: uuid.UUID) -> list[tuple[object, ...]]:
    result = await connection.execute(
        text(
            "SELECT event_id, event_type, visibility FROM runner.session_events "
            "WHERE session_id = :session_id ORDER BY event_id"
        ),
        {"session_id": session_id},
    )
    return [tuple(row) for row in result]


async def _transaction_last_event_id(connection, session_id: uuid.UUID) -> int:
    value = await connection.scalar(
        text("SELECT last_event_id FROM runner.runner_states WHERE session_id = :session_id"),
        {"session_id": session_id},
    )
    return int(value)


def test_only_private_capable_event_types_have_no_default_visibility() -> None:
    from ota_sim.persistence.events import EVENT_SPECS, EventType, EventVisibility

    private_capable = {
        event_type
        for (event_type, _version), spec in EVENT_SPECS.items()
        if EventVisibility.PRIVATE in spec.allowed_visibility
    }
    assert private_capable == {EventType.OWNER_CHANGED, EventType.STAGE_CHANGED}

    for (event_type, _version), spec in EVENT_SPECS.items():
        if event_type in private_capable:
            assert spec.default_visibility is None, event_type
        else:
            assert spec.default_visibility in spec.allowed_visibility, event_type

    assert EVENT_SPECS[(EventType.STAGE_CHANGED, 1)].allowed_visibility == frozenset(
        {EventVisibility.OBSERVED, EventVisibility.PRIVATE}
    )
    assert EVENT_SPECS[(EventType.OWNER_CHANGED, 1)].allowed_visibility == frozenset(
        {EventVisibility.ADMIN, EventVisibility.PRIVATE}
    )


@pytest.mark.parametrize("event_kind", ["stage-changed", "owner-changed"])
def test_writer_refuses_a_private_capable_event_without_named_visibility(
    created_session: dict, db_urls: DatabaseUrls, event_kind: str
) -> None:
    from ota_sim.persistence.events import (
        EventVisibilityMismatch,
        EventVisibilityRequired,
        EventWriteError,
        OwnerChangedPayload,
        StageChangedPayload,
        append_event,
    )

    if event_kind == "stage-changed":
        payload = StageChangedPayload(from_stage="DOWNLOADING", to_stage="VERIFYING")
        expected_type = "STAGE_CHANGED"
    else:
        payload = OwnerChangedPayload(owner_epoch=2, previous_epoch=1)
        expected_type = "OWNER_CHANGED"

    session_id = uuid.UUID(created_session["id"])
    pool = _app_pool(db_urls)

    async def scenario():
        try:
            async with pool.begin() as connection:
                with pytest.raises(EventVisibilityRequired) as excinfo:
                    await append_event(connection, session_id, payload, sim_ms=10)
                assert isinstance(excinfo.value, EventVisibilityMismatch)
                assert isinstance(excinfo.value, EventWriteError)
                # Nothing was inserted and no event id or cursor value was consumed.
                assert await _transaction_event_rows(connection, session_id) == [
                    (1, "SESSION_CREATED", "ADMIN")
                ]
                assert await _transaction_last_event_id(connection, session_id) == 1
                # A named visibility on the same payload is accepted right afterwards.
                record = await append_event(
                    connection, session_id, payload, visibility="PRIVATE", sim_ms=20
                )
                assert record.event_id == 2
            async with connected(db_urls.owner_dsn) as owner:
                return record.event_id, await _event_rows(owner, session_id)
        finally:
            await pool.dispose()

    event_id, rows = _run(scenario())
    assert event_id == 2
    assert rows == [
        (1, "SESSION_CREATED", "ADMIN"),
        (2, expected_type, "PRIVATE"),
    ]


def test_writer_refuses_a_stage_changed_mapping_without_named_visibility(
    created_session: dict, db_urls: DatabaseUrls
) -> None:
    from ota_sim.persistence.events import EventVisibilityRequired, append_event

    session_id = uuid.UUID(created_session["id"])
    pool = _app_pool(db_urls)

    async def scenario():
        try:
            try:
                async with pool.begin() as connection:
                    await append_event(
                        connection,
                        session_id,
                        {"from_stage": "IDLE", "to_stage": "UPDATE_AVAILABLE"},
                        event_type="STAGE_CHANGED",
                        sim_ms=10,
                    )
            except EventVisibilityRequired:
                pass
            else:
                raise AssertionError("an unnamed STAGE_CHANGED mapping was accepted")
            async with connected(db_urls.owner_dsn) as owner:
                return await _event_rows(owner, session_id)
        finally:
            await pool.dispose()

    assert _run(scenario()) == [(1, "SESSION_CREATED", "ADMIN")]

    # The mapping form still works with a named visibility.
    async def accepted():
        try:
            async with pool.begin() as connection:
                return await append_event(
                    connection,
                    session_id,
                    {"from_stage": "IDLE", "to_stage": "UPDATE_AVAILABLE"},
                    event_type="STAGE_CHANGED",
                    visibility="OBSERVED",
                    sim_ms=10,
                )
        finally:
            await pool.dispose()

    record = _run(accepted())
    assert record.event_id == 2
    assert record.visibility.value == "OBSERVED"


def test_named_visibilities_are_stored_and_private_rows_stay_out_of_the_technician_view(
    created_session: dict, db_urls: DatabaseUrls
) -> None:
    from ota_sim.persistence.events import (
        OwnerChangedPayload,
        StageChangedPayload,
        append_event,
    )

    session_id = uuid.UUID(created_session["id"])
    pool = _app_pool(db_urls)
    observed = StageChangedPayload(from_stage="IDLE", to_stage="UPDATE_AVAILABLE")
    private = StageChangedPayload(from_stage="DOWNLOADING", to_stage="VERIFYING")

    async def scenario():
        try:
            async with pool.begin() as connection:
                records = [
                    await append_event(
                        connection, session_id, observed, visibility="OBSERVED", sim_ms=10
                    ),
                    await append_event(
                        connection, session_id, private, visibility="PRIVATE", sim_ms=20
                    ),
                    await append_event(
                        connection,
                        session_id,
                        OwnerChangedPayload(owner_epoch=2, previous_epoch=1),
                        visibility="ADMIN",
                        sim_ms=30,
                    ),
                    await append_event(
                        connection,
                        session_id,
                        OwnerChangedPayload(owner_epoch=3, previous_epoch=2),
                        visibility="PRIVATE",
                        sim_ms=40,
                    ),
                ]
            async with connected(db_urls.technician_dsn) as technician:
                visible = await technician.fetch(
                    "SELECT event_id, event_type, payload::text AS payload "
                    "FROM technician.session_events WHERE session_id = $1 ORDER BY event_id",
                    session_id,
                )
            async with connected(db_urls.owner_dsn) as owner:
                stored = await _event_rows(owner, session_id)
            return records, stored, [dict(row) for row in visible]
        finally:
            await pool.dispose()

    records, stored, visible = _run(scenario())
    recorded = [
        (record.event_id, record.event_type.value, record.visibility.value) for record in records
    ]
    assert recorded == [
        (2, "STAGE_CHANGED", "OBSERVED"),
        (3, "STAGE_CHANGED", "PRIVATE"),
        (4, "OWNER_CHANGED", "ADMIN"),
        (5, "OWNER_CHANGED", "PRIVATE"),
    ]
    assert stored == [
        (1, "SESSION_CREATED", "ADMIN"),
        (2, "STAGE_CHANGED", "OBSERVED"),
        (3, "STAGE_CHANGED", "PRIVATE"),
        (4, "OWNER_CHANGED", "ADMIN"),
        (5, "OWNER_CHANGED", "PRIVATE"),
    ]
    # 0004: the technician view numbers the public rows only. STAGE_CHANGED and
    # OWNER_CHANGED are never public, whatever their visibility; only the creation
    # event is numbered and shown, and its event_id is the public number 1.
    assert [row["event_id"] for row in visible] == [1]
    assert [row["event_type"] for row in visible] == ["SESSION_CREATED"]
    assert json.loads(visible[0]["payload"])["target_version"] == "SYN-1.5.0"
