"""Exact PostgreSQL role privileges, ownership, PUBLIC and view-access boundaries."""

from __future__ import annotations

import asyncio

import asyncpg
import pytest

from .support import DatabaseUrls, connected

pytestmark = pytest.mark.integration

SCHEMAS = ("private", "runner", "observed", "technician")
ALL_TABLES = {
    "observed.vehicles",
    "observed.diagnostic_policies",
    "runner.update_sessions",
    "runner.runner_states",
    "runner.session_events",
    "observed.session_summaries",
    "observed.telemetry_samples",
    "observed.findings",
    "private.scenario_presets",
    "private.simulation_configs",
    "private.session_checkpoints",
    "private.state_transitions",
    "private.session_truth",
    "runner.runner_ownership",
    "runner.comparisons",
    "runner.comparison_sessions",
}
ALEMBIC_TABLE = "runner.alembic_version"
ALL_RELATIONS = ALL_TABLES | {ALEMBIC_TABLE}
VIEWS = {
    "technician.vehicles",
    "technician.diagnostic_policies",
    "technician.sessions",
    "technician.telemetry_samples",
    "technician.session_events",
    "technician.findings",
    "technician.comparison_sessions",
}
APP_INSERT_TABLES = ALL_TABLES - {
    "observed.diagnostic_policies",
    "private.scenario_presets",
    "runner.runner_ownership",
}
APP_UPDATE_TABLES = {
    "observed.vehicles",
    "observed.findings",
    "observed.session_summaries",
    "runner.runner_states",
    "runner.runner_ownership",
    "private.session_checkpoints",
    "private.session_truth",
}
APP_ROLE = "ota_app"
TECHNICIAN_ROLE = "ota_technician"
OWNER_ROLE = "ota_owner"
ROLES = (OWNER_ROLE, APP_ROLE, TECHNICIAN_ROLE)
PRIVILEGES = ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")


def _run(coroutine):
    return asyncio.run(coroutine)


async def _relations(connection: asyncpg.Connection) -> list[dict[str, object]]:
    rows = await connection.fetch(
        """
        SELECT n.nspname || '.' || c.relname AS name, c.relkind::text AS kind, c.oid
        FROM pg_class AS c
        JOIN pg_namespace AS n ON n.oid = c.relnamespace
        WHERE n.nspname = ANY($1::text[]) AND c.relkind IN ('r', 'v')
        ORDER BY 1
        """,
        list(SCHEMAS),
    )
    return [dict(row) for row in rows]


async def _rights(
    connection: asyncpg.Connection,
    role: str,
    relations: list[dict[str, object]],
) -> dict[str, set[str]]:
    """Table and column privileges of one role, including column-level grants."""

    found: dict[str, set[str]] = {}
    for relation in relations:
        granted: set[str] = set()
        for privilege in PRIVILEGES:
            table_ok = await connection.fetchval(
                "SELECT has_table_privilege($1, $2::oid, $3)",
                role,
                relation["oid"],
                privilege,
            )
            column_ok = False
            if privilege in {"SELECT", "INSERT", "UPDATE"}:
                column_ok = await connection.fetchval(
                    "SELECT has_any_column_privilege($1, $2::oid, $3)",
                    role,
                    relation["oid"],
                    privilege,
                )
            if table_ok or column_ok:
                granted.add(privilege)
        if granted:
            found[str(relation["name"])] = granted
    return found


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


