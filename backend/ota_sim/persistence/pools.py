"""Two separate connection pools with two separate engine objects.

``ApplicationPool`` is the ``ota_app`` role: Lab scenario reads and every write.
``TechnicianPool`` is the ``ota_technician`` role: reads that build technician responses.

The classes are unrelated by inheritance on purpose. Technician-facing reads accept
only :class:`TechnicianPool`, so they cannot reach the application engine by type.
"""

from __future__ import annotations

from contextlib import AbstractAsyncContextManager
from typing import ClassVar

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from ota_sim.persistence.settings import Settings

# Both pools are small on purpose: 4 + 4 each, so at most 16 connections in total
# when 60 reads arrive at once. Further callers wait briefly in the pool queue.
POOL_SIZE = 4
MAX_OVERFLOW = 4
POOL_TIMEOUT_SECONDS = 30.0
CONNECT_TIMEOUT_SECONDS = 5.0
COMMAND_TIMEOUT_SECONDS = 30.0
POOL_RECYCLE_SECONDS = 1800


def _create_engine(url: str) -> AsyncEngine:
    return create_async_engine(
        url,
        pool_size=POOL_SIZE,
        max_overflow=MAX_OVERFLOW,
        pool_timeout=POOL_TIMEOUT_SECONDS,
        pool_pre_ping=True,
        pool_recycle=POOL_RECYCLE_SECONDS,
        echo=False,
        connect_args={
            "timeout": CONNECT_TIMEOUT_SECONDS,
            "command_timeout": COMMAND_TIMEOUT_SECONDS,
        },
    )


class ApplicationPool:
    """Pool over ``OTA_DATABASE_URL`` for Lab reads and every write."""

    kind: ClassVar[str] = "application"

    def __init__(self, url: str) -> None:
        self._engine = _create_engine(url)

    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    @property
    def username(self) -> str | None:
        """The role from the URL (never the password)."""

        return self._engine.url.username

    def begin(self) -> AbstractAsyncContextManager[AsyncConnection]:
        """Transaction context manager. Commits on success, rolls back on any error."""

        return self._engine.begin()  # type: ignore[return-value]

    def connect(self) -> AbstractAsyncContextManager[AsyncConnection]:
        """Connection context manager for read-only statements."""

        return self._engine.connect()  # type: ignore[return-value]

    async def dispose(self) -> None:
        await self._engine.dispose()


class TechnicianPool:
    """Pool over ``OTA_TECHNICIAN_DATABASE_URL`` for technician response reads only."""

    kind: ClassVar[str] = "technician"

    def __init__(self, url: str) -> None:
        self._engine = _create_engine(url)

    @property
    def engine(self) -> AsyncEngine:
        return self._engine

    @property
    def username(self) -> str | None:
        """The role from the URL (never the password)."""

        return self._engine.url.username

    def begin(self) -> AbstractAsyncContextManager[AsyncConnection]:
        return self._engine.begin()  # type: ignore[return-value]

    def connect(self) -> AbstractAsyncContextManager[AsyncConnection]:
        return self._engine.connect()  # type: ignore[return-value]

    async def dispose(self) -> None:
        await self._engine.dispose()


def create_pools(settings: Settings) -> tuple[ApplicationPool, TechnicianPool]:
    """Build one pool of each distinct type from the two URLs."""

    return (
        ApplicationPool(settings.app_database_url),
        TechnicianPool(settings.technician_database_url),
    )
