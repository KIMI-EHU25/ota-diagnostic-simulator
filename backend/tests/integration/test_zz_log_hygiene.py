"""Run last (``test_zz_``): the whole accumulated server log must be free of secrets.

The isolation tests write unique markers into private columns and events; any marker in
this log, any configured password, SQL text or a traceback would violate the log rule.
"""

from __future__ import annotations

import time

import httpx
import pytest

from . import support
from .support import DatabaseUrls

pytestmark = pytest.mark.integration


def test_accumulated_server_log_contains_no_marker_password_sql_or_traceback(
    api_server: support.ApiServer, db_urls: DatabaseUrls
) -> None:
    # Make sure the last request's logging has been flushed, and the server is alive.
    assert httpx.get(api_server.api_url + "/health/live", timeout=10.0).status_code == 200
    time.sleep(0.35)
    log = api_server.read_log()
    assert log.strip(), "the server wrote no log at all; the hygiene check would be vacuous"

    # In a full run the isolation and rollback tests have already registered markers;
    # when this file is run alone the list is empty and the check is limited to secrets
    # and SQL.  The isolation test also scans the log itself right after writing markers.
    marker_hits = [marker for marker in support.MARKERS if marker in log]
    assert not marker_hits, f"private markers reached the server log: {marker_hits}"

    for password in (
        db_urls.owner.password,
        db_urls.app.password,
        db_urls.technician.password,
    ):
        assert password and password not in log, "a configured password reached the server log"

    for fragment in (
        "postgresql+asyncpg",
        "postgresql://",
        "Traceback",
        "SELECT ",
        "INSERT ",
        "UPDATE ",
        "DELETE ",
        "pw_",
    ):
        assert fragment not in log, f"{fragment!r} reached the server log"

    assert api_server.process is not None and api_server.process.poll() is None
    assert httpx.get(api_server.api_url + "/health/ready", timeout=20.0).status_code == 200
