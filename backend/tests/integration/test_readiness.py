"""Readiness, unavailability recovery, both-pool health, connection cuts and load."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextlib
import functools
import html
import io
import pathlib
import re
import subprocess
import sys
import tarfile
import time
import uuid
from collections.abc import Iterator
from typing import Any

import asyncpg
import httpx
import pytest

from ota_sim.diagnostics.policy import DiagnosticPolicy, load_policy_v1, load_policy_v1_1
from tests.evidence_checker import follows, in_place

from . import support
from .support import DatabaseUrls, assert_error, connected, wait_for_ready

pytestmark = pytest.mark.integration

ROLES = ("ota_app", "ota_technician")
MISSING_POLICY = "DEFAULT_POLICY_MISSING"


def _run(coroutine):
    return asyncio.run(coroutine)


async def _set_role_login(dsn: str, role: str, *, enabled: bool) -> None:
    assert role in ROLES
    action = "LOGIN" if enabled else "NOLOGIN"
    async with connected(dsn) as connection:
        await connection.execute(f"ALTER ROLE {role} {action}")


async def _terminate_role_backends(dsn: str, roles: tuple[str, ...]) -> set[int]:
    """Terminate the role backends that exist now and return their process ids.

    Only these pids are the old connections a caller may wait for. A role that is
    allowed to log in again (the runner reconnects at once) may already have new
    backends with new pids; waiting for the role's count to reach zero would wait
    forever for connections the test does not need gone.
    """

    async with connected(dsn) as connection:
        rows = await connection.fetch(
            "SELECT pid, pg_terminate_backend(pid) AS terminated FROM pg_stat_activity "
            "WHERE usename = ANY($1::text[]) AND pid <> pg_backend_pid()",
            list(roles),
        )
    return {int(row["pid"]) for row in rows}


async def _role_backend_pids_alive(dsn: str, pids: set[int]) -> set[int]:
    if not pids:
        return set()
    async with connected(dsn) as connection:
        rows = await connection.fetch(
            "SELECT pid FROM pg_stat_activity WHERE pid = ANY($1::int[])", sorted(pids)
        )
    return {int(row["pid"]) for row in rows}


def _wait_role_backends_gone(dsn: str, role: str, pids: set[int], *, timeout: float = 8.0) -> None:
    """Wait until the connections the caller terminated (identified by pid) are gone."""

    deadline = time.monotonic() + timeout
    live: set[int] = set(pids)
    while time.monotonic() < deadline:
        live = _run(_role_backend_pids_alive(dsn, pids))
        if not live:
            return
        time.sleep(0.05)
    raise AssertionError(f"old backends of {role} did not terminate: {sorted(live)}")


def _break_role(urls: DatabaseUrls, role: str) -> None:
    """Make one role unable to log in again (works under trust and password auth)."""

    _run(_set_role_login(urls.admin_dsn, role, enabled=False))
    pids = _run(_terminate_role_backends(urls.admin_dsn, (role,)))
    _wait_role_backends_gone(urls.admin_dsn, role, pids)


def _restore_role(urls: DatabaseUrls, role: str) -> None:
    _run(_set_role_login(urls.admin_dsn, role, enabled=True))
    pids = _run(_terminate_role_backends(urls.admin_dsn, (role,)))
    _wait_role_backends_gone(urls.admin_dsn, role, pids)


def test_schema_mismatch_is_503_and_recovers_without_restart(
    api_client: httpx.Client,
    api_server: support.ApiServer,
    db_urls: DatabaseUrls,
) -> None:
    async def read_revision() -> str:
        async with connected(db_urls.owner_dsn) as connection:
            return str(await connection.fetchval("SELECT version_num FROM runner.alembic_version"))

    async def write_revision(value: str) -> None:
        async with connected(db_urls.owner_dsn) as connection:
            await connection.execute("UPDATE runner.alembic_version SET version_num = $1", value)

    original = _run(read_revision())
    assert original == "0005_comparisons"
    _run(write_revision("000000000000"))
    try:
        mismatch = wait_for_ready(
            api_server.base_url,
            expected_status=503,
            expected_code="SCHEMA_MISMATCH",
            timeout=20.0,
        )
        assert_error(mismatch, 503, "SCHEMA_MISMATCH")
        assert api_client.get("/health/live").status_code == 200
        assert api_server.process is not None and api_server.process.poll() is None
    finally:
        _run(write_revision(original))

    recovered = wait_for_ready(api_server.base_url, expected_status=200, timeout=20.0)
    assert recovered.json() == {"status": "ready"}
    assert api_client.get("/sessions").status_code == 200
    assert api_client.get("/health/live").status_code == 200


def test_live_without_database_ready_503_and_recovery_without_restart(
    db_urls: DatabaseUrls, tmp_path
) -> None:
    outage_name = support.derived_database_name(db_urls, "outage")
    assert outage_name.endswith("_test")
    support.drop_database(db_urls, outage_name)
    outage_urls = db_urls.with_database(outage_name)
    log_path = tmp_path / "outage-server.log"
    server = support.start_api_server(outage_urls, log_path, wait_ready=False, timeout=45.0)
    try:
        assert httpx.get(server.api_url + "/health/live", timeout=10.0).status_code == 200
        ready_body = assert_error(
            httpx.get(server.api_url + "/health/ready", timeout=10.0),
            503,
            "DATABASE_UNAVAILABLE",
        )
        # Other routes keep the plain text; the uncertain wording is only for the
        # five control commands, whose result may have been stored.
        assert ready_body["message"] == "The database is unavailable."
        for path in ("/sessions", "/vehicles", "/scenarios"):
            body = assert_error(
                httpx.get(server.api_url + path, timeout=10.0),
                503,
                "DATABASE_UNAVAILABLE",
            )
            assert body["message"] == "The database is unavailable.", (path, body["message"])

        # The process is still alive and the database is then created in place.
        assert server.process is not None and server.process.poll() is None
        for command in ("bootstrap", "migrate"):
            result = support.run_manage(command, outage_urls)
            assert result.returncode == 0, (command, result.stderr[-800:])

        # The schema is there and can be read; new sessions still need `seed`.
        wait_for_ready(
            server.base_url, expected_status=503, expected_code=MISSING_POLICY, timeout=25.0
        )
        assert server.process.poll() is None
        assert httpx.get(server.api_url + "/sessions", timeout=20.0).json() == {
            "items": [],
            "next_cursor": None,
        }
        assert httpx.get(server.api_url + "/scenarios", timeout=20.0).json() == {
            "items": [],
            "next_cursor": None,
        }
        bundle = httpx.post(
            server.api_url + "/comparisons/50",
            json={"speed": 60},
            headers={"Idempotency-Key": str(uuid.uuid4())},
            timeout=20.0,
        )
        assert_error(bundle, 503, MISSING_POLICY)
        seeded = support.run_manage("seed", outage_urls)
        assert seeded.returncode == 0, seeded.stderr[-800:]
        ready = wait_for_ready(server.base_url, expected_status=200, timeout=25.0)
        assert ready.json() == {"status": "ready"}
        assert server.process.poll() is None
        assert httpx.get(server.api_url + "/health/live", timeout=10.0).status_code == 200
    finally:
        server.stop()
        support.drop_database(db_urls, outage_name)


def test_readiness_checks_both_pools(
    api_client: httpx.Client,
    api_server: support.ApiServer,
    db_urls: DatabaseUrls,
) -> None:
    try:
        # Break only the technician login: the application pool keeps working.
        _break_role(db_urls, "ota_technician")
        mismatch = wait_for_ready(
            api_server.base_url,
            expected_status=503,
            expected_code="DATABASE_UNAVAILABLE",
            timeout=20.0,
        )
        assert_error(mismatch, 503, "DATABASE_UNAVAILABLE")
        assert api_client.get("/scenarios").status_code == 200
        assert_error(api_client.get("/sessions"), 503, "DATABASE_UNAVAILABLE")
        assert_error(api_client.get("/vehicles"), 503, "DATABASE_UNAVAILABLE")
        assert api_client.get("/health/live").status_code == 200

        _restore_role(db_urls, "ota_technician")
        assert wait_for_ready(api_server.base_url, expected_status=200, timeout=25.0)
        assert api_client.get("/sessions").status_code == 200

        # Break only the application login: the technician pool keeps working.
        _break_role(db_urls, "ota_app")
        mismatch = wait_for_ready(
            api_server.base_url,
            expected_status=503,
            expected_code="DATABASE_UNAVAILABLE",
            timeout=20.0,
        )
        assert_error(mismatch, 503, "DATABASE_UNAVAILABLE")
        assert api_client.get("/sessions").status_code == 200
        assert api_client.get("/vehicles").status_code == 200
        assert_error(api_client.get("/scenarios"), 503, "DATABASE_UNAVAILABLE")
        blocked_vehicle = support.vehicle_payload()
        assert_error(
            api_client.post("/vehicles", json=blocked_vehicle),
            503,
            "DATABASE_UNAVAILABLE",
        )
        assert api_client.get("/health/live").status_code == 200

        _restore_role(db_urls, "ota_app")
        assert wait_for_ready(api_server.base_url, expected_status=200, timeout=25.0)
        assert api_client.get("/scenarios").status_code == 200
        assert blocked_vehicle["synthetic_code"] not in {
            item["synthetic_code"] for item in api_client.get("/vehicles").json()["items"]
        }
    finally:
        for role in ROLES:
            _run(_set_role_login(db_urls.admin_dsn, role, enabled=True))
            _run(_terminate_role_backends(db_urls.admin_dsn, (role,)))
        assert wait_for_ready(api_server.base_url, expected_status=200, timeout=30.0)


async def _session_invariants(urls: DatabaseUrls) -> set[str]:
    """Every session has its six rows, one event 1, and no orphans exist."""

    async with connected(urls.owner_dsn) as connection:
        session_rows = await connection.fetch("SELECT id::text FROM runner.update_sessions")
        session_ids = {row["id"] for row in session_rows}
        for table in (
            "runner.runner_states",
            "observed.session_summaries",
            "private.simulation_configs",
            "private.session_truth",
        ):
            count = await connection.fetchval(f"SELECT count(*) FROM {table}")
            assert count == len(session_ids), (table, count, len(session_ids))
        events = await connection.fetch(
            "SELECT session_id::text AS session_id, count(*) AS count, "
            "min(event_id) AS min_event, max(event_id) AS max_event "
            "FROM runner.session_events GROUP BY session_id"
        )
        assert len(events) == len(session_ids), (len(events), len(session_ids))
        for row in events:
            assert row["count"] == 1, row
            assert row["min_event"] == 1 and row["max_event"] == 1, row
        good_created = await connection.fetchval(
            "SELECT count(*) FROM runner.session_events "
            "WHERE event_id = 1 AND event_type = 'SESSION_CREATED' AND visibility = 'ADMIN'"
        )
        assert good_created == len(session_ids)
        return session_ids


def test_connection_cuts_return_only_clean_responses_and_leave_no_partial_sessions(
    api_client: httpx.Client,
    api_server: support.ApiServer,
    db_urls: DatabaseUrls,
) -> None:
    vehicle = support.seeded_vehicle(api_client)
    scenario_id = support.scenario_id_by_slug(api_client, "healthy")
    baseline = support.create_session(api_client, vehicle["id"], scenario_id)
    payload = {
        "vehicle_id": vehicle["id"],
        "scenario_id": scenario_id,
        "target_version": "SYN-1.5.0",
        "seed": 21,
    }

    def post_loop() -> list[httpx.Response | Exception]:
        outcomes: list[httpx.Response | Exception] = []
        for _ in range(8):
            try:
                outcomes.append(
                    httpx.post(f"{api_server.api_url}/sessions", json=payload, timeout=30.0)
                )
            except httpx.HTTPError as exc:  # surfaced as a failure below
                outcomes.append(exc)
            time.sleep(0.03)
        return outcomes

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(post_loop) for _ in range(2)]
        for _ in range(8):
            _run(_terminate_role_backends(db_urls.admin_dsn, ROLES))
            time.sleep(0.06)
        outcomes: list[httpx.Response | Exception] = []
        for future in futures:
            outcomes.extend(future.result(timeout=90))

    accepted_ids: set[str] = set()
    for outcome in outcomes:
        assert isinstance(outcome, httpx.Response), f"client-side failure: {outcome!r}"
        if outcome.status_code == 201:
            body = outcome.json()
            assert set(body) == support.SESSION_FIELDS
            assert body["runner_state"] == "CREATED"
            accepted_ids.add(body["id"])
        elif outcome.status_code == 500:
            assert_error(outcome, 500, "INTERNAL_ERROR")
        elif outcome.status_code == 503:
            assert_error(outcome, 503, "DATABASE_UNAVAILABLE")
        else:
            raise AssertionError(f"unexpected status {outcome.status_code}: {outcome.text[:300]}")

    assert wait_for_ready(api_server.base_url, expected_status=200, timeout=30.0)
    session_ids = _run(_session_invariants(db_urls))
    assert baseline["id"] in session_ids
    assert accepted_ids <= session_ids, (
        f"201 responses not persisted: {sorted(accepted_ids - session_ids)}"
    )

    listed = api_client.get("/sessions", params={"limit": 200})
    assert listed.status_code == 200
    assert len(listed.json()["items"]) == len(session_ids)
    assert api_client.get("/health/ready").status_code == 200


def test_sixty_concurrent_reads_use_at_most_twenty_five_connections(
    api_client: httpx.Client,
    api_server: support.ApiServer,
    db_urls: DatabaseUrls,
) -> None:
    vehicle = support.create_vehicle(api_client)
    scenario_id = support.scenario_id_by_slug(api_client, "healthy")
    session = support.create_session(api_client, vehicle["id"], scenario_id)

    paths = (
        ["/sessions"] * 20
        + [f"/sessions/{session['id']}"] * 10
        + ["/vehicles"] * 15
        + ["/scenarios"] * 15
    )
    assert len(paths) == 60

    async def scenario() -> tuple[int, int, list[httpx.Response]]:
        admin = await asyncpg.connect(db_urls.admin_dsn, timeout=15)
        executor = concurrent.futures.ThreadPoolExecutor(max_workers=60)
        try:
            loop = asyncio.get_running_loop()
            futures = [
                loop.run_in_executor(
                    executor,
                    functools.partial(httpx.get, api_server.api_url + path, timeout=60.0),
                )
                for path in paths
            ]

            async def count_connections() -> int:
                return int(
                    await admin.fetchval(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE datname = $1 AND usename = ANY($2::text[])",
                        db_urls.database,
                        list(ROLES),
                    )
                )

            peak = 0
            while not all(future.done() for future in futures):
                peak = max(peak, await count_connections())
                await asyncio.sleep(0.01)
            responses = list(await asyncio.gather(*futures))
            final_count = await count_connections()
            return peak, final_count, responses
        finally:
            executor.shutdown(wait=True)
            await admin.close()

    peak, final_count, responses = _run(scenario())
    failures = [
        (response.status_code, response.text[:200])
        for response in responses
        if response.status_code != 200
    ]
    assert not failures, failures
    for path, response in zip(paths, responses, strict=True):
        body = response.json()
        if path == f"/sessions/{session['id']}":
            assert set(body) == support.SESSION_FIELDS
        else:
            assert set(body) == {"items", "next_cursor"}
    assert peak <= 25, f"peak database connections {peak} exceeds 25"
    assert final_count <= 25, f"idle database connections {final_count} exceeds 25"
    assert peak > 0

    # Every response was read with one of the two bounded pools.
    assert api_client.get("/health/ready").status_code == 200


# --------------------------------------------------------------------------------------
# An update without the `seed` step
# --------------------------------------------------------------------------------------

OLD_RELEASE = "v0.2.0-beta.1"
SEED_STEP = "python -m ota_sim.manage seed"


def _old_release(target: pathlib.Path, release: str = OLD_RELEASE) -> pathlib.Path:
    """The released code itself, so that its own commands make the old database."""

    archive = subprocess.run(
        ["git", "archive", "--format=tar", release, "backend", "alembic.ini"],
        cwd=support.REPO_ROOT,
        capture_output=True,
        timeout=60,
    )
    assert archive.returncode == 0, (
        f"this test needs {release}; in a shallow clone run `git fetch --depth 1 origin {release}`"
    )
    with tarfile.open(fileobj=io.BytesIO(archive.stdout)) as tar:
        tar.extractall(target, filter="data")
    return target


# A coverage run measures every child process that inherits one of these.  The old release
# is not the source of this project, and its folder is gone when the report is made.
COVERAGE_IN_CHILDREN = ("COVERAGE_PROCESS_CONFIG", "COVERAGE_PROCESS_START")


def _run_old(root: pathlib.Path, urls: DatabaseUrls, *arguments: str) -> subprocess.Popen[bytes]:
    env = support.manage_env(urls) | {"PYTHONPATH": str(root / "backend")}
    for name in COVERAGE_IN_CHILDREN:
        env.pop(name, None)
    return subprocess.Popen(
        [sys.executable, *arguments],
        cwd=root,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def _stored_times(urls: DatabaseUrls) -> dict[str, int]:
    async def scenario() -> dict[str, int]:
        async with connected(urls.owner_dsn) as connection:
            rows = await connection.fetch("SELECT session_id, sim_ms FROM runner.runner_states")
            return {str(row["session_id"]): row["sim_ms"] for row in rows}

    return asyncio.run(scenario())


@contextlib.contextmanager
def _old_backend(root: pathlib.Path, urls: DatabaseUrls) -> Iterator[httpx.Client]:
    """The server of the old release, for as long as it is needed."""

    port = support.free_port()
    server = _run_old(
        root,
        urls,
        "-m",
        "uvicorn",
        "ota_sim.api.app:app",
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
    )
    try:
        base = f"http://127.0.0.1:{port}"
        wait_for_ready(base, expected_status=200, timeout=50)
        with httpx.Client(base_url=base + support.API_PREFIX, timeout=30) as client:
            yield client
    finally:
        server.terminate()
        server.wait(timeout=20)


def _old_sessions(root: pathlib.Path, urls: DatabaseUrls) -> dict[str, str]:
    """One finished session and one that was never started, made by the old backend."""

    with _old_backend(root, urls) as client:
        vehicle = support.seeded_vehicle(client)["id"]
        scenario = support.scenario_id_by_slug(client, "actual_stall")
        body = {"vehicle_id": vehicle, "scenario_id": scenario, "target_version": "SYN-1.5.0"}
        ids = {}
        for name, speed in (("finished", "instant"), ("created", 60)):
            created = client.post("/sessions", json=body | {"speed": speed})
            assert created.status_code == 201, created.text
            ids[name] = created.json()["id"]
        assert client.post(f"/sessions/{ids['finished']}/start").status_code == 200
        deadline = time.monotonic() + 30
        while client.get(f"/sessions/{ids['finished']}").json()["runner_state"] != "FINISHED":
            assert time.monotonic() < deadline, "the old session did not finish"
            time.sleep(0.1)
    return ids


def _what_is_stored(client: httpx.Client, session_id: str) -> dict[str, object]:
    session = client.get(f"/sessions/{session_id}")
    events = client.get(f"/sessions/{session_id}/events", params={"limit": 200})
    report = client.get(f"/sessions/{session_id}/report")
    page = client.get(f"/sessions/{session_id}/report", params={"format": "html"})
    assert [r.status_code for r in (session, events, report, page)] == [200] * 4
    assert events.json()["next_cursor"] is None
    # The report names the moment at which it was made; everything else is its content.
    return {
        "session": session.json(),
        "events": events.json()["items"],
        "report": report.json()["content"],
        "report_hash": report.json()["content_sha256"],
    }


def test_an_update_without_seed_is_noticed_and_seed_repairs_it_without_a_restart(
    db_urls: DatabaseUrls, tmp_path: pathlib.Path
) -> None:
    urls = db_urls.with_database(support.derived_database_name(db_urls, "old_release"))
    support.drop_database(db_urls, urls.database)
    server = None
    try:
        old = _old_release(tmp_path / "old")
        for command in ("bootstrap", "migrate", "seed"):
            assert _run_old(old, urls, "-m", "ota_sim.manage", command).wait(120) == 0, command
        measured = _run_old(old, urls, "-c", "import sys; sys.exit('coverage' in sys.modules)")
        assert measured.wait(30) == 0, "a coverage run would measure the old release"
        ids = _old_sessions(old, urls)

        migrated = support.run_manage("migrate", urls)
        assert migrated.returncode == 0, migrated.stderr
        server = support.start_api_server(urls, tmp_path / "server.log", wait_ready=False)
        with httpx.Client(base_url=server.api_url, timeout=30) as client:
            before = {name: _what_is_stored(client, session) for name, session in ids.items()}
            stored = support.snapshot_database(urls)

            vehicle = support.seeded_vehicle(client)["id"]
            scenario = support.scenario_id_by_slug(client, "healthy")
            session = {"vehicle_id": vehicle, "scenario_id": scenario} | {
                "target_version": "SYN-1.5.0"
            }
            key = {"Idempotency-Key": str(uuid.uuid4())}

            def ask() -> list[httpx.Response]:
                return [
                    client.get("/health/ready"),
                    client.post("/sessions", json=session),
                    client.post("/comparisons/50", json={"speed": 60}, headers=key),
                ]

            wait_for_ready(
                server.base_url, expected_status=503, expected_code=MISSING_POLICY, timeout=5
            )
            for answer in ask():
                assert SEED_STEP in assert_error(answer, 503, MISSING_POLICY)["message"]
            assert support.snapshot_database(urls) == stored, "a refused request stored something"
            assert before == {name: _what_is_stored(client, one) for name, one in ids.items()}
            # A session names its own policy, so starting an old one needs no new row.
            started = client.post(f"/sessions/{ids['created']}/start")
            assert started.status_code == 200, started.text
            assert client.post(f"/sessions/{ids['created']}/cancel").status_code == 200
            assert _what_is_stored(client, ids["finished"]) == before["finished"]

            seeded = support.run_manage("seed", urls)
            assert seeded.returncode == 0, seeded.stderr
            assert [answer.status_code for answer in ask()] == [200, 201, 201]
            assert _what_is_stored(client, ids["finished"]) == before["finished"]
    finally:
        if server is not None:
            server.stop()
        support.drop_database(db_urls, urls.database)


@pytest.mark.parametrize(
    ("release", "policy"),
    [
        (OLD_RELEASE, load_policy_v1()),
        # v0.2.0-beta.2
        ("674c800476ae6657832104be4b2734e3330b146a", load_policy_v1_1()),
    ],
    ids=["beta.1", "beta.2"],
)
def test_sessions_of_an_older_release_go_on_and_keep_what_they_have(
    db_urls: DatabaseUrls, tmp_path: pathlib.Path, release: str, policy: DiagnosticPolicy
) -> None:
    urls = db_urls.with_database(support.derived_database_name(db_urls, "older_evidence"))
    support.drop_database(db_urls, urls.database)
    server = None
    stall = ("DOWNLOAD_STALLED", "FINDING_OPENED", None)

    def opening(session_id: str) -> tuple[dict[str, Any], list[Any], list[Any]]:
        finding, reports = support.stored_evidence(urls, session_id)
        entry = finding["evidence_history"][0]
        named = [r for r in reports if r.source_sequence in entry["sample_refs"]]
        return finding, reports, named

    try:
        old = _old_release(tmp_path / "old", release)
        for command in ("bootstrap", "migrate", "seed"):
            assert _run_old(old, urls, "-m", "ota_sim.manage", command).wait(120) == 0, command
        # The bytes stand still at 440 s, the stall opens at 560 s and fails at 740 s.  When
        # the old server ends, one session is between the first two and one between the last.
        # A busy computer can miss that; then two other sessions begin.
        for _ in range(8):
            with _old_backend(old, urls) as client:
                opened = support.start_scenario(client, "actual_stall", speed=60)
                support.wait_for_sim_ms(client, opened, 140_000)
                inside = support.start_scenario(client, "actual_stall", speed=60)
                support.wait_for_sim_ms(client, inside, 470_000)
            times = _stored_times(urls)
            if 600_000 <= times[opened] < 700_000 and 460_000 <= times[inside] < 560_000:
                break
        else:
            raise AssertionError("the old server never ended at the right time")
        before, _, named = opening(opened)
        # The reports that the old release chose do not carry the stall.
        assert before["status"] == "OPEN"
        assert not follows(*stall, named, 560_000, policy)[0]

        for command in ("migrate", "seed"):
            assert support.run_manage(command, urls).returncode == 0
        server = support.start_api_server(urls, tmp_path / "server.log")
        with httpx.Client(base_url=server.api_url, timeout=30) as client:
            assert support.stored_evidence(urls, opened)[0] == before, "an update rewrote it"
            for session_id in (opened, inside):
                stands = client.get(f"/sessions/{session_id}").json()
                assert stands["runner_state"] == "RESTART_PAUSED"
            # At 1x it has 40 s and more until its end.
            slow = client.patch(f"/sessions/{opened}/speed", json={"speed": 1})
            assert slow.status_code == 200, slow.text
            assert client.post(f"/sessions/{opened}/resume").status_code == 200
            deadline = time.monotonic() + 30
            while (now := opening(opened)[0])["last_seen_sim_ms"] == before["last_seen_sim_ms"]:
                assert time.monotonic() < deadline, "the old finding was not evaluated again"
                time.sleep(0.1)
            assert client.post(f"/sessions/{opened}/pause").status_code == 200
            support.finish_at_once(client, inside)
            # The answers of both can be read, old and new entries side by side.
            for session_id in (opened, inside):
                assert client.get(f"/sessions/{session_id}/diagnostics").status_code == 200
                assert client.get(f"/sessions/{session_id}/report").status_code == 200
        # The open finding goes on with reports that carry it; its history is as it was.
        assert now["evidence_history"] == before["evidence_history"]
        assert now["status"] == "OPEN"
        reports = support.stored_evidence(urls, opened)[1]
        present = [r for r in reports if r.source_sequence in now["sample_refs"]]
        assert follows(*stall, present, now["last_seen_sim_ms"], policy)[0]
        assert now["compared_values"]["reports_in_window"] > len(present) == 16
        # Paused before the finding, resumed after the update: the whole entry is new.
        finding, reports, named = opening(inside)
        entry = finding["evidence_history"][0]
        assert entry["sim_ms"] == 560_000
        assert follows(*stall, named, 560_000, policy)[0]
        refs, values = entry["sample_refs"], entry["compared_values"]
        assert in_place(*stall, refs, values, reports, 560_000, policy, None) == []
    finally:
        if server is not None:
            server.stop()
        support.drop_database(db_urls, urls.database)


@pytest.mark.parametrize("release", ["beta.1", "beta.2"])
def test_the_report_of_an_older_session_keeps_its_policy_timeline_and_limits(
    db_urls: DatabaseUrls, tmp_path: pathlib.Path, release: str
) -> None:
    """A silence that recovered, told by the new program as the old one stored it."""

    commit, policy = {
        "beta.1": (OLD_RELEASE, load_policy_v1()),
        "beta.2": ("674c800476ae6657832104be4b2734e3330b146a", load_policy_v1_1()),
    }[release]
    urls = db_urls.with_database(support.derived_database_name(db_urls, "older_report"))
    support.drop_database(db_urls, urls.database)
    server = None
    try:
        old = _old_release(tmp_path / "old", commit)
        for command in ("bootstrap", "migrate", "seed"):
            assert _run_old(old, urls, "-m", "ota_sim.manage", command).wait(120) == 0, command
        with _old_backend(old, urls) as client:
            session = support.start_scenario(client, "missing_telemetry_recovery", speed="instant")
            support.wait_for_sim_ms(client, session, 1_095_000)
            path = f"/sessions/{session}/report"
            before = client.get(path).json() if release == "beta.2" else None
        stored, _ = support.stored_evidence(urls, session)

        for command in ("migrate", "seed"):
            assert support.run_manage(command, urls).returncode == 0
        server = support.start_api_server(urls, tmp_path / "server.log")
        with httpx.Client(base_url=server.api_url, timeout=30) as client:
            report = client.get(path).json()
            page = client.get(path, params={"format": "html"}).text
            listed = client.get("/sessions").json()["items"]
    finally:
        if server is not None:
            server.stop()
        support.drop_database(db_urls, urls.database)

    content = report["content"]
    if before is not None:
        # The old server had reports itself: the same content, to the last character.
        assert content == before["content"]
        assert report["content_sha256"] == before["content_sha256"]
    assert [one["id"] for one in listed] == [session]
    assert listed[0]["observed_outcome"] == "COMPLETED"
    assert content["policy"]["version"] == policy.version
    assert content["policy"]["hash"] == policy.policy_hash
    assert content["policy"]["parameters"]["download_stalled_after_ms"] == 120_000
    (finding,) = content["findings"]
    assert finding["code"] == "TELEMETRY_STALE"
    assert finding["uncertainty"] == policy.rule("TELEMETRY_STALE").uncertainty
    assert [e["phase"] for e in finding["evidence_history"]] == [
        "FINDING_OPENED",
        "FINDING_RECOVERED",
    ]
    assert [e["sample_refs"] for e in finding["evidence_history"]] == [
        e["sample_refs"] for e in stored["evidence_history"]
    ]
    assert finding["resolved_sim_ms"] == 695_000
    times = [entry["sim_ms"] for entry in content["timeline"]]
    assert times == sorted(times) and times[-1] == 1_095_000
    for text in (*content["limitations"], policy.version, report["content_sha256"]):
        assert html.escape(text) in page, text


def test_missing_database_setting_stops_startup_and_names_the_variable(
    db_urls: DatabaseUrls,
) -> None:
    for variable in ("OTA_TECHNICIAN_DATABASE_URL", "OTA_DATABASE_URL"):
        env = support.manage_env(db_urls)
        env.pop(variable)
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "uvicorn",
                "ota_sim.api.app:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(support.free_port()),
            ],
            cwd=support.REPO_ROOT,
            env=env,
            capture_output=True,
            text=True,
            timeout=40,
        )
        output = result.stdout + result.stderr
        assert result.returncode != 0, (variable, output[-500:])
        assert variable in output, (variable, output[-800:])
        for password in (
            db_urls.owner.password,
            db_urls.app.password,
            db_urls.technician.password,
        ):
            assert password and password not in output, (
                f"a database password leaked while reporting {variable}"
            )


def test_server_log_has_no_secret_or_sql_from_startup_and_errors(
    api_server: support.ApiServer, db_urls: DatabaseUrls
) -> None:
    # Force a few error paths, then inspect everything the server has logged.
    for path in ("/not-a-route", "/api/v1/sessions/not-a-uuid"):
        httpx.get(api_server.base_url + path, timeout=10.0)
    time.sleep(0.25)
    log = api_server.read_log()
    for password in (
        db_urls.owner.password,
        db_urls.app.password,
        db_urls.technician.password,
    ):
        assert password and password not in log
    for fragment in ("postgresql://", "postgresql+asyncpg://", "SELECT ", "INSERT "):
        assert fragment not in log, fragment
    assert "Traceback" not in log
    assert "X-Request-ID" not in log


@pytest.fixture
def own_urls(db_urls: DatabaseUrls) -> Iterator[DatabaseUrls]:
    """A database of its own: only one server at a time may run the sessions of one."""

    database = support.derived_database_name(db_urls, "log_file")
    support.drop_database(db_urls, database)
    try:
        support.bootstrap_session_database(db_urls.with_database(database))
        yield db_urls.with_database(database)
    finally:
        support.drop_database(db_urls, database)


def test_the_log_file_has_every_line_of_the_terminal_and_nothing_else(
    own_urls: DatabaseUrls, tmp_path: pathlib.Path
) -> None:
    terminal = tmp_path / "terminal.log"
    log_file = tmp_path / "file.log"
    extra_env = {"OTA_LOG_FILE": str(log_file)}
    marker = "marker-in-a-query"

    async def rename(old: str, new: str) -> None:
        async with support.connected(own_urls.owner_dsn) as owner:
            await owner.execute(f"ALTER VIEW technician.{old} RENAME TO {new}")

    server = support.start_api_server(own_urls, terminal, extra_env=extra_env)
    try:
        with httpx.Client(base_url=server.api_url, timeout=30.0) as client:
            vehicle = support.create_vehicle(client)
            scenario = support.scenario_id_by_slug(client, "healthy")
            session = support.create_session(client, vehicle["id"], scenario, speed=1)
            assert client.post(f"/sessions/{session['id']}/start").status_code == 200
            assert client.get("/vehicles", params={"cursor": marker}).status_code == 422
            # One line of the API's own logger: a read that fails inside the server.
            asyncio.run(rename("vehicles", "vehicles_away"))
            try:
                assert client.get("/vehicles", params={"limit": 7}).status_code >= 500
            finally:
                asyncio.run(rename("vehicles_away", "vehicles"))
        # One line of the runner: the next server pauses the session that was running.
        assert server.process is not None
        server.process.kill()
        server.process.wait(timeout=10.0)
        server.stop()
        server = support.start_api_server(own_urls, terminal, extra_env=extra_env)
    finally:
        server.stop()

    shown = [re.sub(r"^[A-Z]+: +", "", line) for line in terminal.read_text().splitlines()]
    stamped = re.compile(
        r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z (?:INFO|WARNING|ERROR|CRITICAL) (.*)"
    )
    kept = [stamped.fullmatch(line) for line in log_file.read_text(encoding="ascii").splitlines()]
    assert all(kept)
    assert [match[1] for match in kept if match] == shown
    for expected in ("Started server process", "request failed request_id=", "runner: paused "):
        assert any(line.startswith(expected) for line in shown), (expected, shown)
    whole = log_file.read_text()
    assert marker not in whole and "limit=7" not in whole and "GET " not in whole
    for role in (own_urls.owner, own_urls.app, own_urls.technician):
        assert role.password and role.password not in whole
