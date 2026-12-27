"""Schema, column, key, index, trigger, function and seed assertions for the schema."""

from __future__ import annotations

import asyncio
import json

import asyncpg
import pytest

from . import support
from .support import DatabaseUrls, connected

pytestmark = pytest.mark.integration

SCHEMAS = ("private", "runner", "observed", "technician")

TABLE_NAMES = {
    "observed.vehicles",
    "observed.diagnostic_policies",
    "runner.update_sessions",
    "runner.runner_states",
    "runner.session_events",
    "runner.runner_ownership",
    "runner.comparisons",
    "runner.comparison_sessions",
    "observed.session_summaries",
    "observed.telemetry_samples",
    "observed.findings",
    "private.scenario_presets",
    "private.simulation_configs",
    "private.session_checkpoints",
    "private.state_transitions",
    "private.session_truth",
}
ALEMBIC_TABLE = "runner.alembic_version"

TYPE_NAMES = {
    "uuid": "uuid",
    "text": "text",
    "bigint": "bigint",
    "integer": "integer",
    "smallint": "smallint",
    "timestamptz": "timestamp with time zone",
    "numeric": "numeric",
    "boolean": "boolean",
    "jsonb": "jsonb",
    "varchar": "character varying",
}

# Expected columns, exact types and nullability: (type alias, nullable).
EXPECTED_COLUMNS: dict[str, dict[str, tuple[str, bool]]] = {
    "observed.vehicles": {
        "id": ("uuid", False),
        "synthetic_code": ("text", False),
        "profile": ("text", False),
        "last_confirmed_version": ("text", False),
        "created_at": ("timestamptz", False),
    },
    "observed.diagnostic_policies": {
        "hash": ("text", False),
        "version": ("text", False),
        "canonical_json": ("text", False),
        "created_at": ("timestamptz", False),
    },
    "runner.update_sessions": {
        "id": ("uuid", False),
        "vehicle_id": ("uuid", False),
        "starting_version": ("text", False),
        "target_version": ("text", False),
        "policy_hash": ("text", False),
        "engine_version": ("text", False),
        "created_at": ("timestamptz", False),
    },
    "runner.runner_states": {
        "session_id": ("uuid", False),
        "runner_state": ("text", False),
        "pause_reason": ("text", True),
        "stop_reason": ("text", True),
        "speed": ("text", False),
        "sim_ms": ("bigint", False),
        "last_event_id": ("bigint", False),
        "owner_epoch": ("bigint", False),
        "started_at": ("timestamptz", True),
        "finished_at": ("timestamptz", True),
        "last_public_id": ("bigint", False),
    },
    "runner.session_events": {
        "session_id": ("uuid", False),
        "event_id": ("bigint", False),
        "sim_ms": ("bigint", False),
        "recorded_at": ("timestamptz", False),
        "event_type": ("text", False),
        "visibility": ("text", False),
        "schema_version": ("integer", False),
        "payload": ("jsonb", False),
        "public_id": ("bigint", True),
    },
    "runner.comparisons": {
        "id": ("uuid", False),
        "idempotency_key": ("text", False),
        "request_sha256": ("text", False),
        "barrier_sim_ms": ("bigint", False),
        "created_at": ("timestamptz", False),
    },
    "runner.comparison_sessions": {
        "comparison_id": ("uuid", False),
        "position": ("smallint", False),
        "session_id": ("uuid", False),
    },
    "runner.runner_ownership": {
        "singleton": ("boolean", False),
        "epoch": ("bigint", False),
    },
    "observed.session_summaries": {
        "session_id": ("uuid", False),
        "observed_outcome": ("text", False),
        "duplicate_count": ("integer", False),
        "late_count": ("integer", False),
    },
    "observed.telemetry_samples": {
        "session_id": ("uuid", False),
        "source_sequence": ("bigint", False),
        "source_sim_ms": ("bigint", False),
        "delivered_sim_ms": ("bigint", False),
        "heartbeat": ("boolean", False),
        "terminal_report": ("boolean", False),
        "reported_stage": ("text", False),
        "retained_bytes": ("bigint", False),
        "package_size_bytes": ("bigint", False),
        "displayed_progress_pct": ("numeric", False),
        "throughput_mbps": ("numeric", False),
        "connected": ("boolean", False),
        "retries": ("integer", False),
        "latency_ms": ("bigint", True),
        "storage_available_bytes": ("bigint", False),
        "reported_version": ("text", False),
        "target_version": ("text", False),
        "failure_code": ("text", True),
    },
    "observed.findings": {
        "id": ("uuid", False),
        "session_id": ("uuid", False),
        "occurrence_id": ("text", False),
        "code": ("text", False),
        "scope": ("text", False),
        "classification": ("text", False),
        "severity": ("text", False),
        "evidence_grade": ("text", False),
        "status": ("text", False),
        "status_reason": ("text", True),
        "first_seen_sim_ms": ("bigint", False),
        "detected_sim_ms": ("bigint", False),
        "last_seen_sim_ms": ("bigint", False),
        "resolved_sim_ms": ("bigint", True),
        "resolution": ("text", True),
        "sample_refs": ("jsonb", False),
        "compared_values": ("jsonb", False),
        "threshold": ("text", False),
        "suggested_next_check": ("text", False),
        "uncertainty": ("text", False),
        "evidence_history": ("jsonb", False),
    },
    "private.scenario_presets": {
        "id": ("uuid", False),
        "slug": ("text", False),
        "version": ("integer", False),
        "title": ("text", False),
        "config": ("jsonb", False),
    },
    "private.simulation_configs": {
        "session_id": ("uuid", False),
        "scenario_preset_id": ("uuid", False),
        "seed": ("bigint", False),
        "config": ("jsonb", False),
        "config_schema_version": ("integer", False),
    },
    "private.session_checkpoints": {
        "session_id": ("uuid", False),
        "sim_ms": ("bigint", False),
        "last_event_id": ("bigint", False),
        "last_source_sequence": ("bigint", False),
        "state_schema_version": ("integer", False),
        "sim_state": ("jsonb", False),
        "rng_state": ("jsonb", False),
        "delivery_state": ("jsonb", False),
        "rule_memory": ("jsonb", False),
    },
    "private.state_transitions": {
        "session_id": ("uuid", False),
        "event_id": ("bigint", False),
        "sim_ms": ("bigint", False),
        "from_stage": ("text", False),
        "to_stage": ("text", False),
        "reason": ("text", False),
    },
    "private.session_truth": {
        "session_id": ("uuid", False),
        "internal_outcome": ("text", True),
        "failure_reason": ("text", True),
        "installed_version": ("text", False),
    },
    ALEMBIC_TABLE: {
        "version_num": ("varchar", False),
    },
}

