"""Runner ownership supervisor, session tasks and start/resume operations."""

from __future__ import annotations

import asyncio
import contextlib
import time
from uuid import UUID

from sqlalchemy import text

from ota_sim.persistence.events import RestartReason
from ota_sim.persistence.pools import ApplicationPool, TechnicianPool
from ota_sim.runner.config import (
    LOCK_CHECK_INTERVAL_SECONDS,
    TASK_SWEEP_INTERVAL_SECONDS,
)
from ota_sim.runner.db import (
    ConnectionLayerError,
    TakeoverFailure,
    emit_runner_log,
)
from ota_sim.runner.ownership import OwnershipLock, take_over
from ota_sim.runner.state import RunnerState
from ota_sim.runner.store import (
    LoadedRuntime,
    SessionNotFound,
    StateUnreadable,
    TickRejected,
    commit_next_tick,
    load_runtime,
    mark_restart_paused,
    resume_session_transaction,
    start_session_transaction,
)


class RunnerUnavailable(RuntimeError):
    """This process does not currently own the database runner lock."""


def _connection_invalidated(error: BaseException) -> bool:
    """Follow the connection state SQLAlchemy attaches, never a class-name list."""

    seen: set[int] = set()
    stack: list[BaseException] = [error]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if getattr(current, "connection_invalidated", False) is True:
            return True
        original = getattr(current, "orig", None)
        if isinstance(original, BaseException):
            stack.append(original)
        for attr in ("__cause__", "__context__"):
            linked = getattr(current, attr, None)
            if isinstance(linked, BaseException):
                stack.append(linked)
    return False