def test_application_role_has_exact_relation_privileges(db_urls: DatabaseUrls) -> None:
    async def scenario() -> tuple[dict[str, set[str]], dict[str, set[str]]]:
        async with connected(db_urls.admin_dsn) as connection:
            relations = await _relations(connection)
            assert {row["name"] for row in relations} == ALL_RELATIONS | VIEWS
            actual = await _rights(connection, APP_ROLE, relations)
        expected = {
            table: {"SELECT"}
            | ({"INSERT"} if table in APP_INSERT_TABLES else set())
            | ({"UPDATE"} if table in APP_UPDATE_TABLES else set())
            for table in ALL_RELATIONS
        }
        expected.update({view: {"SELECT"} for view in VIEWS})
        return actual, expected

    actual, expected = _run(scenario())
    assert actual == expected, {
        "missing": sorted(set(expected) - set(actual)),
        "extra": sorted(set(actual) - set(expected)),
        "changed": {
            name: sorted(actual[name] ^ expected[name])
            for name in set(actual) & set(expected)
            if actual[name] != expected[name]
        },
    }
    assert {name for name, rights in actual.items() if "UPDATE" in rights} == (APP_UPDATE_TABLES)
    assert {name for name, rights in actual.items() if "INSERT" in rights} == (APP_INSERT_TABLES)
    assert not any(
        rights & {"DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"} for rights in actual.values()
    )


def test_technician_role_has_only_select_on_the_seven_views(db_urls: DatabaseUrls) -> None:
    async def scenario() -> dict[str, set[str]]:
        async with connected(db_urls.admin_dsn) as connection:
            relations = await _relations(connection)
            return await _rights(connection, TECHNICIAN_ROLE, relations)

    actual = _run(scenario())
    assert actual == {view: {"SELECT"} for view in VIEWS}, actual


def test_schema_usage_and_create_boundaries(db_urls: DatabaseUrls) -> None:
    async def scenario() -> dict[str, object]:
        async with connected(db_urls.admin_dsn) as connection:
            schemas = [
                row["nspname"]
                for row in await connection.fetch(
                    """
                    SELECT nspname FROM pg_namespace
                    WHERE nspname !~ '^pg_' AND nspname <> 'information_schema'
                    ORDER BY 1
                    """
                )
            ]
            result: dict[str, object] = {"schemas": schemas}
            for role in ROLES:
                result[role] = {
                    "usage": [
                        schema
                        for schema in schemas
                        if await connection.fetchval(
                            "SELECT has_schema_privilege($1, $2, 'USAGE')", role, schema
                        )
                    ],
                    "create": [
                        schema
                        for schema in schemas
                        if await connection.fetchval(
                            "SELECT has_schema_privilege($1, $2, 'CREATE')", role, schema
                        )
                    ],
                }
            return result

    result = _run(scenario())
    assert set(result["schemas"]) == {"public", "private", "runner", "observed", "technician"}

    app = result[APP_ROLE]
    tech = result[TECHNICIAN_ROLE]
    owner = result[OWNER_ROLE]
    assert app["usage"] == ["observed", "private", "runner", "technician"], app["usage"]
    assert app["create"] == [], app["create"]
    assert tech["usage"] == ["technician"], tech["usage"]
    assert tech["create"] == [], tech["create"]

    owned_schemas = ["observed", "private", "runner", "technician"]
    assert set(owned_schemas) <= set(owner["usage"]), owner["usage"]
    assert set(owned_schemas) <= set(owner["create"]), owner["create"]