EXPECTED_VIEWS: dict[str, list[str]] = {
    "technician.vehicles": [
        "id",
        "synthetic_code",
        "profile",
        "last_confirmed_version",
        "created_at",
    ],
    "technician.diagnostic_policies": ["hash", "version", "canonical_json", "created_at"],
    "technician.sessions": [
        "id",
        "vehicle_id",
        "starting_version",
        "target_version",
        "runner_state",
        "pause_reason",
        "speed",
        "sim_ms",
        "last_event_id",
        "observed_outcome",
        "duplicate_count",
        "late_count",
        "policy_hash",
        "engine_version",
        "created_at",
        "started_at",
        "finished_at",
        "synthetic_code",
        "vehicle_profile",
    ],
    "technician.comparison_sessions": [
        "comparison_id",
        "position",
        "session_id",
        "barrier_sim_ms",
        "created_at",
    ],
    "technician.telemetry_samples": [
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
    ],
    "technician.session_events": [
        "session_id",
        "event_id",
        "sim_ms",
        "recorded_at",
        "event_type",
        "schema_version",
        "payload",
    ],
    "technician.findings": [
        "id",
        "session_id",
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
    ],
}

EXPECTED_PRIMARY_KEYS = {
    "observed.vehicles": ["id"],
    "observed.diagnostic_policies": ["hash"],
    "runner.update_sessions": ["id"],
    "runner.runner_states": ["session_id"],
    "runner.session_events": ["session_id", "event_id"],
    "runner.runner_ownership": ["singleton"],
    "runner.comparisons": ["id"],
    "runner.comparison_sessions": ["comparison_id", "position"],
    "observed.session_summaries": ["session_id"],
    "observed.telemetry_samples": ["session_id", "source_sequence"],
    "observed.findings": ["id"],
    "private.scenario_presets": ["id"],
    "private.simulation_configs": ["session_id"],
    "private.session_checkpoints": ["session_id"],
    "private.state_transitions": ["session_id", "event_id"],
    "private.session_truth": ["session_id"],
    ALEMBIC_TABLE: ["version_num"],
}

