"""The shared observation barrier of a three-session bundle.

Every session of a bundle stops once at its bundle's barrier second: the runner row
becomes ``OPERATOR_PAUSED`` with reason ``BARRIER`` and one ``SESSION_PAUSED`` event
is written. No ``ASSESSMENT_CHANGED`` is written for that stop: the state at the
barrier is the state of the last tick that reached the barrier second. A later
``resume`` goes on from the same second and never stops at the barrier again; a
restart at the barrier leaves a paused session paused.

The tick transaction calls :func:`pause_at_barrier` after it has locked the runner
row and checked that the row is RUNNING for this owner epoch and second. The call
runs inside that transaction and returns the new internal event cursor when it
paused the session, or ``None`` when this tick is not the barrier stop. The caller
must then stop ticking the task instead of committing the planned tick.

The module deliberately imports ``SessionRuntime`` only for type checking: the
runner store imports this module, and the barrier must not import the store back.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from ota_sim.persistence.events import SessionPausedPayload, append_event
from ota_sim.runner.limits import Limits

if TYPE_CHECKING:
    from ota_sim.runner.store import SessionRuntime

_BARRIER_SECOND_SQL = text(
    "SELECT c.barrier_sim_ms FROM runner.comparison_sessions AS cs "
    "JOIN runner.comparisons AS c ON c.id = cs.comparison_id "
    "WHERE cs.session_id = :session_id"
)
_BARRIER_PAUSED_SQL = text(
    "SELECT 1 FROM runner.session_events "
    "WHERE session_id = :session_id AND event_type = 'SESSION_PAUSED' "
    "AND payload->>'reason' = 'BARRIER' LIMIT 1"
)


async def barrier_second(conn: AsyncConnection, session_id: Any) -> int | None:
    """The barrier second of the one bundle the session belongs to, or None."""

    value = (
        await conn.execute(_BARRIER_SECOND_SQL, {"session_id": session_id})
    ).scalar_one_or_none()
    return None if value is None else int(value)


async def pause_at_barrier(
    conn: AsyncConnection,
    runtime: SessionRuntime,
    row: Mapping[str, Any],
    *,
    limits: Limits | None = None,
) -> int | None:
    """Stop a bundle session once at its barrier second, inside the tick transaction.

    ``row`` is the locked ``runner.runner_states`` row the caller has already
    checked as RUNNING for this owner epoch, second and speed. ``row["sim_ms"]``
    is the stored second to compare with the barrier: the in-memory ``runtime``
    may already have been advanced by the tick plan and is never used for the
    barrier decision or the event time.

    Returns the new internal ``last_event_id`` when the session was paused, else
    None. Nothing is written unless the row is updated and the pause event is
    appended in the same transaction.
    """

    limits = limits or Limits()
    if row["runner_state"] != "RUNNING":
        return None
    sim_ms = int(row["sim_ms"])
    last_event_id = int(row["last_event_id"])
    barrier = await barrier_second(conn, runtime.session_id)
    if barrier is None or sim_ms != barrier:
        return None
    # A resumed session visits the barrier second again and must not stop there
    # twice. The pause event is the one durable record of the stop.
    if (
        await conn.execute(_BARRIER_PAUSED_SQL, {"session_id": runtime.session_id})
    ).scalar_one_or_none() is not None:
        return None
    # The last event row is reserved for RESOURCE_LIMIT. A barrier stop that would
    # take it is not written; the normal tick path ends the session at the limit.
    if last_event_id >= limits.max_event_rows - 1:
        return None

    stopped = (
        await conn.execute(
            text(
                "UPDATE runner.runner_states SET runner_state = 'OPERATOR_PAUSED', "
                "pause_reason = 'BARRIER' WHERE session_id = :session_id "
                "AND owner_epoch = :owner_epoch AND sim_ms = :sim_ms "
                "AND runner_state = 'RUNNING' RETURNING 1"
            ),
            {
                "session_id": runtime.session_id,
                "owner_epoch": int(row["owner_epoch"]),
                "sim_ms": sim_ms,
            },
        )
    ).scalar_one_or_none()
    if stopped is None:
        return None
    record = await append_event(
        conn,
        runtime.session_id,
        SessionPausedPayload(reason="BARRIER"),
        sim_ms=sim_ms,
    )
    return int(record.event_id)
