"""Prepare the database for the containers, then end.

Runs ``bootstrap``, ``migrate`` and ``seed`` once, in that order.  This is the only step that
knows the administrator and the owner password; the running backend never gets them.  All
three can run again on a database that is in use: they change no session.

Every failure is one line without a password, and the exit status is 1.  Compose then does
not start the backend.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys

import asyncpg

from ota_sim import manage

EXPECTED_MAJOR = 16
PASSWORD_NAMES = (
    "OTA_DB_ADMIN_PASSWORD",
    "OTA_DB_OWNER_PASSWORD",
    "OTA_DB_APP_PASSWORD",
    "OTA_DB_TECHNICIAN_PASSWORD",
)
# The passwords become part of addresses in compose.yaml, which cannot encode them.
PASSWORD_PATTERN = re.compile(r"[A-Za-z0-9._~-]+")


class PrepareError(RuntimeError):
    """A message for the person at the terminal; it never contains a password."""


def check_passwords() -> None:
    for name in PASSWORD_NAMES:
        value = os.environ.get(name, "")
        if not value:
            raise PrepareError(f"{name} is missing")
        if not PASSWORD_PATTERN.fullmatch(value):
            raise PrepareError(
                f"{name} may contain only letters, digits and . _ ~ -  "
                "(it becomes part of a database address)"
            )


async def ask(env_name: str, *queries: str) -> list[object]:
    """Run queries that return one value each."""

    url = os.environ[env_name].replace("postgresql+asyncpg://", "postgresql://", 1)
    connection = await asyncpg.connect(url, timeout=10)
    try:
        return [await connection.fetchval(query) for query in queries]
    finally:
        await connection.close()


async def check_server() -> None:
    try:
        version, number = await ask(
            manage.BOOTSTRAP_URL_ENV,
            "SHOW server_version",
            "SELECT current_setting('server_version_num')::int",
        )
    except asyncpg.InvalidPasswordError:
        raise PrepareError(
            "the database refuses OTA_DB_ADMIN_PASSWORD. The data volume keeps the "
            "administrator password of its first start; use that one, or see "
            "'A password does not fit' in docs/containers.md"
        ) from None
    except (OSError, TimeoutError, asyncpg.PostgresError) as error:
        raise PrepareError(f"the database does not answer ({type(error).__name__})") from None
    if int(str(number)) // 10000 != EXPECTED_MAJOR:
        raise PrepareError(f"PostgreSQL {EXPECTED_MAJOR} is expected, found {version}")
    print(f"prepare-database: PostgreSQL {version}", flush=True)


def main() -> int:
    try:
        check_passwords()
        asyncio.run(check_server())
        for command in ("bootstrap", "migrate", "seed"):
            if manage.main([command]) != 0:
                raise PrepareError(f"{command} failed, the backend is not started")
        (sessions,) = asyncio.run(
            ask(manage.MIGRATION_URL_ENV, "SELECT count(*) FROM runner.update_sessions")
        )
    except PrepareError as error:
        print(f"prepare-database: {error}", file=sys.stderr, flush=True)
        return 1
    print(f"prepare-database: done, {sessions} stored sessions in this volume", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