EXPECTED_FOREIGN_KEYS = {
    ("runner.update_sessions", ("vehicle_id",), "observed.vehicles", ("id",)),
    ("runner.update_sessions", ("policy_hash",), "observed.diagnostic_policies", ("hash",)),
    ("runner.runner_states", ("session_id",), "runner.update_sessions", ("id",)),
    ("runner.session_events", ("session_id",), "runner.update_sessions", ("id",)),
    ("runner.comparison_sessions", ("comparison_id",), "runner.comparisons", ("id",)),
    (
        "runner.comparison_sessions",
        ("session_id",),
        "runner.update_sessions",
        ("id",),
    ),
    ("observed.session_summaries", ("session_id",), "runner.update_sessions", ("id",)),
    ("observed.telemetry_samples", ("session_id",), "runner.update_sessions", ("id",)),
    ("observed.findings", ("session_id",), "runner.update_sessions", ("id",)),
    ("private.simulation_configs", ("session_id",), "runner.update_sessions", ("id",)),
    (
        "private.simulation_configs",
        ("scenario_preset_id",),
        "private.scenario_presets",
        ("id",),
    ),
    ("private.session_checkpoints", ("session_id",), "runner.update_sessions", ("id",)),
    ("private.state_transitions", ("session_id",), "runner.update_sessions", ("id",)),
    ("private.session_truth", ("session_id",), "runner.update_sessions", ("id",)),
}

# Exact definitions, including the partial predicate and both sort directions.
EXPECTED_INDEXES = {
    "observed.diagnostic_policies_pkey": (
        "CREATE UNIQUE INDEX diagnostic_policies_pkey ON observed.diagnostic_policies "
        "USING btree (hash)"
    ),
    "observed.findings_pkey": (
        "CREATE UNIQUE INDEX findings_pkey ON observed.findings USING btree (id)"
    ),
    "observed.findings_session_occurrence_key": (
        "CREATE UNIQUE INDEX findings_session_occurrence_key ON observed.findings "
        "USING btree (session_id, occurrence_id)"
    ),
    "observed.uq_findings_active_code_scope": (
        "CREATE UNIQUE INDEX uq_findings_active_code_scope ON observed.findings "
        "USING btree (session_id, code, scope) "
        "WHERE (status = ANY (ARRAY['OPEN'::text, 'SUSPENDED'::text]))"
    ),
    "observed.session_summaries_pkey": (
        "CREATE UNIQUE INDEX session_summaries_pkey ON observed.session_summaries "
        "USING btree (session_id)"
    ),
    "observed.ix_telemetry_samples_session_source_sim_ms": (
        "CREATE INDEX ix_telemetry_samples_session_source_sim_ms ON "
        "observed.telemetry_samples USING btree (session_id, source_sim_ms)"
    ),
    "observed.telemetry_samples_pkey": (
        "CREATE UNIQUE INDEX telemetry_samples_pkey ON observed.telemetry_samples "
        "USING btree (session_id, source_sequence)"
    ),
    "observed.vehicles_pkey": (
        "CREATE UNIQUE INDEX vehicles_pkey ON observed.vehicles USING btree (id)"
    ),
    "observed.vehicles_synthetic_code_key": (
        "CREATE UNIQUE INDEX vehicles_synthetic_code_key ON observed.vehicles "
        "USING btree (synthetic_code)"
    ),
    "private.scenario_presets_pkey": (
        "CREATE UNIQUE INDEX scenario_presets_pkey ON private.scenario_presets USING btree (id)"
    ),
    "private.scenario_presets_slug_version_key": (
        "CREATE UNIQUE INDEX scenario_presets_slug_version_key ON private.scenario_presets "
        "USING btree (slug, version)"
    ),
    "private.session_checkpoints_pkey": (
        "CREATE UNIQUE INDEX session_checkpoints_pkey ON private.session_checkpoints "
        "USING btree (session_id)"
    ),
    "private.session_truth_pkey": (
        "CREATE UNIQUE INDEX session_truth_pkey ON private.session_truth USING btree (session_id)"
    ),
    "private.simulation_configs_pkey": (
        "CREATE UNIQUE INDEX simulation_configs_pkey ON private.simulation_configs "
        "USING btree (session_id)"
    ),
    "private.state_transitions_pkey": (
        "CREATE UNIQUE INDEX state_transitions_pkey ON private.state_transitions "
        "USING btree (session_id, event_id)"
    ),
    "runner.alembic_version_pkc": (
        "CREATE UNIQUE INDEX alembic_version_pkc ON runner.alembic_version "
        "USING btree (version_num)"
    ),
    "runner.runner_states_pkey": (
        "CREATE UNIQUE INDEX runner_states_pkey ON runner.runner_states USING btree (session_id)"
    ),
    "runner.runner_ownership_pkey": (
        "CREATE UNIQUE INDEX runner_ownership_pkey ON runner.runner_ownership "
        "USING btree (singleton)"
    ),
    "runner.comparisons_pkey": (
        "CREATE UNIQUE INDEX comparisons_pkey ON runner.comparisons USING btree (id)"
    ),
    "runner.comparisons_idempotency_key_key": (
        "CREATE UNIQUE INDEX comparisons_idempotency_key_key ON runner.comparisons "
        "USING btree (idempotency_key)"
    ),
    "runner.comparison_sessions_pkey": (
        "CREATE UNIQUE INDEX comparison_sessions_pkey ON runner.comparison_sessions "
        'USING btree (comparison_id, "position")'
    ),
    "runner.comparison_sessions_session_id_key": (
        "CREATE UNIQUE INDEX comparison_sessions_session_id_key ON "
        "runner.comparison_sessions USING btree (session_id)"
    ),
    "runner.session_events_pkey": (
        "CREATE UNIQUE INDEX session_events_pkey ON runner.session_events "
        "USING btree (session_id, event_id)"
    ),
    "runner.uq_session_events_public": (
        "CREATE UNIQUE INDEX uq_session_events_public ON runner.session_events "
        "USING btree (session_id, public_id) WHERE (public_id IS NOT NULL)"
    ),
    "runner.ix_session_events_assessment": (
        "CREATE INDEX ix_session_events_assessment ON runner.session_events "
        "USING btree (session_id, public_id DESC) "
        "WHERE (event_type = 'ASSESSMENT_CHANGED'::text)"
    ),
    "runner.ix_update_sessions_created_at_id": (
        "CREATE INDEX ix_update_sessions_created_at_id ON runner.update_sessions "
        "USING btree (created_at DESC, id DESC)"
    ),
    "runner.update_sessions_pkey": (
        "CREATE UNIQUE INDEX update_sessions_pkey ON runner.update_sessions USING btree (id)"
    ),
}

