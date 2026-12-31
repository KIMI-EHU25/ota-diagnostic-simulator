"""Process settings: database URLs, runner limits, evaluator token and log file.

``OTA_DATABASE_URL`` (the application role), ``OTA_TECHNICIAN_DATABASE_URL`` (the
technician role) and the optional ``OTA_EVALUATOR_TOKEN`` are read here. Role names
and passwords come from the URLs. No URL, password, token or other submitted value is
ever included in an error message. An absent or empty token keeps the ground truth
closed; a token that is not visible ASCII (a line break, a space, a non-ASCII letter,
a byte that is not UTF-8) is a startup error, never a request error. The optional
``OTA_LOG_FILE`` names a file for the server log; empty is the same as absent.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field

from ota_sim.runner.limits import Limits, LimitsError

APP_DATABASE_URL_ENV = "OTA_DATABASE_URL"
TECHNICIAN_DATABASE_URL_ENV = "OTA_TECHNICIAN_DATABASE_URL"
EVALUATOR_TOKEN_ENV = "OTA_EVALUATOR_TOKEN"
LOG_FILE_ENV = "OTA_LOG_FILE"

_REQUIRED_SCHEME = "postgresql+asyncpg://"


class SettingsError(RuntimeError):
    """A required connection setting is missing or malformed.

    Messages name the environment variable only; they never include its value.
    """


@dataclass(frozen=True, slots=True)
class Settings:
    """The two database URLs and the optional evaluator token.

    Reprs deliberately hide the URLs (and their passwords) and the token. The token
    is either None (no evaluator access) or visible ASCII only, so it can be sent
    as an HTTP header and compared byte for byte.
    """

    app_database_url: str = field(repr=False)
    technician_database_url: str = field(repr=False)
    limits: Limits = field(default_factory=Limits)
    evaluator_token: str | None = field(default=None, repr=False)
    log_file: str | None = None

    def __post_init__(self) -> None:
        _check_evaluator_token(self.evaluator_token)


def _check_evaluator_token(value: str | None) -> None:
    """Refuse a token that is not a sequence of visible ASCII characters.

    Empty is the same as absent: the ground truth stays closed. The message names the
    variable only; the rejected value is never printed, logged or chained.
    """

    if value is None or value == "":
        return
    if not isinstance(value, str) or any(not "\x21" <= character <= "\x7e" for character in value):
        raise SettingsError(
            f"{EVALUATOR_TOKEN_ENV} must contain only visible ASCII characters without spaces"
        )


def _require_url(environ: Mapping[str, str], name: str) -> str:
    value = environ.get(name)
    if not isinstance(value, str) or not value.strip():
        raise SettingsError(f"{name} is not set")
    candidate = value.strip()
    if not candidate.startswith(_REQUIRED_SCHEME) or candidate == _REQUIRED_SCHEME:
        raise SettingsError(f"{name} must be a postgresql+asyncpg URL")
    try:
        from sqlalchemy.engine import make_url

        url = make_url(candidate)
    except Exception:
        # Never chain or echo the value: it contains the role password.
        raise SettingsError(f"{name} is not a valid database URL") from None
    if not url.username or not url.host or not url.database:
        raise SettingsError(f"{name} must name a role, host and database")
    return candidate


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Read both URLs, the limits and the optional evaluator token."""

    source = os.environ if environ is None else environ
    try:
        limits = Limits.from_environ(source)
    except LimitsError as error:
        raise SettingsError(str(error)) from None
    raw_token = source.get(EVALUATOR_TOKEN_ENV)
    if raw_token is None or raw_token == "":
        # Absent and empty are the same: no evaluator access.
        token: str | None = None
    else:
        token = raw_token  # type: ignore[assignment]
        _check_evaluator_token(token)
    return Settings(
        app_database_url=_require_url(source, APP_DATABASE_URL_ENV),
        technician_database_url=_require_url(source, TECHNICIAN_DATABASE_URL_ENV),
        limits=limits,
        evaluator_token=token,
        log_file=source.get(LOG_FILE_ENV) or None,
    )
