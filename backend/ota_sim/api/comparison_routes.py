"""comparison: the two-or-three-session comparison and the three-session bundle.

``GET /sessions/compare`` reads all requested sessions in one read-only REPEATABLE
READ moment, in the order of the ids, and compares them through the contract model.
The static route is registered (and, if needed, moved) before ``/sessions/{id}``.

``POST /comparisons/50`` creates three new synthetic sessions for the presets
``actual_stall``, ``stale_display`` and ``missing_telemetry`` (seed 42, version 1) in
one transaction under the same ownership-row, limit-lock, rows order that
``POST /sessions`` uses. The cases are assigned in a random order that is stored
without a label. Nothing is started. A second request with the same Idempotency-Key
and the same body returns the original bundle (200, ``Idempotency-Replayed: true``);
the same key with another body is 409. Fewer than three free stored places is 429 and
leaves nothing stored.
"""

from __future__ import annotations

import hashlib
import json
import logging
import random
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Header, Query, Request
from fastapi.responses import Response
from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncConnection

from ota_sim.api import contract_models as contract
from ota_sim.api import schemas, writes
from ota_sim.api import technician_views as views
from ota_sim.api.errors import ApiError
from ota_sim.api.readiness import require_default_policy
from ota_sim.api.report_routes import BASE_ERRORS, NEW_SESSION_503
from ota_sim.persistence.pools import ApplicationPool, TechnicianPool
from ota_sim.persistence.settings import Settings
from ota_sim.runner.config import LIMIT_LOCK_KEY
from ota_sim.runner.limits import Limits
from ota_sim.runner.store import LimitExceeded

logger = logging.getLogger("ota_sim.api.comparison")

PRESETS = ("actual_stall", "stale_display", "missing_telemetry")
BUNDLE_SEED = 42
BARRIER_SIM_MS = 640_000
STARTING_VERSION = "SYN-1.4.0"
VEHICLE_PROFILE = "synthetic-sedan-lr-v1"
IDEMPOTENCY_PATTERN = r"^[A-Za-z0-9._:-]{8,128}$"

_ERROR_CONFLICT = {
    "model": schemas.ErrorEnvelope,
    "description": "The state or an earlier request does not allow this; details say why.",
}
_ERROR_404 = {"model": schemas.ErrorEnvelope, "description": "Unknown id."}
_ERROR_429 = {
    "model": schemas.ErrorEnvelope,
    "description": "A limit is reached; details name limit, value, current number and what to do.",
}
_ERROR_200_BUNDLE = {
    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/BundleOut"}}},
    "description": "The same key and body again: the first answer.",
}


def _responses(
    *,
    not_found: bool = False,
    conflict: bool = False,
    limit: bool = False,
    extra: dict[int | str, dict[str, Any]] | None = None,
) -> dict[int | str, dict[str, Any]]:
    responses = dict(BASE_ERRORS)
    if not_found:
        responses[404] = _ERROR_404
    if conflict:
        responses[409] = _ERROR_CONFLICT
    if limit:
        responses[429] = _ERROR_429
    if extra:
        responses.update(extra)
    return responses


def _check_query(request: Request, allowed: frozenset[str]) -> None:
    seen: set[str] = set()
    for key, _value in request.query_params.multi_items():
        if key not in allowed:
            raise ApiError.validation("query", "unknown_parameter")
        if key in seen:
            raise ApiError.validation("query", "duplicate_parameter")
        seen.add(key)


def _refused(what: str, exc: BaseException) -> ApiError:
    """The reason only in the log; never a stored or submitted value."""

    logger.error("contract refused %s: %s", what, type(exc).__name__)
    return ApiError(500, "INTERNAL_ERROR")


