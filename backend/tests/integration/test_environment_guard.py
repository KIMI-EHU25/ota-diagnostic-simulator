"""The integration environment guard: refuse non-test databases and missing settings."""

from __future__ import annotations

import pytest
from sqlalchemy.engine import make_url

from . import support
from .support import DatabaseUrls

pytestmark = pytest.mark.integration

TARGET_VARIABLES = (
    "OTA_MIGRATION_DATABASE_URL",
    "OTA_DATABASE_URL",
    "OTA_TECHNICIAN_DATABASE_URL",
)


def _with_target_database(db_urls: DatabaseUrls, name: str) -> dict[str, str]:
    env = db_urls.raw_env()
    for variable in TARGET_VARIABLES:
        env[variable] = (
            make_url(env[variable]).set(database=name).render_as_string(hide_password=False)
        )
    return env


def test_target_database_must_end_in_test(db_urls: DatabaseUrls) -> None:
    for name in ("ota_integration_prod", "ota_integration_test2", "postgres"):
        with pytest.raises(support.IntegrationSetupError) as excinfo:
            support.load_database_urls(_with_target_database(db_urls, name))
        message = str(excinfo.value)
        assert "refusing" in message and "_test" in message, message


def test_guard_refuses_a_mismatched_target_database_or_role(db_urls: DatabaseUrls) -> None:
    env = db_urls.raw_env()
    env["OTA_DATABASE_URL"] = (
        make_url(env["OTA_DATABASE_URL"])
        .set(database="ota_somewhere_else_test")
        .render_as_string(hide_password=False)
    )
    with pytest.raises(support.IntegrationSetupError, match="same host, port and database"):
        support.load_database_urls(env)

    env = db_urls.raw_env()
    env["OTA_TECHNICIAN_DATABASE_URL"] = (
        make_url(env["OTA_TECHNICIAN_DATABASE_URL"])
        .set(username="ota_app")
        .render_as_string(hide_password=False)
    )
    with pytest.raises(support.IntegrationSetupError, match="must use role ota_technician"):
        support.load_database_urls(env)


def test_guard_refuses_bootstrap_pointing_at_the_test_database(db_urls: DatabaseUrls) -> None:
    env = db_urls.raw_env()
    env["OTA_BOOTSTRAP_DATABASE_URL"] = (
        make_url(env["OTA_BOOTSTRAP_DATABASE_URL"])
        .set(database=db_urls.database)
        .render_as_string(hide_password=False)
    )
    with pytest.raises(support.IntegrationSetupError, match="administrative database"):
        support.load_database_urls(env)

    env = db_urls.raw_env()
    env["OTA_BOOTSTRAP_DATABASE_URL"] = (
        make_url(env["OTA_BOOTSTRAP_DATABASE_URL"])
        .set(database="template1")
        .render_as_string(hide_password=False)
    )
    with pytest.raises(support.IntegrationSetupError, match="administrative database"):
        support.load_database_urls(env)


def test_missing_environment_is_an_error_not_a_skip() -> None:
    with pytest.raises(support.IntegrationSetupError) as excinfo:
        support.load_database_urls({})
    message = str(excinfo.value)
    for variable in support.ENV_NAMES:
        assert variable in message, (variable, message)
    assert "fail" in message and "skip" in message

    partial = {name: "postgresql+asyncpg://u:p@127.0.0.1:1/db_test" for name in support.ENV_NAMES}
    partial.pop("OTA_TECHNICIAN_DATABASE_URL")
    with pytest.raises(support.IntegrationSetupError) as excinfo:
        support.load_database_urls(partial)
    assert "OTA_TECHNICIAN_DATABASE_URL" in str(excinfo.value)