def test_database_ownership_and_role_attributes(db_urls: DatabaseUrls) -> None:
    async def scenario() -> dict[str, object]:
        async with connected(db_urls.admin_dsn) as connection:
            database = dict(
                await connection.fetchrow(
                    """
                    SELECT current_database() AS name,
                           pg_get_userbyid(datdba) AS owner
                    FROM pg_database
                    WHERE datname = current_database()
                    """
                )
            )
            roles = [
                dict(row)
                for row in await connection.fetch(
                    """
                    SELECT rolname, rolsuper, rolcreaterole, rolcreatedb, rolbypassrls,
                           (SELECT count(*) FROM pg_auth_members AS m WHERE m.member = r.oid)
                               AS member_of,
                           (SELECT count(*) FROM pg_auth_members AS m WHERE m.roleid = r.oid)
                               AS has_members
                    FROM pg_roles AS r
                    WHERE rolname LIKE 'ota\\_%'
                    ORDER BY rolname
                    """
                )
            ]
            db_privileges = {
                role: {
                    privilege: await connection.fetchval(
                        "SELECT has_database_privilege($1, current_database(), $2)",
                        role,
                        privilege,
                    )
                    for privilege in ("CONNECT", "CREATE", "TEMP")
                }
                for role in ROLES
            }
            schema_owners = {
                row["nspname"]: row["owner"]
                for row in await connection.fetch(
                    """
                    SELECT nspname, pg_get_userbyid(nspowner) AS owner
                    FROM pg_namespace WHERE nspname = ANY($1::text[])
                    """,
                    list(SCHEMAS),
                )
            }
            relation_owners = {
                row["name"]: row["owner"]
                for row in await connection.fetch(
                    """
                    SELECT n.nspname || '.' || c.relname AS name,
                           pg_get_userbyid(c.relowner) AS owner
                    FROM pg_class AS c
                    JOIN pg_namespace AS n ON n.oid = c.relnamespace
                    WHERE n.nspname = ANY($1::text[]) AND c.relkind IN ('r', 'v')
                    """,
                    list(SCHEMAS),
                )
            }
            return {
                "database": database,
                "roles": roles,
                "db_privileges": db_privileges,
                "schema_owners": schema_owners,
                "relation_owners": relation_owners,
            }

    state = _run(scenario())
    assert state["database"] == {"name": db_urls.database, "owner": OWNER_ROLE}

    roles = {row["rolname"]: row for row in state["roles"]}
    assert set(roles) == set(ROLES), sorted(roles)
    for role, row in roles.items():
        assert not row["rolsuper"], role
        assert not row["rolcreatedb"], role
        assert not row["rolcreaterole"], role
        assert not row["rolbypassrls"], role
        assert row["member_of"] == 0, (role, row["member_of"])
        assert row["has_members"] == 0, (role, row["has_members"])

    app_db = state["db_privileges"][APP_ROLE]
    tech_db = state["db_privileges"][TECHNICIAN_ROLE]
    assert app_db == {"CONNECT": True, "CREATE": False, "TEMP": False}, app_db
    assert tech_db == {"CONNECT": True, "CREATE": False, "TEMP": False}, tech_db
    assert state["db_privileges"][OWNER_ROLE]["CONNECT"] is True

    assert set(state["schema_owners"]) == set(SCHEMAS)
    assert set(state["schema_owners"].values()) == {OWNER_ROLE}, state["schema_owners"]
    assert set(state["relation_owners"]) == ALL_RELATIONS | VIEWS
    assert set(state["relation_owners"].values()) == {OWNER_ROLE}, state["relation_owners"]


