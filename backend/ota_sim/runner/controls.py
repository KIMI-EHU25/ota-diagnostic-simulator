"""One-transaction control commands: pause, cancel and speed."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from ota_sim.persistence.events import (
    RestartReason,
    SessionCancelledPayload,
    SessionPausedPayload,
    SpeedChangedPayload,
    append_event,
)
from ota_sim.persistence.pools import ApplicationPool
from ota_sim.runner.db import emit_runner_log, event_log_fits
from ota_sim.runner.limits import Limits
from ota_sim.runner.state import RunnerState, RunnerStatus, allowed_commands
from ota_sim.runner.store import (
    SessionConflict,
    SessionNotFound,
    StaleOwner,
    StateUnreadable,
    event_budget,
    read_observed_outcome,
    write_resource_limit,
)


@dataclass(frozen=True)
class ControlOutcome:
    """The state after one committed command and whether anything changed."""

    state: RunnerState
    changed: bool


async def _lock_current(conn: AsyncConnection, session_id: UUID, owner_epoch: int) -> RunnerState:
    owner = (
        await conn.execute(text("SELECT epoch FROM runner.runner_ownership FOR SHARE"))
    ).scalar_one_or_none()
    if owner is None or int(owner) != owner_epoch:
        raise StaleOwner()
    row = (
        (
            await conn.execute(
                text(
                    "SELECT * FROM runner.runner_states WHERE session_id = :session_id FOR UPDATE"
                ),
                {"session_id": session_id},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        raise SessionNotFound()
    return RunnerState.from_row(row)


def _conflict(state: RunnerState, allowed: tuple[str, ...] | None = None) -> SessionConflict:
    return SessionConflict(
        state.state, allowed if allowed is not None else allowed_commands(state.state)
    )


def _speed_text(speed: int | str) -> str:
    return "instant" if speed == "instant" else str(speed)


def _finished(state: RunnerState, event_id: int) -> RunnerState:
    return state.model_copy(
        update={
            "state": RunnerStatus.FINISHED,
            "stop_reason": "RESOURCE_LIMIT",
            "pause_reason": None,
            "finished_at": datetime.now(UTC),
            "last_event_id": event_id,
        }
    )


async def _end_at_event_limit(
    conn: AsyncConnection, state: RunnerState, limits: Limits
) -> ControlOutcome:
    """The command's next event would not fit below the reserved row: only the limit ends it."""

    current = await read_observed_outcome(conn, state.session_id)
    event_id, _outcome = await write_resource_limit(
        conn,
        session_id=state.session_id,
        sim_ms=state.sim_ms,
        last_event_id=state.last_event_id,
        resource="event_rows",
        limit=limits.max_event_rows,
        current_outcome=current,
    )
    return ControlOutcome(state=_finished(state, event_id), changed=True)


async def _after_command_event(
    conn: AsyncConnection,
    state: RunnerState,
    event_id: int,
    limits: Limits,
    budget: str,
) -> ControlOutcome:
    """Finish with RESOURCE_LIMIT if this command leaves only the reserved row."""

    if budget == "finish_after":
        current = await read_observed_outcome(conn, state.session_id)
        limit_id, _outcome = await write_resource_limit(
            conn,
            session_id=state.session_id,
            sim_ms=state.sim_ms,
            last_event_id=event_id,
            resource="event_rows",
            limit=limits.max_event_rows,
            current_outcome=current,
        )
        return ControlOutcome(state=_finished(state, limit_id), changed=True)
    return ControlOutcome(state=state, changed=True)