# The four checkpoint state columns and the three finding collections are stored in the
# row (MAIN), so an update keeps the JSONB value on its page. Every other JSONB column
# keeps the type default (EXTENDED).
EXPECTED_JSONB_STORAGE = {
    ("runner.session_events", "payload"): "x",
    ("observed.findings", "sample_refs"): "m",
    ("observed.findings", "compared_values"): "m",
    ("observed.findings", "evidence_history"): "m",
    ("private.scenario_presets", "config"): "x",
    ("private.simulation_configs", "config"): "x",
    ("private.session_checkpoints", "sim_state"): "m",
    ("private.session_checkpoints", "rng_state"): "m",
    ("private.session_checkpoints", "delivery_state"): "m",
    ("private.session_checkpoints", "rule_memory"): "m",
}


def _run(coroutine):
    return asyncio.run(coroutine)


def test_tables_views_and_alembic_version_are_exactly_the_named_objects(
    db_urls: DatabaseUrls,
) -> None:
    async def scenario() -> list[dict[str, object]]:
        async with connected(db_urls.admin_dsn) as connection:
            rows = await connection.fetch(
                """
                SELECT n.nspname || '.' || c.relname AS name, c.relkind::text AS kind
                FROM pg_class AS c
                JOIN pg_namespace AS n ON n.oid = c.relnamespace
                WHERE n.nspname = ANY($1::text[])
                  AND c.relkind IN ('r', 'v', 'm', 'p', 'f')
                ORDER BY 1
                """,
                list(SCHEMAS),
            )
            return [dict(row) for row in rows]

    relations = _run(scenario())
    tables = {row["name"] for row in relations if row["kind"] == "r"}
    views = [row["name"] for row in relations if row["kind"] == "v"]
    others = [row["name"] for row in relations if row["kind"] not in {"r", "v"}]

    assert tables == TABLE_NAMES | {ALEMBIC_TABLE}, sorted(tables)
    assert sorted(views) == sorted(EXPECTED_VIEWS), sorted(views)
    assert not others, others
    assert not {name for name in tables if name.startswith("technician.")}, "views only"
    assert not [name for name in views if not name.startswith("technician.")], views


