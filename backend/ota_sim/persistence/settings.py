"""Connection settings for the two database roles.

Only ``OTA_DATABASE_URL`` (the application role) and ``OTA_TECHNICIAN_DATABASE_URL``
(the technician role) are read here. Role names and passwords come from those URLs.
No URL, password or other submitted value is ever included in an error message.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field

from ota_sim.runner.limits import Limits, LimitsError

APP_DATABASE_URL_ENV = "OTA_DATABASE_URL"
TECHNICIAN_DATABASE_URL_ENV = "OTA_TECHNICIAN_DATABASE_URL"

_REQUIRED_SCHEME = "postgresql+asyncpg://"


class SettingsError(RuntimeError):
    """A required connection setting is missing or malformed.

    Messages name the environment variable only; they never include its value.
    """


@dataclass(frozen=True, slots=True)
class Settings:
    """The two database URLs. Reprs deliberately hide the values (and passwords)."""

    app_database_url: str = field(repr=False)
    technician_database_url: str = field(repr=False)
    limits: Limits = field(default_factory=Limits)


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
    """Read both URLs, naming the first missing or malformed variable."""

    source = os.environ if environ is None else environ
    try:
        limits = Limits.from_environ(source)
    except LimitsError as error:
        raise SettingsError(str(error)) from None
    return Settings(
        app_database_url=_require_url(source, APP_DATABASE_URL_ENV),
        technician_database_url=_require_url(source, TECHNICIAN_DATABASE_URL_ENV),
        limits=limits,
    )
