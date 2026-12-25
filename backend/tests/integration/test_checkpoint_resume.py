"""Stored version 1 diagnostic checkpoints still resume through the database."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from uuid import uuid4

import asyncpg
import pytest

from ota_sim.persistence.pools import ApplicationPool
from ota_sim.runner.store import (
    StateUnreadable,
    commit_next_tick,
    load_runtime,
    start_session_transaction,
)

from . import support
from .support import DatabaseUrls
from .test_runner_db import (
    _application_pool,
    _create_case_session,
    _ownership_epoch,
    semantic_state,
)


async def _convert_to_v1(owner: asyncpg.Connection, session_id) -> dict:
    row = await owner.fetchrow(
        "SELECT rule_memory FROM private.session_checkpoints WHERE session_id = $1",
        session_id,
    )
    assert row is not None
    raw = row["rule_memory"]
    memory = json.loads(raw) if isinstance(raw, str) else dict(raw)
    assert memory["memory_version"] == 2
    v1 = {key: value for key, value in memory.items() if key != "low_pattern_start_sim_ms"}
    v1["memory_version"] = 1
    await owner.execute(
        "UPDATE private.session_checkpoints SET rule_memory = CAST($2 AS jsonb) "
        "WHERE session_id = $1",
        session_id,
        json.dumps(v1),
    )
    return v1


async def _insert_slow_preset(owner: asyncpg.Connection) -> str:
    row = await owner.fetchrow(
        "SELECT config FROM private.scenario_presets WHERE slug = 'healthy' AND version = 1"
    )
    assert row is not None
    config = json.loads(row["config"]) if isinstance(row["config"], str) else dict(row["config"])
    config["bandwidth_mbps"] = "0"
    config["watchdog_ms"] = 300_000
    config["package_size_bytes"] = 10_000_000
    config["initial_version"] = "SYN-1.4.0"
    config["target_version"] = "SYN-1.5.0"
    slug = f"slow-pattern-{uuid4().hex[:8]}"
    vehicle_code = f"SYN-SLOW-{uuid4().hex[:8]}"
    await owner.execute(
        "INSERT INTO observed.vehicles (synthetic_code, profile, last_confirmed_version) "
        "VALUES ($1, 'synthetic-sedan-lr-v1', 'SYN-1.4.0')",
        vehicle_code,
    )
    await owner.execute(
        "INSERT INTO private.scenario_presets (id, slug, version, title, config) "
        "VALUES ($1, $2, 1, $3, CAST($4 AS jsonb))",
        uuid4(),
        slug,
        "Slow pattern checkpoint test",
        json.dumps(config),
    )
    return slug, vehicle_code


async def _resume_case(
    pool: ApplicationPool,
    owner: asyncpg.Connection,
    case: str,
    stop,
    limit: int = 2000,
    *,
    vehicle_code: str | None = None,
) -> None:
    if vehicle_code is None:
        vehicle_code = f"SYN-CHECK-{uuid4().hex[:8]}"
        await owner.execute(
            "INSERT INTO observed.vehicles (synthetic_code, profile, last_confirmed_version) "
            "VALUES ($1, 'synthetic-sedan-lr-v1', 'SYN-1.4.0')",
            vehicle_code,
        )
    # Two identical sessions: one is converted to a version 1 checkpoint, the other
    # continues uninterrupted as the reference.
    target_id = await _create_case_session(
        pool, case=case, speed="instant", vehicle_code=vehicle_code
    )
    reference_id = await _create_case_session(
        pool, case=case, speed="instant", vehicle_code=vehicle_code
    )
    epoch = await _ownership_epoch(owner)
    target = (
        await start_session_transaction(pool, session_id=target_id, owner_epoch=epoch)
    ).runtime
    reference = (
        await start_session_transaction(pool, session_id=reference_id, owner_epoch=epoch)
    ).runtime
    assert target is not None and reference is not None
    for _ in range(limit):
        if stop(target):
            break
        target_written = await commit_next_tick(pool, target)
        reference_written = await commit_next_tick(pool, reference)
        assert target_written.finished == reference_written.finished
    assert stop(target), "target did not reach the checkpoint point"

    v1 = await _convert_to_v1(owner, target_id)
    assert "low_pattern_start_sim_ms" not in v1
    damaged = {**v1, "unexpected_field": 1}
    await owner.execute(
        "UPDATE private.session_checkpoints SET rule_memory = CAST($2 AS jsonb) "
        "WHERE session_id = $1",
        target_id,
        json.dumps(damaged),
    )
    with pytest.raises(StateUnreadable):
        await load_runtime(pool, target_id, expected_epoch=epoch)
    await owner.execute(
        "UPDATE private.session_checkpoints SET rule_memory = CAST($2 AS jsonb) "
        "WHERE session_id = $1",
        target_id,
        json.dumps(v1),
    )
    loaded = await load_runtime(pool, target_id, expected_epoch=epoch)
    assert loaded.runtime is not None
    target = loaded.runtime
    assert target.diagnostics.export_memory().model_dump(mode="json") == (
        reference.diagnostics.export_memory().model_dump(mode="json")
    )
    done_target = False
    done_reference = False
    for _ in range(limit):
        if not done_target:
            done_target = (await commit_next_tick(pool, target)).finished
        if not done_reference:
            done_reference = (await commit_next_tick(pool, reference)).finished
        if done_target and done_reference:
            break
    assert done_target and done_reference
    assert await semantic_state(owner, target_id) == await semantic_state(owner, reference_id)


@pytest.fixture
def checkpoint_urls(db_urls: DatabaseUrls, database_ready: DatabaseUrls) -> Iterator[DatabaseUrls]:
    """A database of its own so no other module's API server can tick these sessions."""

    database = support.derived_database_name(db_urls, "checkpoint_resume")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        support.bootstrap_session_database(urls)
        yield urls
    finally:
        support.drop_database(db_urls, database)


@pytest.fixture(autouse=True)
def checkpoint_database(checkpoint_urls: DatabaseUrls) -> Iterator[DatabaseUrls]:
    support.reset_database(checkpoint_urls)
    yield checkpoint_urls


def test_version_1_checkpoints_resume_through_the_database(
    checkpoint_urls: DatabaseUrls,
) -> None:
    async def scenario() -> None:
        async with (
            _application_pool(checkpoint_urls) as pool,
            support.connected(checkpoint_urls.owner_dsn) as owner,
        ):
            await _resume_case(
                pool,
                owner,
                "healthy",
                lambda runtime: runtime.runner.sim_ms >= 60_000,
            )
            await _resume_case(
                pool,
                owner,
                "actual_stall",
                lambda runtime: runtime.diagnostics._active("DOWNLOAD_STALLED") is not None,
            )
            slow, slow_vehicle = await _insert_slow_preset(owner)
            await _resume_case(
                pool,
                owner,
                slow,
                lambda runtime: runtime.runner.sim_ms >= 200_000,
                vehicle_code=slow_vehicle,
            )

    asyncio.run(scenario())