def test_table_columns_types_and_nullability_match_the_specification(
    db_urls: DatabaseUrls,
) -> None:
    async def scenario() -> list[dict[str, object]]:
        async with connected(db_urls.admin_dsn) as connection:
            return [
                dict(row)
                for row in await connection.fetch(
                    """
                    SELECT c.table_schema || '.' || c.table_name AS table_name,
                           c.column_name, c.data_type, c.is_nullable, c.column_default
                    FROM information_schema.columns AS c
                    JOIN pg_class AS pc ON pc.relname = c.table_name
                    JOIN pg_namespace AS pn
                      ON pn.oid = pc.relnamespace AND pn.nspname = c.table_schema
                    WHERE c.table_schema = ANY($1::text[]) AND pc.relkind = 'r'
                    ORDER BY 1, c.ordinal_position
                    """,
                    list(SCHEMAS),
                )
            ]

    rows = _run(scenario())
    actual: dict[str, dict[str, dict[str, object]]] = {}
    for row in rows:
        actual.setdefault(str(row["table_name"]), {})[str(row["column_name"])] = row

    assert set(actual) == set(EXPECTED_COLUMNS), sorted(actual)
    problems: list[str] = []
    for table_name, expected_columns in EXPECTED_COLUMNS.items():
        present = actual[table_name]
        for column_name, (type_alias, nullable) in expected_columns.items():
            if column_name not in present:
                problems.append(f"{table_name}.{column_name} is missing")
                continue
            column = present[column_name]
            expected_type = TYPE_NAMES[type_alias]
            if column["data_type"] != expected_type:
                problems.append(
                    f"{table_name}.{column_name}: {column['data_type']} != {expected_type}"
                )
            expected_nullable = "YES" if nullable else "NO"
            if column["is_nullable"] != expected_nullable:
                problems.append(f"{table_name}.{column_name}: nullable={column['is_nullable']}")
        for column_name, column in present.items():
            if column_name in expected_columns:
                continue
            # A supplementary column must always be safe for an existing INSERT: it needs
            # a default or must allow NULL.
            if column["is_nullable"] == "NO" and column["column_default"] is None:
                problems.append(
                    f"{table_name}.{column_name}: extra NOT NULL column without default"
                )
    assert not problems, "\n".join(problems)


def test_time_sequence_byte_and_counter_columns_use_bigint_and_timestamptz(
    db_urls: DatabaseUrls,
) -> None:
    async def scenario() -> list[dict[str, object]]:
        async with connected(db_urls.admin_dsn) as connection:
            return [
                dict(row)
                for row in await connection.fetch(
                    """
                    SELECT c.table_schema || '.' || c.table_name AS table_name,
                           c.column_name, c.data_type
                    FROM information_schema.columns AS c
                    JOIN pg_class AS pc ON pc.relname = c.table_name
                    JOIN pg_namespace AS pn
                      ON pn.oid = pc.relnamespace AND pn.nspname = c.table_schema
                    WHERE c.table_schema = ANY($1::text[]) AND pc.relkind IN ('r', 'v')
                    """,
                    list(SCHEMAS),
                )
            ]

    rows = _run(scenario())
    counters = [
        row
        for row in rows
        if str(row["column_name"]).endswith(("_ms", "_sequence", "_bytes"))
        or row["column_name"] in {"seed", "owner_epoch"}
    ]
    assert counters, "expected bigint columns were not found"
    wrong_counters = [
        f"{row['table_name']}.{row['column_name']}={row['data_type']}"
        for row in counters
        if row["data_type"] != "bigint"
    ]
    assert not wrong_counters, wrong_counters

    timestamps = [row for row in rows if str(row["column_name"]).endswith("_at")]
    assert timestamps
    wrong_times = [
        f"{row['table_name']}.{row['column_name']}={row['data_type']}"
        for row in timestamps
        if row["data_type"] != "timestamp with time zone"
    ]
    assert not wrong_times, wrong_times

    exact_decimals = [
        row for row in rows if row["column_name"] in {"displayed_progress_pct", "throughput_mbps"}
    ]
    assert len(exact_decimals) == 4  # table and view for both columns
    wrong_decimals = [
        f"{row['table_name']}.{row['column_name']}={row['data_type']}"
        for row in exact_decimals
        if row["data_type"] != "numeric"
    ]
    assert not wrong_decimals, wrong_decimals

    json_columns = [
        row
        for row in rows
        if row["column_name"]
        in {
            "payload",
            "config",
            "sample_refs",
            "compared_values",
            "evidence_history",
            "rule_memory",
            "sim_state",
            "rng_state",
            "delivery_state",
        }
    ]
    assert json_columns
    wrong_json = [
        f"{row['table_name']}.{row['column_name']}={row['data_type']}"
        for row in json_columns
        if row["data_type"] != "jsonb"
    ]
    assert not wrong_json, wrong_json


def test_primary_keys_are_the_named_uuid_or_composite_keys(db_urls: DatabaseUrls) -> None:
    async def scenario() -> dict[str, list[str]]:
        async with connected(db_urls.admin_dsn) as connection:
            rows = await connection.fetch(
                """
                SELECT c.conrelid::regclass::text AS relation_name,
                       array_agg(a.attname ORDER BY k.ord) AS columns
                FROM pg_constraint AS c
                CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS k(attnum, ord)
                JOIN pg_attribute AS a
                  ON a.attrelid = c.conrelid AND a.attnum = k.attnum
                WHERE c.contype = 'p' AND c.connamespace = ANY($1::regnamespace[])
                GROUP BY c.conrelid
                """,
                list(SCHEMAS),
            )
            return {row["relation_name"]: list(row["columns"]) for row in rows}

    actual = _run(scenario())
    assert actual == EXPECTED_PRIMARY_KEYS, actual