def test_public_and_no_other_role_has_privilege_on_database_or_schemas(
    db_urls: DatabaseUrls,
) -> None:
    async def scenario() -> list[list[object]]:
        async with connected(db_urls.admin_dsn) as connection:
            return [
                list(row)
                for row in await connection.fetch(
                    """
                    SELECT 'schema' AS kind, n.nspname AS object_name
                    FROM pg_namespace AS n
                    CROSS JOIN LATERAL aclexplode(n.nspacl) AS a
                    WHERE n.nspname = ANY($1::text[]) AND a.grantee = 0
                    UNION ALL
                    SELECT 'relation', c.oid::regclass::text
                    FROM pg_class AS c
                    JOIN pg_namespace AS n ON n.oid = c.relnamespace
                    CROSS JOIN LATERAL aclexplode(c.relacl) AS a
                    WHERE n.nspname = ANY($1::text[]) AND c.relkind IN ('r', 'v')
                      AND c.relacl IS NOT NULL AND a.grantee = 0
                    UNION ALL
                    SELECT 'column', c.oid::regclass::text || '.' || att.attname
                    FROM pg_attribute AS att
                    JOIN pg_class AS c ON c.oid = att.attrelid
                    JOIN pg_namespace AS n ON n.oid = c.relnamespace
                    CROSS JOIN LATERAL aclexplode(att.attacl) AS a
                    WHERE n.nspname = ANY($1::text[]) AND att.attnum > 0
                      AND NOT att.attisdropped AND att.attacl IS NOT NULL AND a.grantee = 0
                    UNION ALL
                    SELECT 'database', d.datname
                    FROM pg_database AS d
                    CROSS JOIN LATERAL aclexplode(d.datacl) AS a
                    WHERE d.datname = current_database() AND d.datacl IS NOT NULL
                      AND a.grantee = 0
                    ORDER BY 1, 2
                    """,
                    [*SCHEMAS, "public"],
                )
            ]

    public_grants = _run(scenario())
    assert public_grants == [], f"PUBLIC still holds privileges: {public_grants}"

    async def explicit_public_schema_rights() -> dict[str, bool]:
        async with connected(db_urls.admin_dsn) as connection:
            return {
                role: await connection.fetchval(
                    "SELECT has_schema_privilege($1, 'public', 'USAGE')", role
                )
                for role in (APP_ROLE, TECHNICIAN_ROLE)
            }

    assert _run(explicit_public_schema_rights()) == {
        APP_ROLE: False,
        TECHNICIAN_ROLE: False,
    }


def test_views_are_security_barrier_views_owned_by_the_owner(db_urls: DatabaseUrls) -> None:
    async def scenario() -> list[dict[str, object]]:
        async with connected(db_urls.admin_dsn) as connection:
            return [
                dict(row)
                for row in await connection.fetch(
                    """
                    SELECT n.nspname || '.' || c.relname AS name,
                           c.relkind::text AS kind,
                           pg_get_userbyid(c.relowner) AS owner,
                           c.reloptions
                    FROM pg_class AS c
                    JOIN pg_namespace AS n ON n.oid = c.relnamespace
                    WHERE n.nspname = 'technician'
                    ORDER BY 1
                    """
                )
            ]

    views = _run(scenario())
    assert {row["name"] for row in views} == VIEWS, views
    for row in views:
        assert row["kind"] == "v", row
        assert row["owner"] == OWNER_ROLE, row
        assert row["reloptions"] is not None
        assert "security_barrier=true" in row["reloptions"], row["reloptions"]


EXPECTED_FUNCTION_EXECUTE = {
    "runner.assign_public_id": {"ota_app"},
    "runner.is_public_event": {"ota_app"},
    "runner.public_payload": {"ota_app", "ota_technician"},
}


def test_function_execute_privileges_are_exactly_the_public_numbering_helpers(
    db_urls: DatabaseUrls,
) -> None:
    async def scenario() -> tuple[dict[str, set[str]], set[str], list[tuple[str, int]]]:
        async with connected(db_urls.admin_dsn) as connection:
            rows = await connection.fetch(
                """
                SELECT n.nspname || '.' || p.proname AS name,
                       pg_get_userbyid(p.proowner) AS owner,
                       has_function_privilege('ota_app', p.oid, 'EXECUTE')
                           AS app_execute,
                       has_function_privilege('ota_technician', p.oid, 'EXECUTE')
                           AS technician_execute,
                       (
                           SELECT count(*)
                           FROM aclexplode(
                               coalesce(p.proacl, acldefault('f', p.proowner))
                           ) AS a
                           WHERE a.grantee = 0
                       ) AS public_execute_grants
                FROM pg_proc AS p
                JOIN pg_namespace AS n ON n.oid = p.pronamespace
                WHERE n.nspname = ANY($1::text[])
                """,
                [*SCHEMAS, "public"],
            )
        owners: set[str] = set()
        actual: dict[str, set[str]] = {}
        public_grants: list[tuple[str, int]] = []
        for row in rows:
            owners.add(str(row["owner"]))
            granted = {
                role
                for role, allowed in (
                    (APP_ROLE, row["app_execute"]),
                    (TECHNICIAN_ROLE, row["technician_execute"]),
                )
                if allowed
            }
            actual[str(row["name"])] = granted
            if row["public_execute_grants"]:
                public_grants.append((str(row["name"]), int(row["public_execute_grants"])))
        return actual, owners, public_grants

    actual, owners, public_grants = _run(scenario())
    assert actual == EXPECTED_FUNCTION_EXECUTE, {
        "missing": sorted(set(EXPECTED_FUNCTION_EXECUTE) - set(actual)),
        "extra": sorted(set(actual) - set(EXPECTED_FUNCTION_EXECUTE)),
        "changed": {
            name: sorted(actual[name] ^ EXPECTED_FUNCTION_EXECUTE[name])
            for name in set(actual) & set(EXPECTED_FUNCTION_EXECUTE)
            if actual[name] != EXPECTED_FUNCTION_EXECUTE[name]
        },
    }
    assert owners == {OWNER_ROLE}, owners
    assert public_grants == [], f"PUBLIC holds function EXECUTE: {public_grants}"


