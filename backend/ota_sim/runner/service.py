"""Runner ownership supervisor, session tasks and start/resume operations."""

from __future__ import annotations

import asyncio
import contextlib
import time
import weakref
from uuid import UUID

from sqlalchemy import text

from ota_sim.persistence.events import RestartReason
from ota_sim.persistence.pools import ApplicationPool, TechnicianPool
from ota_sim.runner.clock import Clock, SystemClock
from ota_sim.runner.config import (
    COMMAND_TIMEOUT_SECONDS,
    LOCK_CHECK_INTERVAL_SECONDS,
    TASK_CLEANUP_GRACE_SECONDS,
    TASK_SWEEP_INTERVAL_SECONDS,
)
from ota_sim.runner.controls import (
    ControlOutcome,
    cancel_session_transaction,
    pause_session_transaction,
    set_speed_transaction,
)
from ota_sim.runner.db import (
    ConnectionLayerError,
    TakeoverFailure,
    emit_runner_log,
)
from ota_sim.runner.limits import Limits
from ota_sim.runner.ownership import OwnershipLock, take_over
from ota_sim.runner.speed import SpeedMeter, tick_interval
from ota_sim.runner.state import RunnerState, RunnerStatus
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

    def __init__(
        self,
        app_pool: ApplicationPool,
        technician_pool: TechnicianPool,
        *,
        limits: Limits | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.app_pool = app_pool
        self.technician_pool = technician_pool
        self.limits = limits or Limits()
        self._clock: Clock = clock or SystemClock()
        self._speed = SpeedMeter()
        # Weak values: an entry lives exactly as long as a command frame holds the
        # lock, so unknown ids and ended sessions leave no entry behind while a
        # holder or a waiter always keeps its lock alive.
        self._control_locks: weakref.WeakValueDictionary[UUID, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._app_url = app_pool.engine.url.render_as_string(hide_password=False)
        self._lock = OwnershipLock(self._app_url)
        self.epoch = 0
        self.ready = False
        self._stop = asyncio.Event()
        self._supervisor_task: asyncio.Task[None] | None = None
        self._tasks: dict[UUID, asyncio.Task[None]] = {}
        # At most one background cleanup task per session.  A command cancels
        # its session task, waits a short bounded grace, then lets the rest of
        # the cancellation finish here so a frozen database cannot hold the
        # HTTP answer.
        self._cleanup_tasks: dict[UUID, asyncio.Task[None]] = {}
        self._cleanup_waiters: dict[UUID, set[asyncio.Task[object]]] = {}
        self._cleanup_restart: set[UUID] = set()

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
                    epoch = await take_over(self.app_pool, pending_reason, limits=self.limits)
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
                self._speed.clear()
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
                self._speed.clear()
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
        if existing is not None:
            if not existing.done():
                return
            if self._tasks.get(session_id) is existing:
                self._tasks.pop(session_id, None)
        cleanup = self._cleanup_tasks.get(session_id)
        if cleanup is not None and not cleanup.done():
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
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        cleanups = list(self._cleanup_tasks.values())
        if cleanups:
            await asyncio.gather(*cleanups, return_exceptions=True)
        self._tasks.clear()
        self._cleanup_tasks.clear()
        self._cleanup_waiters.clear()
        self._cleanup_restart.clear()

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

    def _record_progress(self, session_id: UUID, speed: int | str, sim_ms: int) -> None:
        """Remember a sample and how soon the next tick is expected at ``speed``."""

        self._speed.record(
            session_id, self._clock.monotonic(), sim_ms, interval=tick_interval(speed)
        )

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
                limits=self.limits,
            )
            self._speed.reset(session_id)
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
        due: float | None = None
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
                    self._record_progress(session_id, runtime.speed, runtime.sim_ms)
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
                interval = tick_interval(runtime.speed)
                if due is None:
                    due = self._clock.monotonic() + interval
                remaining = due - self._clock.monotonic()
                if remaining > 0:
                    await self._clock.sleep(remaining)
                try:
                    written = await commit_next_tick(self.app_pool, runtime, limits=self.limits)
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
                    due = None
                    self._record_progress(session_id, runtime.speed, runtime.sim_ms)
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
                        self._speed.reset(session_id)
                        return
                    self._record_progress(session_id, runtime.speed, runtime.sim_ms)
                    # The next tick is due one interval after this one was due.
                    # Work time is absorbed; if a real delay passed that moment the
                    # next tick runs at once and the schedule restarts from now.
                    due += interval
                    now = self._clock.monotonic()
                    if due <= now:
                        due = now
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

    def _control_lock(self, session_id: UUID) -> asyncio.Lock:
        """Return the lock that serializes the commands of one session.

        The lock is kept weakly: it is alive while the command frame inside
        ``async with`` holds it, and so are the frames of every waiter. A session
        nobody is commanding any more therefore leaves no entry, while a lock
        that is held or waited for is never removed.
        """

        lock = self._control_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._control_locks[session_id] = lock
        return lock

    async def _command_epoch(self) -> int:
        """Own epoch only while the lock connection is alive; lost ownership is 503."""

        epoch = self._require_ready()
        if not await self._lock.ping():
            raise RunnerUnavailable()
        return epoch

    def achieved_speed(self, session_id: UUID) -> float | None:
        """Rolling simulated seconds per real second over the last ten seconds."""

        if not self.ready:
            return None
        return self._speed.achieved(session_id, self._clock.monotonic())

    async def start_session(self, session_id: UUID) -> LoadedRuntime:
        async with asyncio.timeout(COMMAND_TIMEOUT_SECONDS):
            async with self._control_lock(session_id):
                epoch = await self._command_epoch()
                result = await start_session_transaction(
                    self.app_pool,
                    session_id=session_id,
                    owner_epoch=epoch,
                    limits=self.limits,
                )
                if result.runner.state is RunnerStatus.RUNNING:
                    if result.runtime is not None:
                        self._speed.reset(session_id)
                        self._record_progress(session_id, result.runner.speed, result.runner.sim_ms)
                    self.ensure_task(session_id)
                else:
                    # A start that meets the event budget is FINISHED at once.
                    self._speed.reset(session_id)
                return result

    async def pause_session(self, session_id: UUID) -> RunnerState:
        async with asyncio.timeout(COMMAND_TIMEOUT_SECONDS):
            async with self._control_lock(session_id):
                epoch = await self._command_epoch()
                outcome = await pause_session_transaction(
                    self.app_pool,
                    session_id=session_id,
                    owner_epoch=epoch,
                    limits=self.limits,
                )
                if outcome.changed:
                    await self._retire_task(session_id)
                    self._speed.reset(session_id)
                return outcome.state

    async def cancel_session(self, session_id: UUID) -> RunnerState:
        async with asyncio.timeout(COMMAND_TIMEOUT_SECONDS):
            async with self._control_lock(session_id):
                epoch = await self._command_epoch()
                outcome = await cancel_session_transaction(
                    self.app_pool, session_id=session_id, owner_epoch=epoch
                )
                if outcome.state.state is RunnerStatus.CANCELLED:
                    await self._retire_task(session_id)
                    self._speed.reset(session_id)
                return outcome.state

    async def set_speed(self, session_id: UUID, speed: int | str) -> RunnerState:
        async with asyncio.timeout(COMMAND_TIMEOUT_SECONDS):
            async with self._control_lock(session_id):
                epoch = await self._command_epoch()
                outcome: ControlOutcome = await set_speed_transaction(
                    self.app_pool,
                    session_id=session_id,
                    owner_epoch=epoch,
                    speed=speed,
                    limits=self.limits,
                )
                if outcome.changed:
                    self._speed.reset(session_id)
                    if outcome.state.state is RunnerStatus.RUNNING:
                        self._record_progress(session_id, outcome.state.speed, outcome.state.sim_ms)
                        # Fence the old speed out of the next tick, then give the
                        # session a fresh waiting loop at the new interval.  A
                        # frozen database can leave the old task's unwind in the
                        # background; the cleanup gives the running session its
                        # one new task when the old one has ended.
                        await self._retire_task(session_id, restart=True)
                        self.ensure_task(session_id)
                    else:
                        # A speed change at the event budget ends the session; its
                        # old waiting task must not outlive the command.
                        await self._retire_task(session_id)
                elif outcome.state.state is RunnerStatus.RUNNING:
                    # A retried no-op after a 503 must still have its one task.
                    self.ensure_task(session_id)
                return outcome.state

    async def _cancel_task(self, session_id: UUID) -> None:
        """Wait for this session's task to finish (used by tests and stop helpers)."""

        task = self._tasks.get(session_id)
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        if task is not None and self._tasks.get(session_id) is task:
            self._tasks.pop(session_id, None)
        cleanup = self._cleanup_tasks.get(session_id)
        if cleanup is not None and not cleanup.done():
            with contextlib.suppress(BaseException):
                await asyncio.shield(cleanup)

    async def _retire_task(self, session_id: UUID, *, restart: bool = False) -> None:
        """Cancel this session's task; put a slow unwind in the background.

        A command may not wait for a task whose database call is stuck (for
        example PostgreSQL frozen directly after the command committed).  The
        task is cancelled and the command waits only a short bounded grace for
        the normal case.  If it has not finished, at most one
        ``runner-cleanup-<session>`` task waits for it and removes it when it
        ends (the periodic sweep then gives a RUNNING session its one new task;
        a speed change asks that cleanup to do the same promptly).  No
        exception from the old task is lost: its own done callback logs it, and
        the cleanup gathers with ``return_exceptions=True``.
        """

        task = self._tasks.get(session_id)
        if task is None or task.done():
            if task is not None and self._tasks.get(session_id) is task:
                self._tasks.pop(session_id, None)
            cleanup = self._cleanup_tasks.get(session_id)
            if restart and (cleanup is None or cleanup.done()):
                self.ensure_task(session_id)
            return
        task.cancel()
        try:
            await asyncio.wait({task}, timeout=TASK_CLEANUP_GRACE_SECONDS)
        except asyncio.CancelledError:
            self._add_cleanup_waiter(session_id, task, restart=restart)
            raise
        if task.done():
            await asyncio.gather(task, return_exceptions=True)
            if self._tasks.get(session_id) is task:
                self._tasks.pop(session_id, None)
            if restart:
                self.ensure_task(session_id)
            return
        self._add_cleanup_waiter(session_id, task, restart=restart)

    def retire_command_task(self, session_id: UUID, task: asyncio.Task[object]) -> None:
        """Cancel a timed-out answer/read task and let the one cleanup task reap it."""

        task.cancel()
        self._add_cleanup_waiter(session_id, task)

    def _add_cleanup_waiter(
        self,
        session_id: UUID,
        task: asyncio.Task[object],
        *,
        restart: bool = False,
    ) -> asyncio.Task[None]:
        """Add work to the one background cleanup task allowed for this session."""

        if restart:
            self._cleanup_restart.add(session_id)
        self._cleanup_waiters.setdefault(session_id, set()).add(task)
        existing = self._cleanup_tasks.get(session_id)
        if existing is not None and not existing.done():
            return existing
        cleanup_task = asyncio.create_task(
            self._run_cleanup(session_id), name=f"runner-cleanup-{session_id}"
        )
        self._cleanup_tasks[session_id] = cleanup_task

        def _cleanup_done(done: asyncio.Task[None], sid: UUID = session_id) -> None:
            if self._cleanup_tasks.get(sid) is done:
                self._cleanup_tasks.pop(sid, None)
            if not done.cancelled():
                with contextlib.suppress(BaseException):
                    done.exception()

        cleanup_task.add_done_callback(_cleanup_done)
        return cleanup_task

    async def _run_cleanup(self, session_id: UUID) -> None:
        """Wait for every registered unwind of one session; then start one task if asked."""

        try:
            while True:
                waiters = set(self._cleanup_waiters.get(session_id, set()))
                if not waiters:
                    break
                await asyncio.gather(*waiters, return_exceptions=True)
                self._cleanup_waiters.get(session_id, set()).difference_update(waiters)
                if self._tasks.get(session_id) in waiters:
                    self._tasks.pop(session_id, None)
        finally:
            self._cleanup_waiters.pop(session_id, None)
            if self._cleanup_tasks.get(session_id) is asyncio.current_task():
                self._cleanup_tasks.pop(session_id, None)
            if session_id in self._cleanup_restart:
                self._cleanup_restart.discard(session_id)
                if self.ready:
                    self.ensure_task(session_id)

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
        async with asyncio.timeout(COMMAND_TIMEOUT_SECONDS):
            async with self._control_lock(session_id):
                epoch = await self._command_epoch()
                # A task may still be sleeping between ticks when a test or operator
                # paused the row directly in SQL. Cancel it before the resume
                # transaction; a genuinely RUNNING session keeps its one task.
                current = await self._current_state(session_id)
                was_paused = current in {"OPERATOR_PAUSED", "RESTART_PAUSED"}
                if was_paused:
                    await self._retire_task(session_id)
                state = await resume_session_transaction(
                    self.app_pool,
                    session_id=session_id,
                    owner_epoch=epoch,
                    limits=self.limits,
                )
                if state.state is RunnerStatus.RUNNING:
                    if was_paused:
                        self._speed.reset(session_id)
                        self._record_progress(session_id, state.speed, state.sim_ms)
                    self.ensure_task(session_id)
                else:
                    self._speed.reset(session_id)
                return state