def test_foreign_keys_target_the_parent_keys_with_no_action(db_urls: DatabaseUrls) -> None:
    async def scenario() -> list[dict[str, object]]:
        async with connected(db_urls.admin_dsn) as connection:
            return [
                dict(row)
                for row in await connection.fetch(
                    """
                    SELECT c.conrelid::regclass::text AS child,
                           array_agg(a.attname ORDER BY k.ord) AS child_columns,
                           c.confrelid::regclass::text AS parent,
                           array_agg(af.attname ORDER BY k.ord) AS parent_columns,
                           c.confdeltype::text AS on_delete,
                           c.confupdtype::text AS on_update
                    FROM pg_constraint AS c
                    CROSS JOIN LATERAL unnest(c.conkey, c.confkey)
                      WITH ORDINALITY AS k(child_attnum, parent_attnum, ord)
                    JOIN pg_attribute AS a
                      ON a.attrelid = c.conrelid AND a.attnum = k.child_attnum
                    JOIN pg_attribute AS af
                      ON af.attrelid = c.confrelid AND af.attnum = k.parent_attnum
                    WHERE c.contype = 'f' AND c.connamespace = ANY($1::regnamespace[])
                    GROUP BY c.oid, c.conrelid, c.confrelid, c.confdeltype, c.confupdtype
                    """,
                    list(SCHEMAS),
                )
            ]

    rows = _run(scenario())
    found = {
        (
            row["child"],
            tuple(row["child_columns"]),
            row["parent"],
            tuple(row["parent_columns"]),
        )
        for row in rows
    }
    assert found == EXPECTED_FOREIGN_KEYS, sorted(found ^ EXPECTED_FOREIGN_KEYS)
    bad_actions = [
        (row["child"], row["on_delete"], row["on_update"])
        for row in rows
        if row["on_delete"] != "a" or row["on_update"] != "a"
    ]
    assert not bad_actions, bad_actions


def test_indexes_are_exactly_the_expected_definitions(db_urls: DatabaseUrls) -> None:
    async def scenario() -> dict[str, str]:
        async with connected(db_urls.admin_dsn) as connection:
            rows = await connection.fetch(
                """
                SELECT schemaname || '.' || indexname AS name, indexdef
                FROM pg_indexes
                WHERE schemaname = ANY($1::text[])
                """,
                list(SCHEMAS),
            )
            return {row["name"]: row["indexdef"] for row in rows}

    actual = _run(scenario())
    assert actual == EXPECTED_INDEXES, {
        "missing": sorted(set(EXPECTED_INDEXES) - set(actual)),
        "extra": sorted(set(actual) - set(EXPECTED_INDEXES)),
        "changed": sorted(
            name
            for name in set(actual) & set(EXPECTED_INDEXES)
            if actual[name] != EXPECTED_INDEXES[name]
        ),
    }

    checkpoint_indexes = sorted(
        name for name in actual if ".session_checkpoints_" in name or "checkpoint" in name
    )
    assert checkpoint_indexes == ["private.session_checkpoints_pkey"], checkpoint_indexes
    ownership_indexes = sorted(name for name in actual if "runner_ownership" in name)
    assert ownership_indexes == ["runner.runner_ownership_pkey"], ownership_indexes


def test_runner_ownership_has_exactly_one_row_with_a_non_negative_epoch(
    db_urls: DatabaseUrls,
) -> None:
    async def scenario() -> dict[str, object]:
        async with connected(db_urls.admin_dsn) as connection:
            row = await connection.fetchrow(
                """
                SELECT count(*)::integer AS row_count,
                       bool_and(singleton) AS singleton,
                       min(epoch) AS epoch
                FROM runner.runner_ownership
                """
            )
            return dict(row)

    state = _run(scenario())
    assert state["row_count"] == 1, state
    assert state["singleton"] is True, state
    # The epoch the migration inserted is 0; a running backend raises it when it takes
    # ownership, and the reset between tests deliberately leaves it alone.
    assert state["epoch"] >= 0, state