def test_technician_is_refused_on_every_private_runner_observed_table(
    db_urls: DatabaseUrls,
) -> None:
    async def scenario() -> dict[str, str | None]:
        failures: dict[str, str | None] = {}
        async with connected(db_urls.technician_dsn) as connection:
            for table in sorted(ALL_RELATIONS):
                failures[table] = await _refused(connection, f"SELECT 1 FROM {table} LIMIT 0")
        return failures

    failures = _run(scenario())
    allowed = {name: result for name, result in failures.items() if result is None}
    assert not allowed, f"technician could read non-view relations: {allowed}"
    assert all(result == "InsufficientPrivilegeError" for result in failures.values()), failures


def test_technician_cannot_write_any_view(db_urls: DatabaseUrls) -> None:
    text_column = {
        "technician.vehicles": "synthetic_code",
        "technician.diagnostic_policies": "version",
        "technician.sessions": "runner_state",
        "technician.telemetry_samples": "reported_version",
        "technician.session_events": "event_type",
        "technician.findings": "status",
        "technician.comparison_sessions": "barrier_sim_ms",
    }
    assert set(text_column) == VIEWS

    async def scenario() -> dict[str, str | None]:
        results: dict[str, str | None] = {}
        async with connected(db_urls.technician_dsn) as connection:
            for view in sorted(VIEWS):
                column = text_column[view]
                results[f"{view}:update"] = await _refused(
                    connection, f"UPDATE {view} SET {column} = {column} WHERE false"
                )
                results[f"{view}:delete"] = await _refused(
                    connection, f"DELETE FROM {view} WHERE false"
                )
                results[f"{view}:insert"] = await _refused(
                    connection, f"INSERT INTO {view} ({column}) VALUES (NULL)"
                )
        return results

    results = _run(scenario())
    undeclared = {key: value for key, value in results.items() if value is None}
    assert not undeclared, f"technician wrote a view: {undeclared}"
    forbidden_names = {
        "InsufficientPrivilegeError",
        "ObjectNotInPrerequisiteStateError",
    }
    assert set(results.values()) <= forbidden_names, results


def test_technician_cannot_create_tables_or_use_other_schemas(db_urls: DatabaseUrls) -> None:
    async def scenario() -> dict[str, str | None]:
        failures: dict[str, str | None] = {}
        async with connected(db_urls.technician_dsn) as connection:
            for schema in (*SCHEMAS, "public"):
                failures[schema] = await _refused(
                    connection, f"CREATE TABLE {schema}.zz_tech_probe (i integer)"
                )
        return failures

    failures = _run(scenario())
    assert all(result == "InsufficientPrivilegeError" for result in failures.values()), failures