async def _rows(conn: AsyncConnection, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    result = await conn.execute(text(sql), params)
    return [dict(row) for row in result.mappings().all()]


async def _one(conn: AsyncConnection, sql: str, params: dict[str, Any]) -> dict[str, Any] | None:
    result = await conn.execute(text(sql), params)
    row = result.mappings().first()
    return dict(row) if row is not None else None


def _parse_ids(raw: str) -> tuple[UUID, ...]:
    parts = raw.split(",")
    if len(parts) not in (2, 3):
        raise ApiError.validation("query.ids", "two_or_three_different_ids")
    try:
        ids = tuple(UUID(part) for part in parts)
    except (ValueError, AttributeError):
        raise ApiError.validation("query.ids", "invalid") from None
    if len(set(ids)) != len(ids):
        raise ApiError.validation("query.ids", "two_or_three_different_ids")
    return ids


async def _barrier_rows(conn: AsyncConnection, ids: tuple[UUID, ...]) -> list[dict[str, Any]]:
    statement = text(
        "SELECT comparison_id, barrier_sim_ms, session_id "
        "FROM technician.comparison_sessions WHERE session_id IN :ids"
    ).bindparams(bindparam("ids", expanding=True))
    result = await conn.execute(statement, {"ids": list(ids)})
    return [dict(row) for row in result.mappings().all()]


def comparison_answer(
    items: tuple[contract.Snapshot, ...],
    read_at: datetime,
    barrier_rows: list[dict[str, Any]],
) -> contract.Comparison:
    """The notices and the barrier are calculated again from the items."""

    same = len({item.evaluated_sim_ms for item in items}) == 1
    notices: list[str] = []
    if not same:
        notices.append("DIFFERENT_VIRTUAL_TIMES")
    if len({item.policy.hash for item in items}) > 1:
        notices.append("DIFFERENT_POLICIES")
    sizes = [
        reading.value
        if reading.state == "CURRENT"
        else reading.last.value
        if reading.last is not None
        else None
        for reading in (item.readings.package_size_bytes for item in items)
    ]
    if len({size for size in sizes if size is not None}) > 1:
        notices.append("DIFFERENT_PACKAGE_SIZES")
    if None in sizes:
        notices.append("PACKAGE_SIZE_UNKNOWN")
    if any(item.session.runner_state == "CREATED" for item in items):
        notices.append("NOT_ALL_STARTED")

    barrier: contract.Barrier | None = None
    if len(barrier_rows) == len(items) and len({row["comparison_id"] for row in barrier_rows}) == 1:
        row = barrier_rows[0]
        barrier_sim_ms = int(row["barrier_sim_ms"])
        barrier = contract.Barrier(
            comparison_id=row["comparison_id"],
            barrier_sim_ms=barrier_sim_ms,
            sessions_in_bundle=3,
            all_at_barrier=all(
                item.evaluated_sim_ms == barrier_sim_ms
                and item.session.runner_state == "OPERATOR_PAUSED"
                and item.session.pause_reason == "BARRIER"
                for item in items
            ),
        )
    try:
        return contract.Comparison.model_validate(
            {
                "items": tuple(items),
                "read_at": read_at,
                "same_virtual_time": same,
                "barrier": barrier,
                "notices": tuple(notices),
            }
        )
    except ValueError as exc:
        raise _refused("comparison", exc) from None


# ---------------------------------------------------------------------------
# Bundle creation
# ---------------------------------------------------------------------------


class _SharedTransaction:
    """The one-pool.begin() shape that ``writes.create_session`` needs.

    ``create_session`` owns its transaction when called through POST /sessions.
    Here the whole bundle is one transaction, so the same function is given the
    already-open connection and never commits it on its own.
    """

    def __init__(self, conn: AsyncConnection) -> None:
        self._conn = conn

    def begin(self) -> Any:
        @asynccontextmanager
        async def shared() -> AsyncIterator[AsyncConnection]:
            yield self._conn

        return shared()


def _request_sha256(body: contract.BundleIn) -> str:
    canonical = json.dumps(
        body.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _limit_error(error: LimitExceeded) -> ApiError:
    return ApiError(
        429,
        "LIMIT_EXCEEDED",
        message=(
            "Three free stored-session places are needed; nothing is stored. "
            f"Limit {error.limit} reached: {error.current} of {error.limit_value}."
        ),
        details={
            "limit": error.limit,
            "limit_value": error.limit_value,
            "current": error.current,
            "action": error.action,
        },
    )


def _bundle_out(comparison: dict[str, Any], sessions: list[dict[str, Any]]) -> contract.BundleOut:
    try:
        return contract.BundleOut.model_validate(
            {
                "comparison_id": comparison["id"],
                "session_ids": tuple(row["session_id"] for row in sessions),
                "barrier_sim_ms": int(comparison["barrier_sim_ms"]),
                "created_at": comparison["created_at"],
            }
        )
    except ValueError as exc:
        raise _refused("bundle", exc) from None


async def create_bundle(
    app_pool: ApplicationPool,
    *,
    body: contract.BundleIn,
    idempotency_key: str,
    settings: Settings | None,
) -> tuple[contract.BundleOut, bool]:
    """One transaction: replay/conflict, free places, then the three sessions.

    Returns the answer and whether it is a replay (same key and body). The caller
    maps the answer to 201 or 200.
    """

    limits = settings.limits if settings is not None else Limits()
    request_hash = _request_sha256(body)

    async with app_pool.begin() as conn:
        # Lock order as for creating a session: ownership row, limit lock, rows.
        await conn.execute(text("SELECT epoch FROM runner.runner_ownership FOR SHARE"))
        await conn.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": LIMIT_LOCK_KEY})

        existing = await _one(
            conn,
            "SELECT id, idempotency_key, request_sha256, barrier_sim_ms, created_at "
            "FROM runner.comparisons WHERE idempotency_key = :key",
            {"key": idempotency_key},
        )
        if existing is not None:
            if existing["request_sha256"] != request_hash:
                raise ApiError(
                    409,
                    "CONFLICT",
                    message="This Idempotency-Key was already used with a different request.",
                    details={"reason": "idempotency_key_reused"},
                )
            sessions = await _rows(
                conn,
                "SELECT session_id FROM runner.comparison_sessions "
                "WHERE comparison_id = :comparison_id ORDER BY position",
                {"comparison_id": existing["id"]},
            )
            return _bundle_out(existing, sessions), True

        await require_default_policy(conn)
        current = int(
            (await conn.execute(text("SELECT count(*) FROM runner.update_sessions"))).scalar_one()
        )
        if current + 3 > limits.max_sessions:
            raise ApiError(
                429,
                "LIMIT_EXCEEDED",
                message=(
                    "Three free stored-session places are needed; nothing is stored. "
                    f"Limit stored_sessions reached: {current} of {limits.max_sessions}."
                ),
                details={
                    "limit": "stored_sessions",
                    "limit_value": limits.max_sessions,
                    "current": current,
                    "action": (
                        "No session is deleted automatically; remove sessions or raise the "
                        "configured limit."
                    ),
                },
            )

        comparison_id = uuid4()
        inserted = await _one(
            conn,
            "INSERT INTO runner.comparisons (id, idempotency_key, request_sha256, "
            "barrier_sim_ms) VALUES (:id, :key, :hash, :barrier) "
            "RETURNING id, barrier_sim_ms, created_at",
            {
                "id": comparison_id,
                "key": idempotency_key,
                "hash": request_hash,
                "barrier": BARRIER_SIM_MS,
            },
        )
        if inserted is None:  # pragma: no cover - RETURNING always gives the row
            raise ApiError(500, "INTERNAL_ERROR")

        cases = list(PRESETS)
        random.SystemRandom().shuffle(cases)
        shared = _SharedTransaction(conn)
        sessions: list[dict[str, Any]] = []
        for position, case in enumerate(cases, 1):
            vehicle_id = uuid4()
            synthetic_code = f"SYN-{comparison_id.hex[:12]}-{position}"
            await conn.execute(
                text(
                    "INSERT INTO observed.vehicles "
                    "(id, synthetic_code, profile, last_confirmed_version) "
                    "VALUES (:id, :code, :profile, :version)"
                ),
                {
                    "id": vehicle_id,
                    "code": synthetic_code,
                    "profile": VEHICLE_PROFILE,
                    "version": STARTING_VERSION,
                },
            )
            scenario = await _one(
                conn,
                "SELECT id FROM private.scenario_presets WHERE slug = :slug AND version = 1",
                {"slug": case},
            )
            if scenario is None:
                raise ApiError(500, "INTERNAL_ERROR")
            session_id = await writes.create_session(
                shared,  # type: ignore[arg-type]
                vehicle_id=vehicle_id,
                scenario_id=scenario["id"],
                target_version=body.target_version,
                seed=BUNDLE_SEED,
                speed=body.speed,
                limits=limits,
            )
            await conn.execute(
                text(
                    "INSERT INTO runner.comparison_sessions "
                    "(comparison_id, position, session_id) VALUES (:c, :p, :s)"
                ),
                {"c": comparison_id, "p": position, "s": session_id},
            )
            sessions.append({"session_id": session_id})
        return _bundle_out(inserted, sessions), False


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------


def build_router(
    technician_pool: TechnicianPool,
    app_pool: ApplicationPool,
    settings: Settings | None = None,
) -> APIRouter:
    """Build the comparison comparison and bundle router."""

    router = APIRouter(prefix="/api/v1")

    @router.get(
        "/sessions/compare",
        response_model=contract.Comparison,
        responses=_responses(not_found=True),
        tags=["comparison"],
    )
    async def compare(
        request: Request,
        ids: Annotated[
            str,
            Query(
                description=(
                    "two or three different session ids, comma separated; "
                    "the answer keeps this order"
                )
            ),
        ],
    ) -> Response:
        """Two or three sessions compared in the order of the ids, one moment."""

        _check_query(request, frozenset({"ids"}))
        parsed = _parse_ids(ids)
        try:
            async with views.read_moment(technician_pool) as conn:
                items: list[contract.Snapshot] = []
                for session_id in parsed:
                    try:
                        items.append(await views.build_snapshot(conn, session_id))
                    except views.SessionAbsent:
                        raise ApiError.not_found() from None
                barrier_rows = await _barrier_rows(conn, parsed)
        except views.ContractRefused:
            raise ApiError(500, "INTERNAL_ERROR") from None
        answer = comparison_answer(tuple(items), datetime.now(UTC), barrier_rows)
        return Response(answer.model_dump_json(), media_type="application/json")

    @router.post(
        "/comparisons/50",
        response_model=contract.BundleOut,
        status_code=201,
        responses=_responses(
            conflict=True,
            limit=True,
            extra={200: _ERROR_200_BUNDLE, 503: NEW_SESSION_503},
        ),
        tags=["comparison"],
    )
    async def bundle(
        request: Request,
        body: contract.BundleIn,
        idempotency_key: Annotated[str, Header(pattern=IDEMPOTENCY_PATTERN)],
    ) -> Response:
        """Create the A/B/C bundle atomically; a repeated key and body replays it."""

        _check_query(request, frozenset())
        if body.target_version == STARTING_VERSION:
            raise ApiError.validation("body.target_version", "same_as_starting_version")
        try:
            answer, replayed = await create_bundle(
                app_pool,
                body=body,
                idempotency_key=idempotency_key,
                settings=settings,
            )
        except LimitExceeded as error:
            raise _limit_error(error) from None
        return Response(
            answer.model_dump_json(),
            status_code=200 if replayed else 201,
            media_type="application/json",
            headers={"Idempotency-Replayed": "true" if replayed else "false"},
        )

    return router
