"""Persistence boundary errors and safe classification of driver failures.

The API maps these three categories to 503 responses. Everything else is an internal
error. Classification only looks at exception types and SQLSTATE codes; it never
inspects a driver message, so a marker or submitted value cannot reach a response.
"""

from __future__ import annotations

from sqlalchemy.exc import (
    DBAPIError,
    DisconnectionError,
    InterfaceError,
    OperationalError,
)
from sqlalchemy.exc import TimeoutError as PoolTimeoutError


class PersistenceError(Exception):
    """Base class for expected persistence failures."""


class DatabaseUnavailable(PersistenceError):
    """The database cannot be reached, authenticated or checked out in time."""


class SchemaMismatch(PersistenceError):
    """The connected database does not have the schema revision the API needs."""


class DefaultPolicyMissing(PersistenceError):
    """``seed`` has not added the policy that every new session names."""


# SQLSTATE classes and codes that mean "cannot use this connection right now".
_UNAVAILABLE_SQLSTATES = frozenset(
    {
        "08000",  # connection exception
        "08001",  # sqlclient_unable_to_establish_sqlconnection
        "08003",  # connection_does_not_exist
        "08004",  # sqlserver_rejected_establishment_of_sqlconnection
        "08006",  # connection_failure
        "08007",  # transaction_resolution_unknown
        "08P01",  # protocol_violation
        "28000",  # invalid_authorization_specification
        "28P01",  # invalid_password
        "3D000",  # invalid_catalog_name: the database does not exist
        "53300",  # too_many_connections
        "57P01",  # admin_shutdown
        "57P02",  # crash_shutdown
        "57P03",  # cannot_connect_now
    }
)

# SQLSTATE codes that mean "this database does not have the expected schema/grants".
_SCHEMA_SQLSTATES = frozenset(
    {
        "3F000",  # invalid_schema_name
        "42501",  # insufficient_privilege: a missing grant is a schema/role mismatch
        "42P01",  # undefined_table
        "42703",  # undefined_column
        "42883",  # undefined_function
    }
)


def _sqlstate(exc: BaseException) -> str | None:
    """Best-effort SQLSTATE lookup without reading a driver message."""

    orig = getattr(exc, "orig", None)
    for candidate in (orig, exc):
        if candidate is None:
            continue
        code = getattr(candidate, "sqlstate", None) or getattr(candidate, "pgcode", None)
        if isinstance(code, str) and code:
            return code
    return None


def is_database_unavailable(exc: BaseException) -> bool:
    """True when ``exc`` is a connection, authentication or checkout failure."""

    if isinstance(exc, DatabaseUnavailable):
        return True
    if isinstance(
        exc,
        (
            OperationalError,
            InterfaceError,
            DisconnectionError,
            PoolTimeoutError,
            OSError,
            TimeoutError,
        ),
    ):
        return True
    if isinstance(exc, DBAPIError) and exc.connection_invalidated:
        return True
    if _sqlstate(exc) in _UNAVAILABLE_SQLSTATES:
        return True
    orig = getattr(exc, "orig", None)
    if orig is not None and orig is not exc:
        name = type(orig).__name__
        if name in {
            "PostgresConnectionError",
            "ConnectionDoesNotExistError",
            "InvalidCatalogNameError",
            "InvalidPasswordError",
            "CannotConnectNowError",
            "TooManyConnectionsError",
        }:
            return True
    return False


def is_schema_mismatch(exc: BaseException) -> bool:
    """True when ``exc`` says the database schema or grants are not the expected one."""

    if isinstance(exc, SchemaMismatch):
        return True
    return _sqlstate(exc) in _SCHEMA_SQLSTATES