def test_no_role_can_switch_to_another_role(db_urls: DatabaseUrls) -> None:
    dsn_by_role = {
        OWNER_ROLE: db_urls.owner_dsn,
        APP_ROLE: db_urls.app_dsn,
        TECHNICIAN_ROLE: db_urls.technician_dsn,
    }

    async def scenario() -> dict[str, str | None]:
        failures: dict[str, str | None] = {}
        for role, dsn in dsn_by_role.items():
            async with connected(dsn) as connection:
                for other in ROLES:
                    if other == role:
                        continue
                    failures[f"{role}->{other}"] = await _refused(connection, f"SET ROLE {other}")
                    failures[f"{role}->session:{other}"] = await _refused(
                        connection, f"SET SESSION AUTHORIZATION {other}"
                    )
        return failures

    failures = _run(scenario())
    assert all(result == "InsufficientPrivilegeError" for result in failures.values()), failures


def test_app_cannot_delete_truncate_or_update_disallowed_tables(db_urls: DatabaseUrls) -> None:
    statements = {
        "delete": "DELETE FROM observed.vehicles WHERE false",
        "truncate": "TRUNCATE observed.vehicles",
        "update-policies": "UPDATE observed.diagnostic_policies SET version = version WHERE false",
        "update-sessions": (
            "UPDATE runner.update_sessions SET target_version = target_version WHERE false"
        ),
        "update-telemetry": "UPDATE observed.telemetry_samples SET retries = retries WHERE false",
        "update-presets": "UPDATE private.scenario_presets SET title = title WHERE false",
        "insert-policies": (
            "INSERT INTO observed.diagnostic_policies (hash, version, canonical_json) "
            "VALUES ('x', '1', '{}')"
        ),
        "insert-presets": (
            "INSERT INTO private.scenario_presets (slug, version, title, config) "
            "VALUES ('x', 1, 't', '{}')"
        ),
        "update-alembic": "UPDATE runner.alembic_version SET version_num = version_num WHERE false",
        "delete-alembic": "DELETE FROM runner.alembic_version WHERE false",
        "insert-ownership": (
            "INSERT INTO runner.runner_ownership (singleton, epoch) VALUES (true, 0)"
        ),
        "delete-ownership": "DELETE FROM runner.runner_ownership WHERE false",
        "truncate-ownership": "TRUNCATE runner.runner_ownership",
        "update-comparisons": (
            "UPDATE runner.comparisons SET request_sha256 = request_sha256 WHERE false"
        ),
        "update-comparison-sessions": (
            "UPDATE runner.comparison_sessions SET position = position WHERE false"
        ),
        "delete-comparisons": "DELETE FROM runner.comparisons WHERE false",
        "delete-comparison-sessions": "DELETE FROM runner.comparison_sessions WHERE false",
        "truncate-comparisons": "TRUNCATE runner.comparisons",
        "truncate-comparison-sessions": "TRUNCATE runner.comparison_sessions",
    }

    async def scenario() -> dict[str, str | None]:
        results: dict[str, str | None] = {}
        async with connected(db_urls.app_dsn) as connection:
            for name, statement in statements.items():
                results[name] = await _refused(connection, statement)
        return results

    results = _run(scenario())
    assert all(result == "InsufficientPrivilegeError" for result in results.values()), results


def test_app_can_update_only_the_seven_mutable_tables(db_urls: DatabaseUrls) -> None:
    allowed = {
        "observed.vehicles": "UPDATE observed.vehicles SET profile = profile WHERE false",
        "observed.findings": ("UPDATE observed.findings SET uncertainty = uncertainty WHERE false"),
        "observed.session_summaries": (
            "UPDATE observed.session_summaries SET late_count = late_count WHERE false"
        ),
        "runner.runner_states": (
            "UPDATE runner.runner_states SET pause_reason = pause_reason WHERE false"
        ),
        "runner.runner_ownership": ("UPDATE runner.runner_ownership SET epoch = epoch WHERE false"),
        "private.session_checkpoints": (
            "UPDATE private.session_checkpoints SET sim_state = sim_state WHERE false"
        ),
        "private.session_truth": (
            "UPDATE private.session_truth SET failure_reason = failure_reason WHERE false"
        ),
    }
    assert set(allowed) == APP_UPDATE_TABLES

    async def scenario() -> dict[str, str | None]:
        results: dict[str, str | None] = {}
        async with connected(db_urls.app_dsn) as connection:
            for table, statement in allowed.items():
                results[table] = await _refused(connection, statement)
        return results

    results = _run(scenario())
    assert all(result is None for result in results.values()), results


