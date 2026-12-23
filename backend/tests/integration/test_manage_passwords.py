"""Bootstrap passwords with SQL-significant characters and safe failure output.

Every password that PostgreSQL accepts must work in ``bootstrap``: a quote, a space
followed by a colon, a percent sign, a backslash, a dollar sign, a double quote and a
non-ASCII letter. A failed command prints the error kind and SQLSTATE only; it never
prints a statement, a bind parameter or a driver message.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import hashlib
import hmac
import re
import socket
from urllib.parse import quote

import asyncpg
import pytest
from sqlalchemy.engine import URL

from . import support
from .support import DatabaseUrls, connected

pytestmark = pytest.mark.integration

ROLES = ("ota_owner", "ota_app", "ota_technician")
SQLSTATE_LINE = re.compile(r"^bootstrap failed: [A-Za-z_][A-Za-z0-9_]* \(SQLSTATE [0-9A-Z]{5}\)$")
ANY_FAILURE_LINE = re.compile(
    r"^bootstrap failed: [A-Za-z_][A-Za-z0-9_]*( \(SQLSTATE [0-9A-Z]{5}\))?$"
)

SPECIAL_PASSWORDS = (
    ("quote", "it's"),
    ("space-colon", "a :b"),
    ("percent", "p%ss"),
    ("backslash", "back\\slash"),
    ("dollar", "dollar$ign"),
    ("double-quote", 'dou"ble'),
    ("non-ascii", "pässwörd"),
    ("all-specials", "it's : % \\ $ \" ü"),
    ("tag-suffix", "x$ota_password"),
    ("tag-part-suffix", "x$ota_pass"),
    ("tag-underscore-suffix", "x$ota_password_"),
    ("dollar-suffix", "ends_with_dollar$"),
    ("tag-inside-and-suffix", "x$ota_password$y$ota_password_"),
)
PASSWORD_IDS = [tag for tag, _ in SPECIAL_PASSWORDS]
PASSWORD_VALUES = [password for _, password in SPECIAL_PASSWORDS]


def _run(coroutine):
    return asyncio.run(coroutine)


def _urls_with_password(db_urls: DatabaseUrls, database: str, password: str) -> DatabaseUrls:
    base = db_urls.with_database(database)
    return DatabaseUrls(
        bootstrap=base.bootstrap,
        owner=base.owner.set(password=password),
        app=base.app.set(password=password),
        technician=base.technician.set(password=password),
    )


def _lines(result) -> list[str]:
    return [line for line in (result.stdout + "\n" + result.stderr).splitlines() if line.strip()]


def _encoded_password(url) -> str:
    rendered = url.render_as_string(hide_password=False)
    return rendered.split("://", 1)[1].split("@", 1)[0].split(":", 1)[1]


def _leak_forms(urls: DatabaseUrls) -> tuple[str, ...]:
    """Every spelling of a password that must not appear in command output."""

    values: list[str] = []
    for url in (urls.bootstrap, urls.owner, urls.app, urls.technician):
        if not url.password:
            continue
        password = str(url.password)
        values.extend(
            (
                password,
                password.replace("'", "''"),
                _encoded_password(url),
                url.render_as_string(hide_password=False),
            )
        )
    return tuple(dict.fromkeys(values))


def _clean_success(result, urls: DatabaseUrls, command: str) -> str:
    assert result.returncode == 0, (
        f"manage {command} exited {result.returncode}: {(result.stderr or result.stdout)[-1000:]}"
    )
    lines = _lines(result)
    assert len(lines) == 1, f"manage {command} did not print exactly one line: {lines}"
    output = result.stdout + result.stderr
    assert "Traceback" not in output
    for leak in _leak_forms(urls):
        assert leak not in output, f"manage {command} leaked a password form"
    return lines[0]


def _scram_matches(stored: str, password: str) -> bool:
    """True when PostgreSQL's stored SCRAM-SHA-256 verifier was made from ``password``."""

    try:
        scheme, rest = stored.split("$", 1)
        if scheme != "SCRAM-SHA-256":
            return False
        iteration_salt, keys = rest.split("$")
        iterations, salt_b64 = iteration_salt.split(":")
        stored_key_b64, server_key_b64 = keys.split(":")
        salt = base64.b64decode(salt_b64)
        salted = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, int(iterations))
    except (ValueError, TypeError):
        return False
    client_key = hmac.new(salted, b"Client Key", hashlib.sha256).digest()
    server_key = hmac.new(salted, b"Server Key", hashlib.sha256).digest()
    return (
        base64.b64encode(hashlib.sha256(client_key).digest()).decode() == stored_key_b64
        and base64.b64encode(server_key).decode() == server_key_b64
    )


