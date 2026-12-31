"""Fixtures for the PostgreSQL-backed integration tests.

Collection is database-free: every connection and subprocess starts inside a fixture, and
the ASGI application is never imported in this process.  The tests require the four
``OTA_*`` URLs exported by ``scripts/test-db.sh`` (or by the CI PostgreSQL service),
fail (never skip) when one is missing or the database is unreachable, and refuse any
target database whose name does not end in ``_test``.

The session fixture bootstraps, migrates and seeds the configured database.  Before every
test the data tables are truncated as the owner and the version-1 seed is re-applied, so
each test starts from the same baseline without touching the schema revision.
"""

from __future__ import annotations

import pathlib
from collections.abc import Iterator

import httpx
import pytest

from . import support

INTEGRATION_DIR = pathlib.Path(__file__).resolve().parent
INTEGRATION_MARKER = "integration"


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line(
        "markers",
        "integration: requires a disposable PostgreSQL database via the OTA_* URLs",
    )
    config.addinivalue_line(
        "markers",
        "runner_process: long real-process kill, restart and database-crash recovery tests",
    )


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    for item in items:
        path = pathlib.Path(str(item.path)).resolve()
        if path.is_relative_to(INTEGRATION_DIR):
            item.add_marker(pytest.mark.integration)


@pytest.fixture(scope="session")
def db_urls() -> support.DatabaseUrls:
    try:
        return support.load_database_urls()
    except support.IntegrationSetupError as exc:
        pytest.fail(str(exc), pytrace=False)


@pytest.fixture(scope="session", autouse=True)
def database_ready(db_urls: support.DatabaseUrls) -> Iterator[support.DatabaseUrls]:
    try:
        support.bootstrap_session_database(db_urls)
    except Exception as exc:
        pytest.fail(f"cannot prepare the integration database: {exc}", pytrace=False)
    yield db_urls


@pytest.fixture(autouse=True)
def clean_database(db_urls: support.DatabaseUrls, database_ready: support.DatabaseUrls) -> None:
    """Reset every data row and reseed before each test."""

    try:
        support.reset_database(db_urls)
    except Exception as exc:
        pytest.fail(f"cannot reset the integration database: {exc}", pytrace=False)


@pytest.fixture(scope="session")
def api_server(
    db_urls: support.DatabaseUrls,
    database_ready: support.DatabaseUrls,
    tmp_path_factory: pytest.TempPathFactory,
) -> Iterator[support.ApiServer]:
    log_path = tmp_path_factory.mktemp("ota-api-server") / "server.log"
    try:
        # The log file is on for this server, so the last test can read all of it.
        server = support.start_api_server(
            db_urls, log_path, extra_env={"OTA_LOG_FILE": str(log_path.with_name("file.log"))}
        )
    except Exception as exc:
        pytest.fail(f"the API server could not start: {exc}", pytrace=False)
    yield server
    server.stop()


@pytest.fixture
def api_client(api_server: support.ApiServer) -> Iterator[httpx.Client]:
    with httpx.Client(base_url=api_server.api_url, timeout=30.0) as client:
        yield client


@pytest.fixture
def server_log(api_server: support.ApiServer) -> str:
    return api_server.read_log()