async def pause_session_transaction(
    pool: ApplicationPool,
    *,
    session_id: UUID,
    owner_epoch: int,
    limits: Limits | None = None,
) -> ControlOutcome:
    """RUNNING -> OPERATOR_PAUSED; either paused state is unchanged; otherwise 409."""

    limits = limits or Limits()
    async with pool.begin() as conn:
        state = await _lock_current(conn, session_id, owner_epoch)
        if state.state in {RunnerStatus.OPERATOR_PAUSED, RunnerStatus.RESTART_PAUSED}:
            return ControlOutcome(state=state, changed=False)
        if state.state is not RunnerStatus.RUNNING:
            raise _conflict(state)
        if state.owner_epoch != owner_epoch:
            raise StaleOwner()
        if not await event_log_fits(conn, session_id, state.last_event_id):
            # A pause needs its event; only cancel is still possible on this log.
            raise SessionConflict(state.state, ("cancel",))
        budget = event_budget(state.last_event_id, 1, limits.max_event_rows)
        if budget == "finish_instead":
            return await _end_at_event_limit(conn, state, limits)
        record = await append_event(
            conn,
            session_id,
            SessionPausedPayload(reason="OPERATOR"),
            sim_ms=state.sim_ms,
        )
        await conn.execute(
            text(
                "UPDATE runner.runner_states SET runner_state = 'OPERATOR_PAUSED', "
                "pause_reason = 'OPERATOR', owner_epoch = :epoch WHERE session_id = :session_id"
            ),
            {"session_id": session_id, "epoch": owner_epoch},
        )
        paused = state.model_copy(
            update={
                "state": RunnerStatus.OPERATOR_PAUSED,
                "pause_reason": "OPERATOR",
                "owner_epoch": owner_epoch,
                "last_event_id": record.event_id,
            }
        )
        return await _after_command_event(conn, paused, record.event_id, limits, budget)


async def cancel_session_transaction(
    pool: ApplicationPool, *, session_id: UUID, owner_epoch: int
) -> ControlOutcome:
    """CREATED/RUNNING/either paused -> CANCELLED; CANCELLED unchanged; FINISHED 409.

    Cancellation always has its own event and never writes RESOURCE_LIMIT, even when
    the event limit was lowered below the rows already stored.
    """

    damaged: tuple[UUID, int] | None = None
    async with pool.begin() as conn:
        state = await _lock_current(conn, session_id, owner_epoch)
        if state.state is RunnerStatus.FINISHED:
            raise _conflict(state)
        if state.state is RunnerStatus.CANCELLED:
            return ControlOutcome(state=state, changed=False)

        last_event_id = state.last_event_id
        if await event_log_fits(conn, session_id, state.last_event_id):
            record = await append_event(
                conn,
                session_id,
                SessionCancelledPayload(),
                sim_ms=state.sim_ms,
            )
            last_event_id = record.event_id
        else:
            # The log cannot take an event number that fits it. Cancellation still
            # works: no event is written; one safe line names the session.
            damaged = (session_id, state.sim_ms)

        now = datetime.now(UTC)
        await conn.execute(
            text(
                "UPDATE runner.runner_states SET runner_state = 'CANCELLED', "
                "stop_reason = 'CANCELLED', pause_reason = NULL, finished_at = :now "
                "WHERE session_id = :session_id"
            ),
            {"session_id": session_id, "now": now},
        )
    if damaged is not None:
        emit_runner_log(
            "cancelled",
            session_id=damaged[0],
            sim_ms=damaged[1],
            reason=RestartReason.STATE_UNREADABLE.value,
            error=StateUnreadable("event cursor mismatch"),
        )
    return ControlOutcome(
        state=state.model_copy(
            update={
                "state": RunnerStatus.CANCELLED,
                "stop_reason": "CANCELLED",
                "pause_reason": None,
                "finished_at": now,
                "last_event_id": last_event_id,
            }
        ),
        changed=True,
    )


async def set_speed_transaction(
    pool: ApplicationPool,
    *,
    session_id: UUID,
    owner_epoch: int,
    speed: int | str,
    limits: Limits | None = None,
) -> ControlOutcome:
    """Change the stored waiting speed on a nonterminal session; same speed is a no-op."""

    limits = limits or Limits()
    async with pool.begin() as conn:
        state = await _lock_current(conn, session_id, owner_epoch)
        if state.state in {RunnerStatus.FINISHED, RunnerStatus.CANCELLED}:
            raise _conflict(state)
        if not await event_log_fits(conn, session_id, state.last_event_id):
            raise SessionConflict(state.state, ("cancel",))
        if state.speed == speed:
            return ControlOutcome(state=state, changed=False)
        budget = event_budget(state.last_event_id, 1, limits.max_event_rows)
        if budget == "finish_instead":
            return await _end_at_event_limit(conn, state, limits)
        record = await append_event(
            conn,
            session_id,
            SpeedChangedPayload(old_speed=state.speed, new_speed=speed),
            sim_ms=state.sim_ms,
        )
        await conn.execute(
            text("UPDATE runner.runner_states SET speed = :speed WHERE session_id = :session_id"),
            {"session_id": session_id, "speed": _speed_text(speed)},
        )
        changed = state.model_copy(update={"speed": speed, "last_event_id": record.event_id})
        return await _after_command_event(conn, changed, record.event_id, limits, budget)