async def _role_verifiers(urls: DatabaseUrls) -> dict[str, str]:
    async with connected(urls.admin_dsn) as connection:
        rows = await connection.fetch(
            "SELECT rolname, rolpassword FROM pg_authid WHERE rolname = ANY($1::text[])",
            list(ROLES),
        )
    return {str(row["rolname"]): str(row["rolpassword"]) for row in rows}


async def _view_counts(urls: DatabaseUrls) -> dict[str, int]:
    counts: dict[str, int] = {}
    for role, url in (("app", urls.app), ("technician", urls.technician)):
        connection = await asyncpg.connect(
            host=str(url.host),
            port=int(url.port or 5432),
            user=str(url.username),
            password=str(url.password),
            database=str(url.database),
        )
        try:
            counts[role] = int(
                await connection.fetchval("SELECT count(*) FROM technician.vehicles")
            )
        finally:
            await connection.close()
    return counts


async def _database_exists(urls: DatabaseUrls, name: str) -> bool:
    async with connected(urls.maintenance_dsn) as connection:
        return bool(await connection.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", name))


def _restore_environment_roles(db_urls: DatabaseUrls) -> None:
    """Put the three shared roles back on the passwords from the environment."""

    result = support.run_manage("bootstrap", db_urls)
    assert result.returncode == 0, result.stderr[-800:]


@pytest.mark.parametrize(("tag", "password"), SPECIAL_PASSWORDS, ids=PASSWORD_IDS)
def test_bootstrap_migrate_and_seed_accept_every_special_password(
    db_urls: DatabaseUrls, tag: str, password: str
) -> None:
    database = support.derived_database_name(db_urls, f"pw_{tag.replace('-', '_')}")
    urls = _urls_with_password(db_urls, database, password)
    support.drop_database(db_urls, database)
    try:
        # Bootstrap twice: the role passwords are set again on the second run.
        for _attempt in range(2):
            line = _clean_success(support.run_manage("bootstrap", urls), urls, "bootstrap")
            assert database in line

        verifiers = _run(_role_verifiers(urls))
        assert set(verifiers) == set(ROLES)
        for role in ROLES:
            assert verifiers[role].startswith("SCRAM-SHA-256$"), role
            assert _scram_matches(verifiers[role], password), (
                f"{role} did not receive the exact password"
            )

        # The role URLs work as they are handed to the other commands.
        _clean_success(support.run_manage("migrate", urls), urls, "migrate")
        _clean_success(support.run_manage("seed", urls), urls, "seed")
        assert _run(_view_counts(urls)) == {"app": 1, "technician": 1}
    finally:
        support.drop_database(db_urls, database)
        _restore_environment_roles(db_urls)


@pytest.mark.parametrize(("tag", "password"), SPECIAL_PASSWORDS, ids=PASSWORD_IDS)
def test_failed_bootstrap_prints_only_error_kind_and_sqlstate(
    db_urls: DatabaseUrls, tag: str, password: str
) -> None:
    database = support.derived_database_name(db_urls, f"pwfail_{tag.replace('-', '_')}")
    urls = _urls_with_password(db_urls, database, password)
    support.drop_database(db_urls, database)
    # An admin that may log in but has no CREATEROLE: the role statement fails.
    blocked = dataclasses.replace(
        urls,
        bootstrap=urls.bootstrap.set(
            username=db_urls.app.username,
            password=db_urls.app.password,
            database="postgres",
        ),
    )
    before = _run(_role_verifiers(db_urls))
    try:
        result = support.run_manage("bootstrap", blocked)
        output = result.stdout + "\n" + result.stderr
        assert result.returncode == 1, output[-500:]
        lines = _lines(result)
        assert len(lines) == 1, lines
        line = lines[0]
        assert SQLSTATE_LINE.fullmatch(line), line
        assert "InsufficientPrivilegeError" in line
        assert "42501" in line

        for leak in _leak_forms(urls):
            assert leak not in output, "a failed bootstrap leaked a password or URL form"
        lowered = output.lower()
        for fragment in (
            "password",
            "alter role",
            "create role",
            "permission denied",
            "must be superuser",
            "asyncpg",
            "sqlalchemy",
            "postgresql",
            "[sql",
            "parameters",
            "traceback",
        ):
            assert fragment not in lowered, fragment

        assert _run(_role_verifiers(db_urls)) == before, "a failed bootstrap changed a role"
        assert not _run(_database_exists(db_urls, database))
    finally:
        support.drop_database(db_urls, database)


def test_unreachable_database_prints_only_the_error_kind(db_urls: DatabaseUrls) -> None:
    urls = _urls_with_password(db_urls, "ota_unreachable_pw_test", "not-a-real-password")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        # Bound but never listening: connections to this port are refused immediately.
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        blocked = dataclasses.replace(urls, bootstrap=urls.bootstrap.set(port=port))
        result = support.run_manage("bootstrap", blocked, timeout=60)

    output = result.stdout + "\n" + result.stderr
    assert result.returncode == 1, output[-500:]
    lines = _lines(result)
    assert len(lines) == 1, lines
    line = lines[0]
    assert ANY_FAILURE_LINE.fullmatch(line), line
    assert "Error" in line
    lowered = output.lower()
    for fragment in (
        "errno",
        "connect call failed",
        "127.0.0.1",
        str(port),
        "postgresql",
        "asyncpg",
        "sqlalchemy",
        "traceback",
        "not-a-real-password",
    ):
        assert fragment not in lowered, fragment


def test_failure_output_redacts_urls_and_password_spellings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from ota_sim import manage

    special = "it's a :b % \\ $ \" ü"
    fake = {
        "OTA_BOOTSTRAP_DATABASE_URL": URL.create(
            "postgresql+asyncpg",
            username="postgres",
            password="admin-secret",
            host="127.0.0.1",
            port=5999,
            database="postgres",
        ),
        "OTA_MIGRATION_DATABASE_URL": URL.create(
            "postgresql+asyncpg",
            username="ota_owner",
            password=special,
            host="127.0.0.1",
            port=5999,
            database="ota_redact_test",
        ),
        "OTA_DATABASE_URL": URL.create(
            "postgresql+asyncpg",
            username="ota_app",
            password="app-secret",
            host="127.0.0.1",
            port=5999,
            database="ota_redact_test",
        ),
        "OTA_TECHNICIAN_DATABASE_URL": URL.create(
            "postgresql+asyncpg",
            username="ota_technician",
            password="tech-secret",
            host="127.0.0.1",
            port=5999,
            database="ota_redact_test",
        ),
    }
    rendered = {name: url.render_as_string(hide_password=False) for name, url in fake.items()}
    for name, value in rendered.items():
        monkeypatch.setenv(name, value)

    url = rendered["OTA_MIGRATION_DATABASE_URL"]
    encoded = quote(special, safe="")
    escaped = special.replace("'", "''")
    message = f"cannot use {url} with PASSWORD '{escaped}' ({special})"

    line = manage._failure_line("bootstrap", manage.ManageError(message))
    assert line.startswith("bootstrap failed: ")
    assert "***" in line
    for leak in (*rendered.values(), special, escaped, encoded):
        assert leak not in line, leak

    def fail() -> str:
        raise manage.ManageError(message)

    monkeypatch.setattr(manage, "_migrate", fail)
    code = manage.main(["migrate"])
    captured = capsys.readouterr()
    assert code == 1
    assert "Traceback" not in captured.err
    for leak in (*rendered.values(), special, escaped, encoded):
        assert leak not in captured.err, leak


def test_an_unexpected_exception_prints_only_its_kind() -> None:
    from ota_sim import manage

    exc = RuntimeError("SELECT payload FROM runner.session_events; password=secret")
    line = manage._failure_line("migrate", exc)
    assert line == "migrate failed: RuntimeError"