class RunnerSupervisor:
    """One owner lock, one takeover, and one task per RUNNING session."""

    def __init__(self, app_pool: ApplicationPool, technician_pool: TechnicianPool) -> None:
        self.app_pool = app_pool
        self.technician_pool = technician_pool
        self._app_url = app_pool.engine.url.render_as_string(hide_password=False)
        self._lock = OwnershipLock(self._app_url)
        self.epoch = 0
        self.ready = False
        self._stop = asyncio.Event()
        self._supervisor_task: asyncio.Task[None] | None = None
        self._tasks: dict[UUID, asyncio.Task[None]] = {}

    # ------------------------------------------------------------------ lifecycle

    async def start(self) -> None:
        if self._supervisor_task is not None:
            return
        self._stop = asyncio.Event()
        self._supervisor_task = asyncio.create_task(self._supervise(), name="runner-supervisor")

    async def stop(self) -> None:
        self._stop.set()
        task = self._supervisor_task
        self._supervisor_task = None
        self.ready = False
        if task is not None:
            task.cancel()
            with contextlib.suppress(BaseException):
                await task
        await self._stop_all_tasks()
        await self._lock.release()

    async def _close_pools(self) -> None:
        with contextlib.suppress(Exception):
            await self.app_pool.dispose()
        with contextlib.suppress(Exception):
            await self.technician_pool.dispose()

    async def _wait(self, seconds: float) -> None:
        """Sleep without delaying shutdown by more than a fraction of a second."""

        try:
            await asyncio.wait_for(self._stop.wait(), timeout=seconds)
        except TimeoutError:
            return

    # ------------------------------------------------------------------ ownership

    async def _supervise(self) -> None:
        pending_reason = RestartReason.BACKEND_RESTART
        while not self._stop.is_set():
            if not self.ready:
                held = await self._lock.acquire_or_retry(self._stop)
                if not held or self._stop.is_set():
                    continue
                try:
                    epoch = await take_over(self.app_pool, pending_reason)
                except asyncio.CancelledError:
                    raise
                except TakeoverFailure as error:
                    emit_runner_log(
                        "takeover failed",
                        session_id=error.session_id,
                        sim_ms=error.sim_ms,
                        reason=pending_reason.value,
                        error=error.cause,
                    )
                    await self._lock.release()
                    await self._wait(1.0)
                    continue
                except Exception as error:
                    emit_runner_log(
                        "takeover failed",
                        session_id=None,
                        sim_ms=None,
                        reason=pending_reason.value,
                        error=error,
                    )
                    await self._lock.release()
                    await self._wait(1.0)
                    continue
                self.epoch = epoch
                self.ready = True
                pending_reason = RestartReason.DATABASE_LOST
                await self._sweep()
            last_sweep = time.monotonic()
            while not self._stop.is_set() and self.ready:
                if not await self._lock.ping():
                    break
                now = time.monotonic()
                if now - last_sweep >= TASK_SWEEP_INTERVAL_SECONDS:
                    await self._sweep()
                    last_sweep = now
                await self._wait(LOCK_CHECK_INTERVAL_SECONDS / 2)
            if self._stop.is_set():
                break
            if self.ready:
                # The held lock connection is gone. No tick may continue against
                # the old epoch: stop all tasks, close the pool, and try again.
                self.ready = False
                await self._stop_all_tasks()
                await self._close_pools()
                await self._lock.release()
                pending_reason = RestartReason.DATABASE_LOST

    async def _sweep(self) -> None:
        """Adopt RUNNING sessions owned by this epoch that have no live task yet."""

        if not self.ready:
            return
        try:
            async with self.app_pool.connect() as conn:
                rows = (
                    (
                        await conn.execute(
                            text(
                                "SELECT session_id FROM runner.runner_states "
                                "WHERE runner_state = 'RUNNING' AND owner_epoch = :epoch "
                                "ORDER BY session_id"
                            ),
                            {"epoch": self.epoch},
                        )
                    )
                    .scalars()
                    .all()
                )
        except Exception:
            return
        for session_id in rows:
            self.ensure_task(session_id)

    # ------------------------------------------------------------------ tasks

    def ensure_task(self, session_id: UUID) -> None:
        if not self.ready:
            return
        existing = self._tasks.get(session_id)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(
            self._run_session(session_id), name=f"runner-session-{session_id}"
        )
        self._tasks[session_id] = task

        def _finished(done: asyncio.Task[None], sid: UUID = session_id) -> None:
            if self._tasks.get(sid) is done:
                self._tasks.pop(sid, None)
            if not done.cancelled():
                with contextlib.suppress(BaseException):
                    uncaught = done.exception()
                    if uncaught is not None:
                        emit_runner_log(
                            "task failed",
                            session_id=sid,
                            sim_ms=None,
                            reason="TASK_ERROR",
                            error=uncaught,
                        )

        task.add_done_callback(_finished)

    async def _stop_all_tasks(self) -> None:
        tasks = list(self._tasks.values())
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _best_effort_readback(self, session_id: UUID) -> None:
        with contextlib.suppress(BaseException):
            await asyncio.wait_for(
                load_runtime(self.app_pool, session_id, expected_epoch=self.epoch),
                timeout=2.0,
            )

    @staticmethod
    def _connection_failure(error: BaseException) -> bool:
        """A failure to obtain a connection, or a connection the server invalidated.

        Decided by the stage of the operation and the connection state, never by a
        class-name list: the transaction helper reports acquisition separately.
        """

        return isinstance(error, ConnectionLayerError) or _connection_invalidated(error)

    async def _pause_session(
        self,
        session_id: UUID,
        epoch: int,
        reason: RestartReason,
        error: BaseException | None = None,
    ) -> None:
        """Try to pause this session; a connection failure never becomes a session error."""

        try:
            await mark_restart_paused(
                self.app_pool,
                session_id=session_id,
                owner_epoch=epoch,
                reason=reason,
                error=error,
            )
        except asyncio.CancelledError:
            raise
        except Exception as pause_error:
            if self._connection_failure(pause_error):
                await self._wait(0.2)
            else:
                emit_runner_log(
                    "task failed",
                    session_id=session_id,
                    sim_ms=None,
                    reason="PAUSE_ERROR",
                    error=pause_error,
                )
                await self._wait(0.1)

    async def _run_session(self, session_id: UUID) -> None:
        runtime = None
        failed_at: int | None = None
        retried_after_failure = False
        load_failures = 0
        last_error: BaseException | None = None
        epoch = self.epoch
        try:
            while not self._stop.is_set() and self.ready:
                if runtime is None:
                    try:
                        loaded = await load_runtime(self.app_pool, session_id, expected_epoch=epoch)
                    except StateUnreadable as error:
                        await self._pause_session(
                            session_id, epoch, RestartReason.STATE_UNREADABLE, error
                        )
                        return
                    except SessionNotFound:
                        return
                    except asyncio.CancelledError:
                        raise
                    except Exception as error:
                        if self._connection_failure(error):
                            await self._wait(0.2)
                            continue
                        load_failures += 1
                        last_error = error
                        if load_failures >= 2:
                            await self._pause_session(
                                session_id, epoch, RestartReason.SESSION_ERROR, error
                            )
                            return
                        await self._wait(0.1)
                        continue
                    load_failures = 0
                    if loaded.runtime is None:
                        return
                    runtime = loaded.runtime
                    if failed_at is not None:
                        if runtime.sim_ms == failed_at:
                            if retried_after_failure:
                                await self._pause_session(
                                    session_id, epoch, RestartReason.SESSION_ERROR, last_error
                                )
                                return
                            retried_after_failure = True
                        else:
                            failed_at = None
                            retried_after_failure = False
                interval = 0.0 if runtime.speed == "instant" else 1.0 / int(runtime.speed)
                if interval > 0:
                    await asyncio.sleep(interval)
                else:
                    await asyncio.sleep(0)
                try:
                    written = await commit_next_tick(self.app_pool, runtime)
                except asyncio.CancelledError:
                    runtime = None
                    await self._best_effort_readback(session_id)
                    raise
                except (TickRejected, SessionNotFound):
                    runtime = None
                    return
                except Exception as error:
                    failed_sim = runtime.sim_ms
                    runtime = None
                    last_error = error
                    if self._connection_failure(error):
                        await self._wait(0.2)
                        continue
                    try:
                        loaded = await load_runtime(self.app_pool, session_id, expected_epoch=epoch)
                    except asyncio.CancelledError:
                        raise
                    except StateUnreadable as read_unreadable:
                        await self._pause_session(
                            session_id, epoch, RestartReason.STATE_UNREADABLE, read_unreadable
                        )
                        return
                    except Exception as read_error:
                        if self._connection_failure(read_error):
                            await self._wait(0.2)
                            continue
                        last_error = read_error
                        if retried_after_failure:
                            await self._pause_session(
                                session_id, epoch, RestartReason.SESSION_ERROR, read_error
                            )
                            return
                        retried_after_failure = True
                        failed_at = failed_sim
                        await self._wait(0.1)
                        continue
                    if loaded.runtime is None:
                        return
                    runtime = loaded.runtime
                    if runtime.sim_ms == failed_sim:
                        if retried_after_failure:
                            await self._pause_session(
                                session_id, epoch, RestartReason.SESSION_ERROR, error
                            )
                            return
                        retried_after_failure = True
                        failed_at = failed_sim
                    else:
                        failed_at = None
                        retried_after_failure = False
                    await self._wait(0.05)
                    continue
                else:
                    failed_at = None
                    retried_after_failure = False
                    if written.finished:
                        return
        except asyncio.CancelledError:
            runtime = None
            await self._best_effort_readback(session_id)
            raise
        except Exception as error:
            runtime = None
            emit_runner_log(
                "task failed",
                session_id=session_id,
                sim_ms=None,
                reason="TASK_ERROR",
                error=error,
            )

    async def confirm_ownership(self) -> bool:
        """Confirm the ownership lock right now; a readiness 200 must have this true."""

        if not self.ready or self._lock is None:
            return False
        return await self._lock.ping()

    # ------------------------------------------------------------------ API operations

    def _require_ready(self) -> int:
        if not self.ready or self.epoch <= 0:
            raise RunnerUnavailable()
        return self.epoch

    async def start_session(self, session_id: UUID) -> LoadedRuntime:
        epoch = self._require_ready()
        result = await start_session_transaction(
            self.app_pool, session_id=session_id, owner_epoch=epoch
        )
        self.ensure_task(session_id)
        return result

    async def _cancel_task(self, session_id: UUID) -> None:
        task = self._tasks.get(session_id)
        if task is None or task.done():
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if self._tasks.get(session_id) is task:
            self._tasks.pop(session_id, None)

    async def _current_state(self, session_id: UUID) -> str | None:
        try:
            async with self.app_pool.connect() as conn:
                return (
                    await conn.execute(
                        text(
                            "SELECT runner_state FROM runner.runner_states "
                            "WHERE session_id = :session_id"
                        ),
                        {"session_id": session_id},
                    )
                ).scalar_one_or_none()
        except Exception:
            return None

    async def resume_session(self, session_id: UUID) -> RunnerState:
        epoch = self._require_ready()
        # A task may still be sleeping between ticks when a test or operator paused
        # the row directly in SQL. It would otherwise resume its old in-memory copy
        # without reading the checkpoint. Cancel such a task before the resume
        # transaction; a genuinely RUNNING session keeps its one task.
        current = await self._current_state(session_id)
        if current in {"OPERATOR_PAUSED", "RESTART_PAUSED"}:
            await self._cancel_task(session_id)
        state = await resume_session_transaction(
            self.app_pool, session_id=session_id, owner_epoch=epoch
        )
        self.ensure_task(session_id)
        return state
