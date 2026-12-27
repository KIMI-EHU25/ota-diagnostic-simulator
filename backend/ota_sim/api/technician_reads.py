"""Reads that build technician responses.

Every function in this module accepts a :class:`TechnicianPool` and nothing else.
It reads only the technician views, with explicit columns, so a technician response
cannot carry a column the view does not expose.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text

from ota_sim.api.pagination import SessionCursor, VehicleCursor
from ota_sim.persistence.pools import TechnicianPool


def _require_technician_pool(pool: object) -> TechnicianPool:
    """Refuse anything but a technician pool at runtime, not only in annotations."""

    if not isinstance(pool, TechnicianPool):
        raise TypeError("technician reads require a TechnicianPool")
    return pool


_VEHICLE_COLUMNS = "id, synthetic_code, profile, last_confirmed_version, created_at"
_SESSION_COLUMNS = (
    "id, vehicle_id, starting_version, target_version, runner_state, pause_reason, speed, "
    "sim_ms, last_event_id, observed_outcome, duplicate_count, late_count, policy_hash, "
    "engine_version, created_at, started_at, finished_at, synthetic_code, vehicle_profile"
)


async def get_vehicle(pool: TechnicianPool, vehicle_id: UUID) -> dict[str, Any] | None:
    """Return one row of technician.vehicles, or None."""

    pool = _require_technician_pool(pool)
    query = text(f"SELECT {_VEHICLE_COLUMNS} FROM technician.vehicles WHERE id = :vehicle_id")
    async with pool.connect() as conn:
        row = (await conn.execute(query, {"vehicle_id": vehicle_id})).mappings().first()
    return dict(row) if row is not None else None


async def list_vehicles(
    pool: TechnicianPool,
    *,
    limit: int,
    after: VehicleCursor | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Return up to ``limit`` vehicles, newest first, and whether more follow.

    Ordering is ``created_at DESC, id DESC``; the cursor is the last row's pair.
    """

    pool = _require_technician_pool(pool)
    sql = f"SELECT {_VEHICLE_COLUMNS} FROM technician.vehicles"
    params: dict[str, Any] = {"limit": limit + 1}
    if after is not None:
        sql += (
            " WHERE (created_at, id) < "
            "(CAST(:after_created AS timestamptz), CAST(:after_id AS uuid))"
        )
        params["after_created"] = after.created_at
        params["after_id"] = after.id
    sql += " ORDER BY created_at DESC, id DESC LIMIT :limit"
    async with pool.connect() as conn:
        rows = (await conn.execute(text(sql), params)).mappings().all()
    items = [dict(row) for row in rows[:limit]]
    return items, len(rows) > limit


async def get_session(pool: TechnicianPool, session_id: UUID) -> dict[str, Any] | None:
    """Return one row of technician.sessions, or None."""

    pool = _require_technician_pool(pool)
    query = text(f"SELECT {_SESSION_COLUMNS} FROM technician.sessions WHERE id = :session_id")
    async with pool.connect() as conn:
        row = (await conn.execute(query, {"session_id": session_id})).mappings().first()
    return dict(row) if row is not None else None


async def list_sessions(
    pool: TechnicianPool,
    *,
    limit: int,
    after: SessionCursor | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    """Return up to ``limit`` sessions, newest first, and whether more follow.

    Ordering is ``created_at DESC, id DESC``; the cursor is the last row's pair.
    """

    pool = _require_technician_pool(pool)
    sql = f"SELECT {_SESSION_COLUMNS} FROM technician.sessions"
    params: dict[str, Any] = {"limit": limit + 1}
    if after is not None:
        sql += (
            " WHERE (created_at, id) < "
            "(CAST(:after_created AS timestamptz), CAST(:after_id AS uuid))"
        )
        params["after_created"] = after.created_at
        params["after_id"] = after.id
    sql += " ORDER BY created_at DESC, id DESC LIMIT :limit"
    async with pool.connect() as conn:
        rows = (await conn.execute(text(sql), params)).mappings().all()
    items = [dict(row) for row in rows[:limit]]
    return items, len(rows) > limit
