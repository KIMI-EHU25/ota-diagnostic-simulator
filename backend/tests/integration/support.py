"""Helpers shared by the PostgreSQL and first-API integration tests.

The suite talks to the database named by the ``OTA_*`` environment variables, which is
provided either by ``scripts/test-db.sh`` (a temporary PostgreSQL 16 on a free loopback
port) or by the PostgreSQL 16.14 service of the CI job.  It refuses any target database
whose name does not end in ``_test``, never skips when the database is unreachable, and
never imports the ASGI application in-process: the API is exercised through a real
uvicorn subprocess over HTTP.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import os
import pathlib
import signal
import socket
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

import asyncpg
import httpx
from sqlalchemy.engine import URL, make_url

from ota_sim.observation.contracts import ObservedSnapshot

REPO_ROOT = pathlib.Path(__file__).resolve().parents[3]
BACKEND_ROOT = REPO_ROOT / "backend"

ENV_NAMES = (
    "OTA_BOOTSTRAP_DATABASE_URL",
    "OTA_MIGRATION_DATABASE_URL",
    "OTA_DATABASE_URL",
    "OTA_TECHNICIAN_DATABASE_URL",
)
ROLE_BY_ENV = {
    "OTA_MIGRATION_DATABASE_URL": "ota_owner",
    "OTA_DATABASE_URL": "ota_app",
    "OTA_TECHNICIAN_DATABASE_URL": "ota_technician",
}

ADMIN_DATABASE = "postgres"
TEST_DB_SUFFIX = "_test"

API_PREFIX = "/api/v1"

VEHICLE_FIELDS = frozenset(
    {"id", "synthetic_code", "profile", "last_confirmed_version", "created_at"}
)
SCENARIO_FIELDS = frozenset({"id", "slug", "version", "title", "config"})
SESSION_FIELDS = frozenset(
    {
        "id",
        "vehicle_id",
        "synthetic_code",
        "vehicle_profile",
        "starting_version",
        "target_version",
        "runner_state",
        "pause_reason",
        "speed",
        "requested_speed",
        "achieved_speed",
        "sim_ms",
        "last_event_id",
        "event_numbering",
        "observed_outcome",
        "duplicate_count",
        "late_count",
        "policy_hash",
        "engine_version",
        "created_at",
        "started_at",
        "finished_at",
    }
)
# stop_reason/owner_epoch are private, requested/achieved speed and event_numbering are
# an API overlay. View-column assertions use this set.
SESSION_VIEW_FIELDS = SESSION_FIELDS - {"requested_speed", "achieved_speed", "event_numbering"}
ERROR_FIELDS = frozenset({"code", "message", "request_id", "details"})

# Names that may not appear as properties of a technician response schema.  Scenario
# configuration is Lab-only data and is therefore excluded from the traversal.
FORBIDDEN_RESPONSE_PROPERTIES = (
    "scenario",
    "seed",
    "config",
    "fault",
    "stop_reason",
    "owner_epoch",
    "visibility",
    "truth",
    "checkpoint",
)

# Fragments that must never appear in an error body, a header value or the server log.
LEAK_FRAGMENTS = (
    "Traceback",
    "asyncpg",
    "sqlalchemy",
    "postgresql",
    "SELECT ",
    "INSERT ",
    "UPDATE ",
    "DELETE ",
    "pw_",
)

# Every marker written to a private column by the isolation tests.  The log hygiene test
# runs last and requires that none of them ever reached the server log.
MARKERS: list[str] = []
SENTINELS: list[str] = []


class IntegrationSetupError(AssertionError):
    """The configured integration database is missing, unsafe or unreachable."""


# --------------------------------------------------------------------------------------
# Database URLs and subprocess management
# --------------------------------------------------------------------------------------


def _parse_url(env_name: str, raw: str) -> URL:
    try:
        url = make_url(raw)
    except Exception as exc:  # SQLAlchemy wraps malformed URLs in ArgumentError.
        raise IntegrationSetupError(f"{env_name} is not a valid database URL") from exc
    if url.drivername != "postgresql+asyncpg":
        raise IntegrationSetupError(f"{env_name} must use the postgresql+asyncpg:// scheme")
    for attribute in ("username", "password", "host", "database"):
        if not getattr(url, attribute):
            raise IntegrationSetupError(f"{env_name} must include {attribute}")
    return url


@dataclasses.dataclass(frozen=True)
class DatabaseUrls:
    """The four configured URLs; the three target URLs share one ``_test`` database."""

    bootstrap: URL
    owner: URL
    app: URL
    technician: URL

    @property
    def database(self) -> str:
        return str(self.owner.database)

    @property
    def host(self) -> str:
        return str(self.owner.host)

    @property
    def port(self) -> int:
        return int(self.owner.port or 5432)

    def raw_env(self) -> dict[str, str]:
        def render(url: URL) -> str:
            return url.render_as_string(hide_password=False)

        return {
            "OTA_BOOTSTRAP_DATABASE_URL": render(self.bootstrap),
            "OTA_MIGRATION_DATABASE_URL": render(self.owner),
            "OTA_DATABASE_URL": render(self.app),
            "OTA_TECHNICIAN_DATABASE_URL": render(self.technician),
        }

    def dsn(self, url: URL) -> str:
        return url.set(drivername="postgresql").render_as_string(hide_password=False)

    @property
    def admin_dsn(self) -> str:
        """Administrator credentials connected to the target test database."""

        return self.dsn(self.bootstrap.set(database=self.database))

    @property
    def maintenance_dsn(self) -> str:
        """Administrator connection to the administrative ``postgres`` database."""

        return self.dsn(self.bootstrap)

    @property
    def owner_dsn(self) -> str:
        return self.dsn(self.owner)

    @property
    def app_dsn(self) -> str:
        return self.dsn(self.app)

    @property
    def technician_dsn(self) -> str:
        return self.dsn(self.technician)

    def with_database(self, name: str) -> DatabaseUrls:
        return DatabaseUrls(
            bootstrap=self.bootstrap,
            owner=self.owner.set(database=name),
            app=self.app.set(database=name),
            technician=self.technician.set(database=name),
        )


def load_database_urls(environ: Mapping[str, str] | None = None) -> DatabaseUrls:
    """Read and validate the OTA_* URLs, refusing anything that is not a ``_test`` DB."""

    environ = os.environ if environ is None else environ
    missing = [name for name in ENV_NAMES if not environ.get(name, "").strip()]
    if missing:
        raise IntegrationSetupError(
            "integration tests need "
            + ", ".join(missing)
            + "; run them through scripts/test-db.sh or set the OTA_* database URLs "
            "(the PostgreSQL integration tests fail, they do not skip)"
        )

    parsed = {name: _parse_url(name, environ[name]) for name in ENV_NAMES}
    for env_name, role in ROLE_BY_ENV.items():
        if parsed[env_name].username != role:
            raise IntegrationSetupError(f"{env_name} must use role {role}")

    owner = parsed["OTA_MIGRATION_DATABASE_URL"]
    app = parsed["OTA_DATABASE_URL"]
    technician = parsed["OTA_TECHNICIAN_DATABASE_URL"]
    bootstrap = parsed["OTA_BOOTSTRAP_DATABASE_URL"]

    targets = {(url.host, url.port, url.database) for url in (owner, app, technician)}
    if len(targets) != 1:
        raise IntegrationSetupError(
            "OTA_MIGRATION_DATABASE_URL, OTA_DATABASE_URL and "
            "OTA_TECHNICIAN_DATABASE_URL must target the same host, port and database"
        )
    database = str(owner.database)
    if database == TEST_DB_SUFFIX or not database.endswith(TEST_DB_SUFFIX):
        raise IntegrationSetupError(
            f"refusing database {database!r}: integration tests only run on a database "
            f"whose name ends in {TEST_DB_SUFFIX!r}"
        )
    if str(bootstrap.database) == database:
        raise IntegrationSetupError(
            "OTA_BOOTSTRAP_DATABASE_URL must point at the administrative database, "
            "not at the test database"
        )
    if str(bootstrap.database) != ADMIN_DATABASE:
        raise IntegrationSetupError(
            f"OTA_BOOTSTRAP_DATABASE_URL must name the administrative database {ADMIN_DATABASE!r}"
        )
    if (str(bootstrap.host), int(bootstrap.port or 5432)) != (
        str(owner.host),
        int(owner.port or 5432),
    ):
        raise IntegrationSetupError(
            "OTA_BOOTSTRAP_DATABASE_URL must use the same host and port as the target URLs"
        )
    return DatabaseUrls(bootstrap=bootstrap, owner=owner, app=app, technician=technician)


def manage_env(urls: DatabaseUrls, extra: Mapping[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env.update(urls.raw_env())
    pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        str(BACKEND_ROOT) + os.pathsep + pythonpath if pythonpath else str(BACKEND_ROOT)
    )
    if extra:
        env.update(extra)
    return env


def run_manage(
    command: str,
    urls: DatabaseUrls,
    *,
    timeout: float = 180.0,
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "ota_sim.manage", command],
        cwd=REPO_ROOT,
        env=manage_env(urls, extra_env),
        capture_output=True,
        text=True,
        timeout=timeout,
    )


def bootstrap_session_database(urls: DatabaseUrls) -> None:
    for command in ("bootstrap", "migrate", "seed"):
        result = run_manage(command, urls)
        if result.returncode != 0:
            output = (result.stderr or result.stdout).strip()[-1200:]
            raise IntegrationSetupError(
                f"manage {command} exited with {result.returncode}: {output}"
            )


def reset_database(urls: DatabaseUrls) -> None:
    """Empty every data table as the owner and seed the version-1 baseline deterministically.

    ``runner.alembic_version`` is schema state and ``runner.runner_ownership`` is the
    migration-created ownership row: the epoch is deliberately left alone, because the
    running backend holds the epoch it acquired at start-up and setting it back to zero
    here would make that owner stale for every later test.
    """

    async def truncate() -> None:
        async with connected(urls.owner_dsn) as connection:
            rows = await connection.fetch(
                """
                SELECT format('%I.%I', n.nspname, c.relname) AS name
                FROM pg_class AS c
                JOIN pg_namespace AS n ON n.oid = c.relnamespace
                WHERE c.relkind = 'r'
                  AND n.nspname IN ('private', 'runner', 'observed')
                  AND NOT (
                      n.nspname = 'runner'
                      AND c.relname IN ('alembic_version', 'runner_ownership')
                  )
                ORDER BY 1
                """
            )
            names = ", ".join(row["name"] for row in rows)
            if names:
                await connection.execute(f"TRUNCATE TABLE {names} RESTART IDENTITY CASCADE")

    asyncio.run(truncate())
    result = run_manage("seed", urls)
    if result.returncode != 0:
        output = (result.stderr or result.stdout).strip()[-1200:]
        raise IntegrationSetupError(f"manage seed exited with {result.returncode}: {output}")


@contextlib.asynccontextmanager
async def connected(dsn: str, *, timeout: float = 15.0) -> AsyncIterator[asyncpg.Connection]:
    connection = await asyncpg.connect(dsn, timeout=timeout)
    try:
        yield connection
    finally:
        await connection.close()


class SecondsByHand:
    """Hold a running session still, and let its simulated seconds pass one by one.

    A tick begins with an update of the session's ``runner_states`` row.  While this holds
    that row the tick waits (its own limit is 30 s) and the session stays RUNNING; every
    reader still sees the last second.  So a test can look at one second for as long as a
    busy computer needs.
    """

    def __init__(self, urls: DatabaseUrls, session_id: str) -> None:
        self._dsn, self._session_id = urls.owner_dsn, uuid.UUID(session_id)
        self._runner = asyncio.Runner()
        self._connection: asyncpg.Connection | None = None
        self.sim_ms = 0

    def __enter__(self) -> SecondsByHand:
        self._connection = self._runner.run(asyncpg.connect(self._dsn, timeout=15.0))
        self._runner.run(self._connection.execute("BEGIN"))
        self.sim_ms = self._runner.run(self._let_go_and_hold())
        return self

    def __exit__(self, *_: object) -> None:
        assert self._connection is not None
        self._runner.run(self._connection.close())
        self._runner.close()

    async def _let_go_and_hold(self) -> int:
        assert self._connection is not None
        # One message, so a tick that waits gets the row and the next one finds it held.
        await self._connection.execute(
            "ROLLBACK; BEGIN; SELECT 1 FROM runner.runner_states "
            f"WHERE session_id = '{self._session_id}' FOR UPDATE"
        )
        return int(
            await self._connection.fetchval(
                "SELECT sim_ms FROM runner.runner_states WHERE session_id = $1", self._session_id
            )
        )

    def next(self, *, timeout: float) -> int:
        """Wait until the next second has passed and hold the session there."""

        async def scenario() -> int:
            deadline = asyncio.get_running_loop().time() + timeout
            while asyncio.get_running_loop().time() < deadline:
                now = await self._let_go_and_hold()
                if now != self.sim_ms:
                    return now
                await asyncio.sleep(0.02)
            raise AssertionError(f"no tick within {timeout:.0f} s after {self.sim_ms}")

        self.sim_ms = self._runner.run(scenario())
        return self.sim_ms


async def snapshot_tables(
    connection: asyncpg.Connection, *, include_alembic: bool = False
) -> dict[str, str]:
    """Return a deterministic digest of every row of every data table.

    Two equal snapshots mean no row in any schema changed (count and full row text).
    """

    names = [
        row["name"]
        for row in await connection.fetch(
            """
            SELECT n.nspname || '.' || c.relname AS name
            FROM pg_class AS c
            JOIN pg_namespace AS n ON n.oid = c.relnamespace
            WHERE c.relkind = 'r' AND n.nspname IN ('private', 'runner', 'observed')
            ORDER BY 1
            """
        )
    ]
    if not include_alembic:
        names = [name for name in names if name != "runner.alembic_version"]
    snapshot: dict[str, str] = {}
    for name in names:
        row = await connection.fetchrow(
            f"""
            SELECT count(*)::bigint AS row_count,
                   md5(coalesce(
                       string_agg(row_to_json(t)::text, E'\\n'
                                  ORDER BY row_to_json(t)::text), ''
                   )) AS digest
            FROM {name} AS t
            """
        )
        snapshot[name] = f"{row['row_count']}:{row['digest']}"
    return snapshot


def snapshot_database(urls: DatabaseUrls, *, include_alembic: bool = False) -> dict[str, str]:
    async def scenario() -> dict[str, str]:
        async with connected(urls.owner_dsn) as connection:
            return await snapshot_tables(connection, include_alembic=include_alembic)

    return asyncio.run(scenario())


def derived_database_name(urls: DatabaseUrls, purpose: str) -> str:
    stem = urls.database.removesuffix(TEST_DB_SUFFIX)
    name = f"{stem}_{purpose}{TEST_DB_SUFFIX}"
    if not name.endswith(TEST_DB_SUFFIX) or len(name) > 63:
        raise IntegrationSetupError(f"cannot derive a safe test database name from {purpose!r}")
    return name


def drop_database(urls: DatabaseUrls, name: str) -> None:
    """Drop a derived disposable database.  Refuses anything that is not ``_test``."""

    if not name.endswith(TEST_DB_SUFFIX) or name == TEST_DB_SUFFIX:
        raise IntegrationSetupError(f"refusing to drop non-test database {name!r}")

    async def scenario() -> None:
        async with connected(urls.maintenance_dsn) as connection:
            existing = await connection.fetchval(
                "SELECT 1 FROM pg_database WHERE datname = $1", name
            )
            if existing:
                await connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')

    asyncio.run(scenario())


# --------------------------------------------------------------------------------------
# Marker and leak helpers
# --------------------------------------------------------------------------------------


def new_marker(prefix: str = "MARKER") -> str:
    value = f"{prefix}-{uuid.uuid4().hex}"
    MARKERS.append(value)
    return value


def new_sentinel(prefix: str = "SENT") -> str:
    value = f"{prefix}-{uuid.uuid4().hex}"
    SENTINELS.append(value)
    return value


def leak_hits(text: str, *, extra: Sequence[str] = ()) -> list[str]:
    hits = [fragment for fragment in LEAK_FRAGMENTS if fragment in text]
    hits.extend(value for value in extra if value and value in text)
    return hits


def header_text(response: httpx.Response) -> str:
    return "\n".join(f"{key}: {value}" for key, value in response.headers.items())


def assert_error(
    response: httpx.Response,
    status: int,
    code: str,
    *,
    forbidden: Sequence[str] = (),
) -> dict[str, Any]:
    """Assert the exact error envelope, a safe body and safe headers."""

    assert response.status_code == status, (
        f"expected {status} {code}, got {response.status_code}: {response.text[:500]}"
    )
    assert response.headers.get("content-type", "").startswith("application/json"), (
        f"error response is not JSON: {response.headers.get('content-type')!r}"
    )
    body = response.json()
    assert set(body) == ERROR_FIELDS, f"unexpected error fields: {sorted(body)}"
    assert body["code"] == code, f"expected error code {code}, got {body['code']!r}"
    assert isinstance(body["message"], str) and body["message"].strip()
    assert isinstance(body["request_id"], str) and body["request_id"].strip()
    assert response.headers.get("X-Request-ID") == body["request_id"]
    assert "details" in body
    text = response.text + "\n" + header_text(response)
    hits = leak_hits(text, extra=forbidden)
    assert not hits, f"unsafe text in error response/headers: {hits}"
    return body


def response_marker_hits(response: httpx.Response, markers: Sequence[str]) -> list[str]:
    haystack = response.text + "\n" + header_text(response)
    return [marker for marker in markers if marker in haystack]


# --------------------------------------------------------------------------------------
# API data helpers
# --------------------------------------------------------------------------------------


def new_vehicle_code(prefix: str = "SYN-T") -> str:
    return f"{prefix}-{uuid.uuid4().hex[:12]}"


def vehicle_payload(
    *,
    code: str | None = None,
    profile: str = "synthetic-sedan-lr-v1",
    version: str = "SYN-1.4.0",
) -> dict[str, str]:
    return {
        "synthetic_code": code or new_vehicle_code(),
        "profile": profile,
        "last_confirmed_version": version,
    }


def create_vehicle(
    client: httpx.Client,
    *,
    code: str | None = None,
    profile: str = "synthetic-sedan-lr-v1",
    version: str = "SYN-1.4.0",
) -> dict[str, Any]:
    response = client.post(
        "/vehicles", json=vehicle_payload(code=code, profile=profile, version=version)
    )
    assert response.status_code == 201, f"vehicle creation failed: {response.text[:500]}"
    body = response.json()
    assert set(body) == VEHICLE_FIELDS, f"unexpected vehicle fields: {sorted(body)}"
    return body


def list_items(client: httpx.Client, path: str, **params: Any) -> list[dict[str, Any]]:
    response = client.get(path, params=params)
    assert response.status_code == 200, f"GET {path} failed: {response.text[:500]}"
    body = response.json()
    assert set(body) == {"items", "next_cursor"}, f"unexpected list envelope: {sorted(body)}"
    return body["items"]


def scenario_id_by_slug(client: httpx.Client, slug: str) -> str:
    for item in list_items(client, "/scenarios"):
        if item["slug"] == slug:
            return str(item["id"])
    raise AssertionError(f"seeded scenario {slug!r} was not listed")


def seeded_vehicle(client: httpx.Client) -> dict[str, Any]:
    for item in list_items(client, "/vehicles"):
        if item["synthetic_code"] == "SYN-VEH-001":
            return item
    raise AssertionError("the seeded vehicle SYN-VEH-001 was not listed")


def start_scenario(client: httpx.Client, scenario: str, *, speed: int | str) -> str:
    """Create and start a session; an older release may answer with fewer fields."""

    created = client.post(
        "/sessions",
        json={
            "vehicle_id": seeded_vehicle(client)["id"],
            "scenario_id": scenario_id_by_slug(client, scenario),
            "target_version": "SYN-1.5.0",
            "speed": speed,
        },
    )
    assert created.status_code == 201, created.text
    session_id = str(created.json()["id"])
    assert client.post(f"/sessions/{session_id}/start").status_code == 200
    return session_id


def wait_for_sim_ms(client: httpx.Client, session_id: str, sim_ms: int) -> int:
    """Wait until a running session has reached a time; the answer is where it is then."""

    while (now := client.get(f"/sessions/{session_id}").json())["sim_ms"] < sim_ms:
        assert now["runner_state"] == "RUNNING", now
        time.sleep(0.02)
    return int(now["sim_ms"])


def finish_at_once(client: httpx.Client, session_id: str) -> None:
    """Resume a paused session and let it run to its end as fast as it can."""

    faster = client.patch(f"/sessions/{session_id}/speed", json={"speed": "instant"})
    assert faster.status_code == 200, faster.text
    assert client.post(f"/sessions/{session_id}/resume").status_code == 200
    deadline = time.monotonic() + 120
    while client.get(f"/sessions/{session_id}").json()["runner_state"] != "FINISHED":
        assert time.monotonic() < deadline, "the session did not finish"
        time.sleep(0.1)


def stored_evidence(urls: DatabaseUrls, session_id: str) -> tuple[dict[str, Any], list[Any]]:
    """The only finding of a session as it is stored, and the delivered reports."""

    async def scenario() -> tuple[dict[str, Any], list[Any]]:
        async with connected(urls.owner_dsn) as connection:
            finding = await connection.fetchrow(
                "SELECT * FROM observed.findings WHERE session_id = $1", uuid.UUID(session_id)
            )
            rows = await connection.fetch(
                "SELECT * FROM observed.telemetry_samples WHERE session_id = $1 "
                "ORDER BY delivered_sim_ms, source_sequence",
                uuid.UUID(session_id),
            )
            return dict(finding), [dict(row) for row in rows]

    finding, rows = asyncio.run(scenario())
    for name in ("sample_refs", "compared_values", "evidence_history"):
        if isinstance(finding[name], str):
            finding[name] = json.loads(finding[name])
    # The vehicle stands in another table, and no rule reads it.
    vehicle = {"vehicle_id": "SYN-VEH-001", "vehicle_profile": "synthetic-sedan-lr-v1"}
    fields = ObservedSnapshot.model_fields
    reports = [
        ObservedSnapshot.model_validate(vehicle | {k: v for k, v in row.items() if k in fields})
        for row in rows
    ]
    return finding, reports


def create_session(
    client: httpx.Client,
    vehicle_id: str,
    scenario_id: str,
    *,
    target_version: str = "SYN-1.5.0",
    seed: int | None = None,
    speed: int | str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "vehicle_id": vehicle_id,
        "scenario_id": scenario_id,
        "target_version": target_version,
    }
    if seed is not None:
        payload["seed"] = seed
    if speed is not None:
        payload["speed"] = speed
    response = client.post("/sessions", json=payload)
    assert response.status_code == 201, f"session creation failed: {response.text[:500]}"
    body = response.json()
    assert set(body) == SESSION_FIELDS, f"unexpected session fields: {sorted(body)}"
    return body


# --------------------------------------------------------------------------------------
# API server process
# --------------------------------------------------------------------------------------


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclasses.dataclass
class ApiServer:
    urls: DatabaseUrls
    port: int
    log_path: pathlib.Path
    process: subprocess.Popen[bytes] | None = None
    log_handle: Any = None

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    @property
    def api_url(self) -> str:
        return self.base_url + API_PREFIX

    def read_log(self) -> str:
        if not self.log_path.exists():
            return ""
        return self.log_path.read_text(encoding="utf-8", errors="replace")

    def stop(self) -> None:
        process = self.process
        self.process = None
        if process is not None and process.poll() is None:
            with contextlib.suppress(ProcessLookupError):
                process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=10)
        if self.log_handle is not None:
            with contextlib.suppress(Exception):
                self.log_handle.close()
            self.log_handle = None


def start_api_server(
    urls: DatabaseUrls,
    log_path: pathlib.Path,
    *,
    port: int | None = None,
    wait_ready: bool = True,
    timeout: float = 50.0,
    extra_env: Mapping[str, str] | None = None,
) -> ApiServer:
    """Start ``uvicorn ota_sim.api.app:app`` in a subprocess and wait for health."""

    port = port or free_port()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    server = ApiServer(urls=urls, port=port, log_path=log_path)
    server.log_handle = log_path.open("a", encoding="utf-8")
    server.process = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-m",
            "uvicorn",
            "ota_sim.api.app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=REPO_ROOT,
        env=manage_env(urls, extra_env),
        stdout=server.log_handle,
        stderr=subprocess.STDOUT,
    )
    deadline = time.monotonic() + timeout
    last_error = ""
    while time.monotonic() < deadline:
        process = server.process
        if process is not None and process.poll() is not None:
            tail = server.read_log()[-2500:]
            server.stop()
            raise IntegrationSetupError(
                f"uvicorn exited with {process.returncode} before becoming ready:\n{tail}"
            )
        try:
            live = httpx.get(server.api_url + "/health/live", timeout=2.0)
            if live.status_code == 200:
                if not wait_ready:
                    return server
                ready = httpx.get(server.api_url + "/health/ready", timeout=5.0)
                if ready.status_code == 200:
                    return server
                last_error = f"live=200 ready={ready.status_code} {ready.text[:200]}"
            else:
                last_error = f"live={live.status_code}"
        except httpx.HTTPError as exc:
            last_error = type(exc).__name__
        time.sleep(0.15)
    tail = server.read_log()[-2500:]
    server.stop()
    raise IntegrationSetupError(
        f"uvicorn did not become ready within {timeout}s ({last_error}):\n{tail}"
    )


def wait_for_ready(
    base_url: str,
    *,
    expected_status: int,
    timeout: float = 20.0,
    expected_code: str | None = None,
) -> httpx.Response:
    """Poll ``/health/ready`` until it reaches the expected status (or timeout)."""

    url = base_url.rstrip("/") + API_PREFIX + "/health/ready"
    deadline = time.monotonic() + timeout
    last: httpx.Response | None = None
    while time.monotonic() < deadline:
        try:
            last = httpx.get(url, timeout=10.0)
            if last.status_code == expected_status and (
                expected_code is None or last.json().get("code") == expected_code
            ):
                return last
        except (httpx.HTTPError, ValueError):
            last = None
        time.sleep(0.2)
    detail = "" if last is None else f" last={last.status_code} {last.text[:300]}"
    raise AssertionError(
        f"/health/ready did not reach {expected_status} {expected_code or ''} "
        f"within {timeout}s;{detail}"
    )