def test_runner_ownership_defaults_to_epoch_zero_and_refuses_a_second_row(
    db_urls: DatabaseUrls,
) -> None:
    async def refused(connection: asyncpg.Connection, sql: str) -> str | None:
        transaction = connection.transaction()
        await transaction.start()
        try:
            await connection.execute(sql)
            return None
        except asyncpg.PostgresError as exc:
            return type(exc).__name__
        finally:
            await transaction.rollback()

    async def scenario() -> dict[str, object]:
        async with connected(db_urls.owner_dsn) as connection:
            results: dict[str, object] = {
                "second_true_row": await refused(
                    connection,
                    "INSERT INTO runner.runner_ownership (singleton, epoch) VALUES (true, 0)",
                ),
                "false_singleton": await refused(
                    connection,
                    "INSERT INTO runner.runner_ownership (singleton, epoch) VALUES (false, 0)",
                ),
                "negative_epoch": await refused(
                    connection, "UPDATE runner.runner_ownership SET epoch = -1"
                ),
                "false_current_row": await refused(
                    connection, "UPDATE runner.runner_ownership SET singleton = false"
                ),
            }
            # A row inserted with its defaults is (true, 0). The whole transaction is
            # rolled back, so the surviving ownership row is exactly as it was.
            transaction = connection.transaction()
            await transaction.start()
            try:
                await connection.execute("DELETE FROM runner.runner_ownership")
                row = await connection.fetchrow(
                    "INSERT INTO runner.runner_ownership DEFAULT VALUES RETURNING singleton, epoch"
                )
                results["defaults"] = {"singleton": row["singleton"], "epoch": row["epoch"]}
            finally:
                await transaction.rollback()
            return results

    results = _run(scenario())
    assert results["defaults"] == {"singleton": True, "epoch": 0}, results
    assert results["second_true_row"] == "UniqueViolationError", results
    assert results["false_singleton"] == "CheckViolationError", results
    assert results["negative_epoch"] == "CheckViolationError", results
    assert results["false_current_row"] == "CheckViolationError", results


def test_checkpoint_and_finding_jsonb_columns_use_main_storage(db_urls: DatabaseUrls) -> None:
    async def scenario() -> dict[tuple[str, str], str]:
        async with connected(db_urls.admin_dsn) as connection:
            rows = await connection.fetch(
                """
                SELECT n.nspname || '.' || c.relname AS table_name,
                       a.attname,
                       a.attstorage::text AS storage
                FROM pg_attribute AS a
                JOIN pg_class AS c ON c.oid = a.attrelid
                JOIN pg_namespace AS n ON n.oid = c.relnamespace
                WHERE n.nspname = ANY($1::text[])
                  AND c.relkind = 'r'
                  AND a.attnum > 0
                  AND NOT a.attisdropped
                  AND a.atttypid = 'jsonb'::regtype
                ORDER BY 1, 2
                """,
                list(SCHEMAS),
            )
            return {(row["table_name"], row["attname"]): row["storage"] for row in rows}

    actual = _run(scenario())
    assert actual == EXPECTED_JSONB_STORAGE, {
        "missing": sorted(set(EXPECTED_JSONB_STORAGE) - set(actual)),
        "extra": sorted(set(actual) - set(EXPECTED_JSONB_STORAGE)),
        "changed": {
            key: (actual[key], EXPECTED_JSONB_STORAGE[key])
            for key in set(actual) & set(EXPECTED_JSONB_STORAGE)
            if actual[key] != EXPECTED_JSONB_STORAGE[key]
        },
    }


def test_checkpoint_and_finding_tables_use_fillfactor_25(db_urls: DatabaseUrls) -> None:
    async def scenario() -> dict[str, list[str]]:
        async with connected(db_urls.admin_dsn) as connection:
            rows = await connection.fetch(
                """
                SELECT n.nspname || '.' || c.relname AS table_name, c.reloptions
                FROM pg_class AS c
                JOIN pg_namespace AS n ON n.oid = c.relnamespace
                WHERE (n.nspname = 'private' AND c.relname = 'session_checkpoints')
                   OR (n.nspname = 'observed' AND c.relname = 'findings')
                """
            )
            return {row["table_name"]: list(row["reloptions"] or []) for row in rows}

    actual = _run(scenario())
    assert actual == {
        "private.session_checkpoints": ["fillfactor=25"],
        "observed.findings": ["fillfactor=25"],
    }, actual


def test_views_expose_exactly_their_explicit_columns_in_order(db_urls: DatabaseUrls) -> None:
    async def scenario() -> dict[str, list[str]]:
        async with connected(db_urls.admin_dsn) as connection:
            rows = await connection.fetch(
                """
                SELECT table_schema || '.' || table_name AS view_name,
                       array_agg(column_name ORDER BY ordinal_position) AS columns
                FROM information_schema.columns
                WHERE table_schema = 'technician'
                GROUP BY table_schema, table_name
                """
            )
            return {row["view_name"]: list(row["columns"]) for row in rows}

    actual = _run(scenario())
    assert actual == EXPECTED_VIEWS, actual


