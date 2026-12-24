"""Ownership lock acquisition and takeover of orphaned RUNNING sessions."""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import time

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from ota_sim.persistence.events import RestartPausedPayload, RestartReason, append_event
from ota_sim.persistence.pools import ApplicationPool, create_lock_engine
from ota_sim.runner.config import (
    LOCK_RETRY_INTERVAL_SECONDS,
    OWNERSHIP_BUSY_TIMEOUT_SECONDS,
    OWNERSHIP_LOCK_KEY,
)
from ota_sim.runner.db import (
    TakeoverFailure,
    emit_runner_log,
    event_log_fits,
)
from ota_sim.runner.limits import Limits
from ota_sim.runner.store import (
    StateUnreadable,
    event_budget,
    read_observed_outcome,
    write_resource_limit,
)


class OwnershipBusy(RuntimeError):
    """Another backend already holds the single runner ownership lock."""


async def take_over(
    pool: ApplicationPool, reason: RestartReason, *, limits: Limits | None = None
) -> int:
    """Raise the epoch and pause every RUNNING session, in one transaction.

    Lock order is ownership row -> session rows in ID order -> events. No other
    session, and no checkpoint of a non-RUNNING session, is touched. A restart
    pause that would leave only the reserved event row ends the session with
    RESOURCE_LIMIT in the same transaction, as any other event does.
    """

    limits = limits or Limits()
    paused_lines: list[tuple[object, int, str, BaseException | None]] = []
    async with pool.begin() as conn:
        epoch_row = (
            await conn.execute(text("SELECT epoch FROM runner.runner_ownership FOR UPDATE"))
        ).scalar_one_or_none()
        if epoch_row is None:
            raise RuntimeError("runner ownership row is missing")
        new_epoch = int(epoch_row) + 1
        await conn.execute(
            text("UPDATE runner.runner_ownership SET epoch = :epoch"),
            {"epoch": new_epoch},
        )
        rows = (
            (
                await conn.execute(
                    text(
                        "SELECT session_id, sim_ms, last_event_id FROM runner.runner_states "
                        "WHERE runner_state = 'RUNNING' ORDER BY session_id FOR UPDATE"
                    )
                )
            )
            .mappings()
            .all()
        )
        for row in rows:
            session_id = row["session_id"]
            sim_ms = int(row["sim_ms"])
            if not await event_log_fits(conn, session_id, int(row["last_event_id"])):
                # This one session is unreadable; do not append an event number to a
                # log it cannot fit. Only the runner state and pause reason change.
                await conn.execute(
                    text(
                        "UPDATE runner.runner_states SET runner_state = 'RESTART_PAUSED', "
                        "pause_reason = 'STATE_UNREADABLE' WHERE session_id = :session_id"
                    ),
                    {"session_id": session_id},
                )
                paused_lines.append(
                    (
                        session_id,
                        sim_ms,
                        "STATE_UNREADABLE",
                        StateUnreadable("event cursor mismatch"),
                    )
                )
                continue
            last_event_id = int(row["last_event_id"])
            budget = event_budget(last_event_id, 1, limits.max_event_rows)
            if budget == "finish_instead":
                current = await read_observed_outcome(conn, session_id)
                await write_resource_limit(
                    conn,
                    session_id=session_id,
                    sim_ms=sim_ms,
                    last_event_id=last_event_id,
                    resource="event_rows",
                    limit=limits.max_event_rows,
                    current_outcome=current,
                )
                await conn.execute(
                    text(
                        "UPDATE runner.runner_states SET owner_epoch = :epoch "
                        "WHERE session_id = :session_id"
                    ),
                    {"epoch": new_epoch, "session_id": session_id},
                )
                paused_lines.append((session_id, sim_ms, "RESOURCE_LIMIT", None))
                continue
            try:
                record = await append_event(
                    conn,
                    session_id,
                    RestartPausedPayload(reason=reason),
                    sim_ms=sim_ms,
                )
                await conn.execute(
                    text(
                        "UPDATE runner.runner_states SET runner_state = 'RESTART_PAUSED', "
                        "pause_reason = :reason, owner_epoch = :epoch "
                        "WHERE session_id = :session_id"
                    ),
                    {"session_id": session_id, "reason": reason.value, "epoch": new_epoch},
                )
                if budget == "finish_after":
                    current = await read_observed_outcome(conn, session_id)
                    await write_resource_limit(
                        conn,
                        session_id=session_id,
                        sim_ms=sim_ms,
                        last_event_id=record.event_id,
                        resource="event_rows",
                        limit=limits.max_event_rows,
                        current_outcome=current,
                    )
                    paused_lines.append((session_id, sim_ms, "RESOURCE_LIMIT", None))
                    continue
            except Exception as error:
                raise TakeoverFailure(session_id, sim_ms, error) from error
            paused_lines.append((session_id, sim_ms, reason.value, None))
    for session_id, sim_ms, pause_reason, error in paused_lines:
        emit_runner_log(
            "paused",
            session_id=session_id,
            sim_ms=sim_ms,
            reason=pause_reason,
            error=error,
        )
    return new_epoch


