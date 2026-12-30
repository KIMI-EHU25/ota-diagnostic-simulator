"""Writes performed through the application pool.

Creating a session is one transaction over all six session tables. Any failure -
a missing reference, a validation error or a database trigger - rolls the whole
transaction back, so nothing is left behind. The writer never starts a runner.
"""

from __future__ import annotations

import json
import uuid
from typing import Any
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import text

from ota_sim import ENGINE_VERSION
from ota_sim.api.errors import ApiError
from ota_sim.api.readiness import require_default_policy
from ota_sim.diagnostics.policy import load_default_policy
from ota_sim.persistence.events import SessionCreatedPayload, append_event
from ota_sim.persistence.pools import ApplicationPool
from ota_sim.runner.config import LIMIT_LOCK_KEY
from ota_sim.runner.limits import Limits
from ota_sim.runner.store import LimitExceeded
from ota_sim.simulation.config import SimulationConfig

_CREATE_SESSION_SQL = text(
    """
    INSERT INTO runner.update_sessions
        (id, vehicle_id, starting_version, target_version, policy_hash, engine_version)
    VALUES (:id, :vehicle_id, :starting_version, :target_version, :policy_hash, :engine_version)
    """
)
_CREATE_RUNNER_STATE_SQL = text(
    """
    INSERT INTO runner.runner_states
        (session_id, runner_state, speed, sim_ms, last_event_id, owner_epoch)
    VALUES (:session_id, 'CREATED', :speed, 0, 0, 0)
    """
)
_CREATE_SUMMARY_SQL = text(
    """
    INSERT INTO observed.session_summaries
        (session_id, observed_outcome, duplicate_count, late_count)
    VALUES (:session_id, 'PENDING', 0, 0)
    """
)
_CREATE_CONFIG_SQL = text(
    """
    INSERT INTO private.simulation_configs
        (session_id, scenario_preset_id, seed, config, config_schema_version)
    VALUES (:session_id, :scenario_preset_id, :seed, CAST(:config AS jsonb), 1)
    """
)
_CREATE_TRUTH_SQL = text(
    """
    INSERT INTO private.session_truth
        (session_id, internal_outcome, failure_reason, installed_version)
    VALUES (:session_id, 'PENDING', NULL, :installed_version)
    """
)


def _json_object(value: object) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        loaded = json.loads(value)
        if isinstance(loaded, dict):
            return loaded
    raise ValueError("stored value is not a JSON object")


def _session_config(
    preset_config: object,
    *,
    vehicle: Any,
    target_version: str,
    seed: int,
) -> SimulationConfig:
    """Overlay the chosen vehicle, target version and seed onto the preset."""

    base = SimulationConfig.model_validate(_json_object(preset_config))
    merged = base.model_dump(mode="python")
    merged.update(
        vehicle_id=vehicle["synthetic_code"],
        vehicle_profile=vehicle["profile"],
        initial_version=vehicle["last_confirmed_version"],
        target_version=target_version,
        seed=seed,
    )
    return SimulationConfig.model_validate(merged)


async def create_vehicle(
    pool: ApplicationPool,
    *,
    synthetic_code: str,
    profile: str,
    last_confirmed_version: str,
) -> UUID:
    """Insert one vehicle and return its id. A used code raises a 409 ApiError."""

    vehicle_id = uuid.uuid4()
    async with pool.begin() as conn:
        inserted = (
            await conn.execute(
                text(
                    """
                    INSERT INTO observed.vehicles
                        (id, synthetic_code, profile, last_confirmed_version)
                    VALUES (:id, :synthetic_code, :profile, :last_confirmed_version)
                    ON CONFLICT (synthetic_code) DO NOTHING
                    RETURNING id
                    """
                ),
                {
                    "id": vehicle_id,
                    "synthetic_code": synthetic_code,
                    "profile": profile,
                    "last_confirmed_version": last_confirmed_version,
                },
            )
        ).scalar_one_or_none()
    if inserted is None:
        raise ApiError(
            409,
            "CONFLICT",
            details={"errors": [{"location": "body.synthetic_code", "reason": "already_exists"}]},
        )
    return vehicle_id