def test_seeded_policy_presets_and_vehicle_match_the_core_configuration(
    db_urls: DatabaseUrls,
) -> None:
    from ota_sim.diagnostics.policy import seed_policies
    from ota_sim.simulation.scenarios import (
        ALL_CORE_CASE_VARIANTS,
        core_case_label,
        core_config,
    )

    policies = seed_policies()

    async def scenario() -> dict[str, object]:
        async with connected(db_urls.owner_dsn) as connection:
            return {
                "policies": [
                    dict(row)
                    for row in await connection.fetch(
                        "SELECT hash, version, canonical_json FROM observed.diagnostic_policies"
                    )
                ],
                "presets": [
                    dict(row)
                    for row in await connection.fetch(
                        "SELECT slug, version, title, config FROM private.scenario_presets"
                    )
                ],
                "vehicles": [
                    dict(row)
                    for row in await connection.fetch(
                        "SELECT synthetic_code, profile, last_confirmed_version "
                        "FROM observed.vehicles"
                    )
                ],
            }

    state = _run(scenario())
    assert state["policies"] == [
        {
            "hash": policy.policy_hash,
            "version": policy.version,
            "canonical_json": policy.canonical_json(),
        }
        for policy in policies
    ], state["policies"]

    presets = {row["slug"]: row for row in state["presets"]}
    assert set(presets) == set(ALL_CORE_CASE_VARIANTS), sorted(presets)
    for slug in ALL_CORE_CASE_VARIANTS:
        row = presets[slug]
        expected_config = json.loads(core_config(slug).model_dump_json())
        assert row["version"] == 1, (slug, row["version"])
        assert row["title"] == core_case_label(slug), (slug, row["title"])
        assert json.loads(row["config"]) == expected_config, slug

    assert state["vehicles"] == [
        {
            "synthetic_code": "SYN-VEH-001",
            "profile": "synthetic-sedan-lr-v1",
            "last_confirmed_version": "SYN-1.4.0",
        }
    ], state["vehicles"]


def test_alembic_version_is_in_runner_at_the_single_script_head(db_urls: DatabaseUrls) -> None:
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config(str(support.REPO_ROOT / "alembic.ini"))
    heads = ScriptDirectory.from_config(config).get_heads()
    assert len(heads) == 1 and heads[0] == "0005_comparisons", heads

    async def scenario() -> list[str]:
        async with connected(db_urls.admin_dsn) as connection:
            return [
                row["version_num"]
                for row in await connection.fetch("SELECT * FROM runner.alembic_version")
            ]

    assert _run(scenario()) == heads


EXPECTED_TRIGGERS = {
    "session_events_public_id on runner.session_events",
}
EXPECTED_FUNCTIONS = {
    "runner.assign_public_id",
    "runner.is_public_event",
    "runner.public_payload",
}


def test_user_triggers_and_functions_are_exactly_the_public_numbering_helpers(
    db_urls: DatabaseUrls,
) -> None:
    async def scenario() -> tuple[list[str], list[str], list[str]]:
        async with connected(db_urls.admin_dsn) as connection:
            triggers = await connection.fetch(
                """
                SELECT tgname || ' on ' || tgrelid::regclass::text AS trigger_name
                FROM pg_trigger
                WHERE NOT tgisinternal
                """
            )
            functions = await connection.fetch(
                """
                SELECT n.nspname || '.' || p.proname AS function_name
                FROM pg_proc AS p
                JOIN pg_namespace AS n ON n.oid = p.pronamespace
                WHERE n.nspname = ANY($1::text[])
                """,
                [*SCHEMAS, "public"],
            )
            definer_functions = await connection.fetch(
                """
                SELECT n.nspname || '.' || p.proname AS function_name
                FROM pg_proc AS p
                JOIN pg_namespace AS n ON n.oid = p.pronamespace
                WHERE p.prosecdef
                  AND n.nspname = ANY($1::text[])
                """,
                [*SCHEMAS, "public"],
            )
            return (
                [row["trigger_name"] for row in triggers],
                [row["function_name"] for row in functions],
                [row["function_name"] for row in definer_functions],
            )

    triggers, functions, definer_functions = _run(scenario())
    assert set(triggers) == EXPECTED_TRIGGERS, triggers
    assert set(functions) == EXPECTED_FUNCTIONS, functions
    assert not definer_functions, definer_functions