class OwnershipLock:
    """One autocommit connection holding the database ownership lock.

    The lock is a session-level PostgreSQL advisory lock. It is taken outside a
    transaction so no role timeout can end it. If the database is unavailable the
    acquire loop keeps retrying; if another backend holds the lock for 20 s the
    process ends with a clear message before any takeover can run.
    """

    def __init__(self, app_url: str) -> None:
        self._app_url = app_url
        self._engine: AsyncEngine | None = None
        self._conn: AsyncConnection | None = None
        self._busy_since: float | None = None
        # Serialize ownership checks and keep the actual SQLAlchemy call in a task
        # that a cancelled request (or a command reaching its time limit) cannot
        # cancel.  Cancelling an in-flight execute on the held connection makes
        # SQLAlchemy close it, which drops the advisory lock and pauses every
        # running session; the checker must survive its caller instead.
        self._ping_lock = asyncio.Lock()
        self._ping_task: asyncio.Task[bool] | None = None

    async def acquire_or_retry(self, stop: asyncio.Event) -> bool:
        """Try once. Return True when the lock (and its connection) is held.

        A busy lock returns False while counting time; after 20 s the process ends.
        A database failure also returns False and keeps the process alive.
        """

        if self._engine is None:
            self._engine = create_lock_engine(self._app_url)
        try:
            conn = await self._engine.connect()
        except Exception:
            self._busy_since = None
            await asyncio.sleep(LOCK_RETRY_INTERVAL_SECONDS)
            return False
        try:
            acquired = bool(
                (
                    await conn.execute(
                        text("SELECT pg_try_advisory_lock(:key)"),
                        {"key": OWNERSHIP_LOCK_KEY},
                    )
                ).scalar_one()
            )
        except Exception:
            await conn.close()
            self._busy_since = None
            await asyncio.sleep(LOCK_RETRY_INTERVAL_SECONDS)
            return False
        if not acquired:
            await conn.close()
            now = time.monotonic()
            if self._busy_since is None:
                self._busy_since = now
            if now - self._busy_since >= OWNERSHIP_BUSY_TIMEOUT_SECONDS:
                print(
                    "runner: another owner holds the database ownership lock; "
                    f"exiting after {int(OWNERSHIP_BUSY_TIMEOUT_SECONDS)} s without changes",
                    file=sys.stderr,
                    flush=True,
                )
                os._exit(2)
            await asyncio.sleep(0.25)
            return False
        self._busy_since = None
        self._conn = conn
        return True

    async def _ping_connection(self) -> bool:
        """Run the check on the held connection; only a real failure is False."""

        conn = self._conn
        if conn is None:
            return False
        try:
            await conn.execute(text("SELECT 1"))
            return True
        except Exception:
            return False

    async def ping(self) -> bool:
        """Check the held lock connection; at least once per second.

        Cancellation-safe: the SQLAlchemy call runs in one shared task shielded from
        its caller, and callers serialize through a lock.  A request cancelled, or a
        command that reaches its 5 s limit while this check is waiting, therefore
        leaves the ownership connection open and the advisory lock held.  A real
        connection failure still returns False so the watcher notices within a
        second and ownership is taken over as before.
        """

        async with self._ping_lock:
            if self._conn is None:
                return False
            task = self._ping_task
            if task is None or task.done():
                task = asyncio.create_task(self._ping_connection())
                self._ping_task = task
        try:
            # shield: cancelling this caller must not cancel the connection check.
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            if task.cancelled():
                # ``release`` stopped the check while the connection is being closed.
                return False
            raise
        finally:
            if task.done():
                async with self._ping_lock:
                    if self._ping_task is task and task.done():
                        self._ping_task = None

    async def release(self) -> None:
        async with self._ping_lock:
            ping_task, self._ping_task = self._ping_task, None
            conn, engine = self._conn, self._engine
            self._conn = None
            self._engine = None
            self._busy_since = None
        if ping_task is not None and not ping_task.done():
            ping_task.cancel()
            with contextlib.suppress(BaseException):
                await ping_task
        if conn is not None:
            with contextlib.suppress(Exception):
                await conn.close()
        if engine is not None:
            with contextlib.suppress(Exception):
                await engine.dispose()
