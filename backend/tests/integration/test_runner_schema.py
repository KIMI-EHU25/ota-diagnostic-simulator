"""Storage, ownership and update behaviour of the runner checkpoint tables.

Migration ``0003_runner_recovery`` adds the singleton ownership row, keeps the four
checkpoint state columns and the three finding collections inline (``MAIN``) and sets
fillfactor 25 on both tables. These tests read the live catalog, compare the schema
across the 0002 <-> 0003 upgrade/downgrade round trip, check that the later revisions
0004 and 0005 leave those properties intact, and measure the page growth and HOT ratio
of 14,400 updates of one checkpoint row. Going back after 0004 is not supported, so
the round trip stops at 0003. The state columns are migration-independent JSON in the
shape of the simulation, delivery and diagnostic memories.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import time
import uuid

import asyncpg
import pytest

from . import support
from .support import DatabaseUrls, connected

pytestmark = pytest.mark.integration

HEAD = "0004_diagnosis_events"
RUNNER_RECOVERY = "0003_runner_recovery"
PREVIOUS = "0002_function_defaults"

CHECKPOINT_STATE_COLUMNS = ("sim_state", "rng_state", "delivery_state", "rule_memory")
FINDING_COLLECTION_COLUMNS = ("sample_refs", "compared_values", "evidence_history")

STATE_UPDATES = 14_400
MAX_CHECKPOINT_ROW_BYTES = 2_600
MAX_GROWTH_BYTES = 1_048_576
MIN_HOT_PERCENT = 99.0

PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
EXPECTED_MAIN_STORAGE = sorted(
    [["private.session_checkpoints", column, "m"] for column in CHECKPOINT_STATE_COLUMNS]
    + [["observed.findings", column, "m"] for column in FINDING_COLLECTION_COLUMNS]
)
EXPECTED_DEFAULT_STORAGE = sorted(
    [["private.session_checkpoints", column, "x"] for column in CHECKPOINT_STATE_COLUMNS]
    + [["observed.findings", column, "x"] for column in FINDING_COLLECTION_COLUMNS]
)
EXPECTED_FILLFACTOR_25 = {
    "observed.findings": ["fillfactor=25"],
    "private.session_checkpoints": ["fillfactor=25"],
}
EXPECTED_NO_FILLFACTOR = {
    "observed.findings": [],
    "private.session_checkpoints": [],
}


def _run(coroutine):
    return asyncio.run(coroutine)


def _alembic(urls: DatabaseUrls, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "alembic", *arguments],
        cwd=support.REPO_ROOT,
        env=support.manage_env(urls),
        capture_output=True,
        text=True,
        timeout=120,
    )


def _realistic_checkpoint() -> dict[str, dict[str, object]]:
    """The four state columns as a late but calm tick exports them.

    The field names and value shapes follow the version-1 simulation, delivery and
    diagnostic memories, including the nested deterministic RNG record and the three
    parallel retry lists.
    """

    rng_state: dict[str, object] = {
        "memory_version": 1,
        "strategy": "deterministic",
        "random_numbers_used": False,
        "seed": 18446744073709551615,
    }
    sim_state: dict[str, object] = {
        "memory_version": 1,
        "sim_ms": 3_600_000,
        "ticks": 3600,
        "stage": "DOWNLOADING",
        "stage_elapsed_ms": 120_000,
        "download_started_sim_ms": 15_000,
        "downloaded_bytes": 900_000_000,
        "transferred_bytes": 910_000_000,
        "fractional_carry": "0.123456789",
        "retries": 5,
        "connected": True,
        "installed_version": "SYN-1.4.0",
        "failure_reason": None,
        "completion_committed": False,
        "checkpoint_loss_index": 2,
        "network_outage_index": 1,
        "network_resume_sim_ms": 2_400_000,
        "retry_resume_sim_ms": 2_500_000,
        "retrying": False,
        "connecting_target_ms": 300_000,
        "last_report_sim_ms": 3_600_000,
        "last_report_retained_bytes": 900_000_000,
        "heartbeat_reports": 360,
        "transition_reports": 9,
        "started": True,
        "rng_state": rng_state,
    }
    delivery_state: dict[str, object] = {
        "memory_version": 1,
        "last_sequence": 371,
        "delivered_count": 368,
        "suppressed_count": 3,
        "delivery_window": {"after_download_ms": 60_000, "resume_at_download_ms": 120_000},
    }
    timer_codes = (
        "TELEMETRY_STALE",
        "DOWNLOAD_STALLED",
        "NETWORK_THROUGHPUT_LOW",
        "PROGRESS_REPORTING_MISMATCH",
        "EXCESSIVE_RETRIES",
        "NETWORK_INTERRUPTION",
    )
    rule_memory: dict[str, object] = {
        "memory_version": 1,
        "last_evaluated_sim_ms": 3_600_000,
        "heartbeat_gap_sequences": [101, 102, 103, 104, 105],
        "source_gap_sequences": [51, 52, 53],
        "stale_generation": 2,
        "last_accepted_stale_generation": 2,
        "fresh_epoch_start_sim_ms": 3_450_000,
        "fresh_epoch_start_delivered_sim_ms": 3_450_000,
        "stale_recovery_count": 2,
        "stale_recovery_last_source_ms": 3_420_000,
        "stale_recovery_first_source_ms": 3_300_000,
        "stale_recovery_first_delivered_sim_ms": 3_305_000,
        "cooldown_until": {
            code: 3_500_000 + index * 5_000 for index, code in enumerate(timer_codes)
        },
        "evidence_reset_sim_ms": {
            code: 3_300_000 + index * 5_000 for index, code in enumerate(timer_codes[:2])
        },
        "pending_start": {"NETWORK_THROUGHPUT_LOW": 3_580_000},
        "low_recovery_start": 3_470_000,
        "mismatch_clear_start": 3_480_000,
        "retry_quiet_reset_sim_ms": 3_590_000,
        "retry_events": [400_000, 800_000, 1_200_000, 1_600_000, 2_000_000, 2_400_000],
        "retry_event_sequences": [101, 201, 301, 401, 501, 601],
        "retry_event_source_sims": [400_000, 800_000, 1_200_000, 1_600_000, 2_000_000, 2_400_000],
    }
    return {
        "sim_state": sim_state,
        "rng_state": rng_state,
        "delivery_state": delivery_state,
        "rule_memory": rule_memory,
    }


async def _schema_metadata(urls: DatabaseUrls) -> dict[str, object]:
    """The migration-owned schema properties, in a comparable, printable form."""

    async with connected(urls.owner_dsn) as connection:
        version = str(await connection.fetchval("SELECT version_num FROM runner.alembic_version"))
        storage_rows = await connection.fetch(
            """
            SELECT n.nspname || '.' || c.relname AS table_name,
                   a.attname,
                   a.attstorage::text AS storage
            FROM pg_attribute AS a
            JOIN pg_class AS c ON c.oid = a.attrelid
            JOIN pg_namespace AS n ON n.oid = c.relnamespace
            WHERE c.relkind = 'r'
              AND a.attnum > 0
              AND NOT a.attisdropped
              AND (
                  (n.nspname = 'private' AND c.relname = 'session_checkpoints'
                   AND a.attname = ANY($1::text[]))
                  OR (n.nspname = 'observed' AND c.relname = 'findings'
                      AND a.attname = ANY($2::text[]))
              )
            ORDER BY 1, 2
            """,
            list(CHECKPOINT_STATE_COLUMNS),
            list(FINDING_COLLECTION_COLUMNS),
        )
        fillfactor_rows = await connection.fetch(
            """
            SELECT n.nspname || '.' || c.relname AS table_name, c.reloptions
            FROM pg_class AS c
            JOIN pg_namespace AS n ON n.oid = c.relnamespace
            WHERE (n.nspname = 'private' AND c.relname = 'session_checkpoints')
               OR (n.nspname = 'observed' AND c.relname = 'findings')
            ORDER BY 1
            """
        )
        index_rows = await connection.fetch(
            """
            SELECT schemaname || '.' || indexname AS name
            FROM pg_indexes
            WHERE (schemaname = 'private' AND tablename = 'session_checkpoints')
               OR (schemaname = 'runner' AND tablename = 'runner_ownership')
            ORDER BY 1
            """
        )
        has_ownership = bool(
            await connection.fetchval("SELECT to_regclass('runner.runner_ownership') IS NOT NULL")
        )
        metadata: dict[str, object] = {
            "version": version,
            "storage": [
                [row["table_name"], row["attname"], row["storage"]] for row in storage_rows
            ],
            "fillfactor": {
                row["table_name"]: list(row["reloptions"] or []) for row in fillfactor_rows
            },
            "indexes": [row["name"] for row in index_rows],
            "ownership": None,
            "ownership_privileges": None,
        }
        if has_ownership:
            metadata["ownership"] = [
                [row["singleton"], row["epoch"]]
                for row in await connection.fetch(
                    "SELECT singleton, epoch FROM runner.runner_ownership ORDER BY singleton"
                )
            ]
            metadata["ownership_privileges"] = {
                role: [
                    privilege
                    for privilege in PRIVILEGES
                    if await connection.fetchval(
                        "SELECT has_table_privilege($1, 'runner.runner_ownership', $2::text)",
                        role,
                        privilege,
                    )
                ]
                for role in ("ota_app", "ota_technician")
            }
        return metadata


def test_upgrade_seeds_epoch_zero_and_downgrade_restores_the_previous_schema(
    db_urls: DatabaseUrls,
) -> None:
    database = support.derived_database_name(db_urls, "runner_schema_roundtrip")
    urls = db_urls.with_database(database)
    support.drop_database(db_urls, database)
    try:
        result = support.run_manage("bootstrap", urls)
        assert result.returncode == 0, result.stderr[-800:]
        result = _alembic(urls, "upgrade", PREVIOUS)
        assert result.returncode == 0, (result.stdout + result.stderr)[-1200:]
        before = _run(_schema_metadata(urls))
        assert before["version"] == PREVIOUS
        assert before["ownership"] is None

        # 0003 adds the ownership row at epoch zero, MAIN storage and fillfactor 25,
        # and the new table's privileges.
        result = _alembic(urls, "upgrade", RUNNER_RECOVERY)
        assert result.returncode == 0, result.stderr[-800:]
        after_recovery = _run(_schema_metadata(urls))
        assert after_recovery == {
            "version": RUNNER_RECOVERY,
            "storage": EXPECTED_MAIN_STORAGE,
            "fillfactor": EXPECTED_FILLFACTOR_25,
            "indexes": [
                "private.session_checkpoints_pkey",
                "runner.runner_ownership_pkey",
            ],
            "ownership": [[True, 0]],
            "ownership_privileges": {"ota_app": ["SELECT", "UPDATE"], "ota_technician": []},
        }

        # The downgrade removes the ownership table and restores the storage and page
        # settings of the previous revision, so the whole metadata matches "before".
        result = _alembic(urls, "downgrade", PREVIOUS)
        assert result.returncode == 0, (result.stdout + result.stderr)[-1200:]
        assert _run(_schema_metadata(urls)) == before

        # The full upgrade reaches 0004 and leaves the 0003 properties untouched.
        result = support.run_manage("migrate", urls)
        assert result.returncode == 0, (result.stdout + result.stderr)[-1200:]
        after = _run(_schema_metadata(urls))
        assert after == {**after_recovery, "version": HEAD}
    finally:
        support.drop_database(db_urls, database)


async def _insert_checkpoint(urls: DatabaseUrls, state: dict[str, dict[str, object]]) -> uuid.UUID:
    """Insert one session and its checkpoint row as the owner, using the seeded keys."""

    async with connected(urls.owner_dsn) as connection:
        vehicle_id = await connection.fetchval(
            "SELECT id FROM observed.vehicles ORDER BY synthetic_code LIMIT 1"
        )
        policy_hash = await connection.fetchval(
            "SELECT hash FROM observed.diagnostic_policies LIMIT 1"
        )
        session_id = await connection.fetchval(
            "INSERT INTO runner.update_sessions "
            "(vehicle_id, starting_version, target_version, policy_hash, engine_version) "
            "VALUES ($1, 'SYN-1.4.0', 'SYN-1.5.0', $2, '0.1.0') RETURNING id",
            vehicle_id,
            policy_hash,
        )
        sequence = int(state["delivery_state"]["last_sequence"])
        await connection.execute(
            "INSERT INTO private.session_checkpoints "
            "(session_id, sim_ms, last_event_id, last_source_sequence, state_schema_version, "
            " sim_state, rng_state, delivery_state, rule_memory) "
            "VALUES ($1, $2, $3, $4, 1, $5::jsonb, $6::jsonb, $7::jsonb, $8::jsonb)",
            session_id,
            int(state["sim_state"]["sim_ms"]),
            sequence,
            sequence,
            json.dumps(state["sim_state"]),
            json.dumps(state["rng_state"]),
            json.dumps(state["delivery_state"]),
            json.dumps(state["rule_memory"]),
        )
        return session_id


def test_a_realistic_checkpoint_row_stays_under_2600_bytes_and_inline(
    db_urls: DatabaseUrls,
) -> None:
    state = _realistic_checkpoint()
    session_id = _run(_insert_checkpoint(db_urls, state))

    async def scenario() -> dict[str, int]:
        async with connected(db_urls.owner_dsn) as connection:
            row = await connection.fetchrow(
                """
                SELECT pg_column_size(cp) AS row_size,
                       pg_column_size(sim_state) AS sim_state_size,
                       pg_column_size(rng_state) AS rng_state_size,
                       pg_column_size(delivery_state) AS delivery_state_size,
                       pg_column_size(rule_memory) AS rule_memory_size,
                       (
                           SELECT pg_relation_size(c.reltoastrelid)
                           FROM pg_class AS c
                           WHERE c.oid = 'private.session_checkpoints'::regclass
                       ) AS toast_size
                FROM private.session_checkpoints AS cp
                WHERE cp.session_id = $1
                """,
                session_id,
            )
            return {key: int(value) for key, value in dict(row).items()}

    sizes = _run(scenario())
    assert sizes["row_size"] < MAX_CHECKPOINT_ROW_BYTES, sizes
    # MAIN storage keeps all four values inside the tuple: nothing was moved to the
    # TOAST relation, so each state column holds its full value.
    assert sizes["toast_size"] == 0, sizes
    assert sizes["sim_state_size"] > 500, sizes
    assert sizes["rng_state_size"] > 80, sizes
    assert sizes["delivery_state_size"] > 120, sizes
    assert sizes["rule_memory_size"] > 500, sizes


async def _wait_for_update_statistics(
    connection: asyncpg.Connection,
    baseline: asyncpg.Record,
    *,
    timeout: float = 15.0,
) -> asyncpg.Record:
    deadline = time.monotonic() + timeout
    last: asyncpg.Record | None = None
    while time.monotonic() < deadline:
        last = await connection.fetchrow(
            "SELECT n_tup_upd, n_tup_hot_upd FROM pg_stat_user_tables "
            "WHERE schemaname = 'private' AND relname = 'session_checkpoints'"
        )
        if last is not None and int(last["n_tup_upd"]) - int(baseline["n_tup_upd"]) >= (
            STATE_UPDATES
        ):
            return last
        await asyncio.sleep(0.05)
    raise AssertionError(
        f"checkpoint update statistics did not reach {STATE_UPDATES} updates: {last}"
    )


def test_14400_checkpoint_updates_are_hot_and_grow_the_table_less_than_one_megabyte(
    db_urls: DatabaseUrls,
) -> None:
    state = _realistic_checkpoint()
    session_id = _run(_insert_checkpoint(db_urls, state))

    async def reset_statistics() -> None:
        async with connected(db_urls.admin_dsn) as connection:
            await connection.execute(
                "SELECT pg_stat_reset_single_table_counters("
                "'private.session_checkpoints'::regclass)"
            )

    _run(reset_statistics())

    async def scenario() -> dict[str, int]:
        async with connected(db_urls.owner_dsn) as connection:
            baseline = await connection.fetchrow(
                "SELECT n_tup_upd, n_tup_hot_upd FROM pg_stat_user_tables "
                "WHERE schemaname = 'private' AND relname = 'session_checkpoints'"
            )
            before = await connection.fetchrow(
                "SELECT pg_relation_size('private.session_checkpoints') AS heap, "
                "pg_total_relation_size('private.session_checkpoints') AS total"
            )
            update = (
                "UPDATE private.session_checkpoints "
                "SET sim_ms = sim_ms + 1000, last_event_id = last_event_id + 10, "
                "sim_state = jsonb_set(sim_state, '{sim_ms}', to_jsonb(sim_ms + 1000)), "
                "rule_memory = jsonb_set(rule_memory, '{last_evaluated_sim_ms}', "
                "to_jsonb(sim_ms + 1000)) "
                "WHERE session_id = $1"
            )
            # Autocommit: after every update the previous tuple version is dead, so the
            # next update can prune it from the same page and stay HOT.
            for _ in range(STATE_UPDATES):
                await connection.execute(update, session_id)
            after = await connection.fetchrow(
                "SELECT pg_relation_size('private.session_checkpoints') AS heap, "
                "pg_total_relation_size('private.session_checkpoints') AS total"
            )
            await connection.execute("SELECT pg_stat_force_next_flush()")
            stats = await _wait_for_update_statistics(connection, baseline)
            row = await connection.fetchrow(
                "SELECT sim_ms, last_event_id, pg_column_size(cp) AS row_size "
                "FROM private.session_checkpoints AS cp WHERE session_id = $1",
                session_id,
            )
            return {
                "heap_growth": int(after["heap"]) - int(before["heap"]),
                "total_growth": int(after["total"]) - int(before["total"]),
                "updates": int(stats["n_tup_upd"]) - int(baseline["n_tup_upd"]),
                "hot_updates": int(stats["n_tup_hot_upd"]) - int(baseline["n_tup_hot_upd"]),
                "rows": int(
                    await connection.fetchval("SELECT count(*) FROM private.session_checkpoints")
                ),
                "sim_ms": int(row["sim_ms"]),
                "last_event_id": int(row["last_event_id"]),
                "row_size": int(row["row_size"]),
            }

    result = _run(scenario())
    assert result["rows"] == 1, result
    assert result["updates"] == STATE_UPDATES, result
    assert result["hot_updates"] >= result["updates"] * MIN_HOT_PERCENT / 100, result
    assert result["heap_growth"] < MAX_GROWTH_BYTES, result
    assert result["total_growth"] < MAX_GROWTH_BYTES, result
    assert result["sim_ms"] == int(state["sim_state"]["sim_ms"]) + STATE_UPDATES * 1000
    assert result["last_event_id"] == 371 + STATE_UPDATES * 10
    assert result["row_size"] < MAX_CHECKPOINT_ROW_BYTES, result