async def create_session(
    pool: ApplicationPool,
    *,
    vehicle_id: UUID,
    scenario_id: UUID,
    target_version: str,
    seed: int,
    speed: int | str,
    limits: Limits | None = None,
    batch_size: int = 1,
) -> UUID:
    """Create the six rows of a new session and event 1 in one transaction.

    The stored-session count and this insert are one transaction under the
    transaction-scoped limit advisory lock (after the ownership row FOR SHARE).
    ``batch_size`` is the one creation-function check for a future batch route;
    a batch larger than the configured limit is refused before any row is written.
    """

    limits = limits or Limits()
    if type(batch_size) is not int or batch_size < 1:
        raise ValueError("batch_size must be a positive integer")
    if batch_size > limits.max_batch_sessions:
        raise LimitExceeded(
            "batch_sessions",
            limits.max_batch_sessions,
            batch_size,
            f"Split the batch into at most {limits.max_batch_sessions} sessions.",
        )

    session_id = uuid.uuid4()
    speed_text = "instant" if speed == "instant" else str(speed)

    async with pool.begin() as conn:
        # Ownership FOR SHARE first (same order as commands and takeover), then the
        # fixed transaction advisory lock that serializes the limit count and insert.
        await conn.execute(text("SELECT epoch FROM runner.runner_ownership FOR SHARE"))
        await conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LIMIT_LOCK_KEY})
        await require_default_policy(conn)
        stored = int(
            (await conn.execute(text("SELECT count(*) FROM runner.update_sessions"))).scalar_one()
        )
        if stored >= limits.max_sessions:
            raise LimitExceeded(
                "stored_sessions",
                limits.max_sessions,
                stored,
                "No session is deleted automatically; remove sessions or raise the "
                "configured limit.",
            )
        vehicle = (
            (
                await conn.execute(
                    text(
                        "SELECT id, synthetic_code, profile, last_confirmed_version "
                        "FROM observed.vehicles WHERE id = :vehicle_id"
                    ),
                    {"vehicle_id": vehicle_id},
                )
            )
            .mappings()
            .first()
        )
        if vehicle is None:
            raise ApiError.validation("body.vehicle_id", "not_found")

        preset = (
            (
                await conn.execute(
                    text("SELECT id, config FROM private.scenario_presets WHERE id = :scenario_id"),
                    {"scenario_id": scenario_id},
                )
            )
            .mappings()
            .first()
        )
        if preset is None:
            raise ApiError.validation("body.scenario_id", "not_found")

        starting_version = vehicle["last_confirmed_version"]
        if target_version == starting_version:
            raise ApiError.validation("body.target_version", "same_as_starting_version")

        try:
            config = _session_config(
                preset["config"],
                vehicle=vehicle,
                target_version=target_version,
                seed=seed,
            )
        except (ValidationError, ValueError):
            # The preset is server-owned data; a bad preset is an internal fault.
            raise ApiError(500, "INTERNAL_ERROR") from None

        await conn.execute(
            _CREATE_SESSION_SQL,
            {
                "id": session_id,
                "vehicle_id": vehicle_id,
                "starting_version": starting_version,
                "target_version": target_version,
                "policy_hash": load_default_policy().policy_hash,
                "engine_version": ENGINE_VERSION,
            },
        )
        await conn.execute(
            _CREATE_RUNNER_STATE_SQL,
            {"session_id": session_id, "speed": speed_text},
        )
        await conn.execute(_CREATE_SUMMARY_SQL, {"session_id": session_id})
        await conn.execute(
            _CREATE_CONFIG_SQL,
            {
                "session_id": session_id,
                "scenario_preset_id": scenario_id,
                "seed": seed,
                "config": json.dumps(
                    config.model_dump(mode="json"),
                    ensure_ascii=False,
                    separators=(",", ":"),
                ),
            },
        )
        await conn.execute(
            _CREATE_TRUTH_SQL,
            {"session_id": session_id, "installed_version": starting_version},
        )
        await append_event(
            conn,
            session_id,
            SessionCreatedPayload(
                vehicle_id=vehicle_id,
                starting_version=starting_version,
                target_version=target_version,
            ),
            sim_ms=0,
        )

    return session_id