def test_app_can_raise_the_runner_ownership_epoch(db_urls: DatabaseUrls) -> None:
    async def scenario() -> tuple[int, int]:
        async with connected(db_urls.app_dsn) as connection:
            transaction = connection.transaction()
            await transaction.start()
            try:
                before = int(await connection.fetchval("SELECT epoch FROM runner.runner_ownership"))
                await connection.execute("UPDATE runner.runner_ownership SET epoch = epoch + 1")
                after = int(await connection.fetchval("SELECT epoch FROM runner.runner_ownership"))
                return before, after
            finally:
                await transaction.rollback()

    before, after = _run(scenario())
    assert after == before + 1


def test_bootstrap_sets_the_idle_in_transaction_timeout_for_app_and_technician(
    db_urls: DatabaseUrls,
) -> None:
    async def role_config() -> dict[str, str | None]:
        async with connected(db_urls.admin_dsn) as connection:
            rows = await connection.fetch(
                """
                SELECT rolname,
                       (
                           SELECT split_part(entry, '=', 2)
                           FROM unnest(r.rolconfig) AS entry
                           WHERE entry LIKE 'idle_in_transaction_session_timeout=%'
                       ) AS idle_timeout
                FROM pg_roles AS r
                WHERE rolname = ANY($1::text[])
                """,
                list(ROLES),
            )
            return {row["rolname"]: row["idle_timeout"] for row in rows}

    async def effective_settings() -> dict[str, str]:
        settings: dict[str, str] = {}
        for role, dsn in (
            (APP_ROLE, db_urls.app_dsn),
            (TECHNICIAN_ROLE, db_urls.technician_dsn),
        ):
            async with connected(dsn) as connection:
                settings[role] = str(
                    await connection.fetchval("SHOW idle_in_transaction_session_timeout")
                )
        return settings

    assert _run(role_config()) == {
        OWNER_ROLE: None,
        APP_ROLE: "10s",
        TECHNICIAN_ROLE: "30s",
    }
    assert _run(effective_settings()) == {APP_ROLE: "10s", TECHNICIAN_ROLE: "30s"}


def test_a_table_added_later_is_closed_to_technician_and_app(db_urls: DatabaseUrls) -> None:
    async def scenario() -> dict[str, bool]:
        leaks: dict[str, bool] = {}
        async with connected(db_urls.owner_dsn) as connection:
            transaction = connection.transaction()
            await transaction.start()
            try:
                for schema in SCHEMAS:
                    await connection.execute(f"CREATE TABLE {schema}.added_later (i integer)")
                    relation = f"{schema}.added_later"
                    if await connection.fetchval(
                        "SELECT has_table_privilege('ota_technician', $1::regclass, 'SELECT')",
                        relation,
                    ):
                        leaks[f"technician:{relation}"] = True
                    if await connection.fetchval(
                        "SELECT has_any_column_privilege('ota_technician', $1::regclass, 'SELECT')",
                        relation,
                    ):
                        leaks[f"technician-column:{relation}"] = True
                    if await connection.fetchval(
                        "SELECT has_table_privilege('ota_app', $1::regclass, 'SELECT')",
                        relation,
                    ):
                        leaks[f"app:{relation}"] = True
                return leaks
            finally:
                await transaction.rollback()

    leaks = _run(scenario())
    assert leaks == {}, f"a table added later was reachable: {leaks}"
