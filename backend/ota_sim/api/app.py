"""FastAPI application: health, Lab scenarios, vehicles and session creation.

Run with ``uvicorn ota_sim.api.app:app``. Every route lives under ``/api/v1`` and
documentation is at ``/docs``. Technician responses (vehicles, sessions) are read
with the technician pool; Lab scenarios and every write use the application pool.
A POST response is read back through the technician view.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Annotated, Any
from uuid import UUID

from fastapi import FastAPI, Query, Request, Response
from sqlalchemy.exc import DisconnectionError, InterfaceError, OperationalError

from ota_sim import ENGINE_VERSION
from ota_sim.api import (
    comparison_report_routes,
    lab_reads,
    overview,
    pagination,
    readiness,
    schemas,
    technician_reads,
    technician_routes,
    technician_views,
    writes,
)
from ota_sim.api.errors import (
    COMMAND_RESULT_UNAVAILABLE_MESSAGE,
    MAX_REQUEST_BODY_BYTES,
    REQUEST_TIMEOUT_MESSAGE,
    ApiError,
    RequestBodyLimitMiddleware,
    SafeApiMiddleware,
    install_exception_handlers,
)
from ota_sim.api.pagination import InvalidCursor, ScenarioCursor, SessionCursor, VehicleCursor
from ota_sim.api.report_routes import NEW_SESSION_503
from ota_sim.api.shutdown import ConnectionAbortMiddleware, ConnectionRegistry
from ota_sim.persistence.pools import ApplicationPool, TechnicianPool, create_pools
from ota_sim.persistence.settings import Settings, load_settings
from ota_sim.runner.config import COMMAND_ANSWER_TIMEOUT_SECONDS, COMMAND_TIMEOUT_SECONDS
from ota_sim.runner.db import ConnectionLayerError
from ota_sim.runner.service import RunnerSupervisor, RunnerUnavailable
from ota_sim.runner.store import (
    LimitExceeded,
    SessionConflict,
    SessionNotFound,
    StaleOwner,
    StateUnreadable,
)
from ota_sim.server_log import LogFileError, start_log_file

# A command uses the application pool directly; a checked-out connection that dies
# mid-command raises a SQLAlchemy DBAPI error rather than ConnectionLayerError.
_COMMAND_DB_ERRORS = (OperationalError, InterfaceError, DisconnectionError)

_PAYLOAD_TOO_LARGE_RESPONSE = {
    "model": schemas.ErrorEnvelope,
    "description": f"The request body exceeds the {MAX_REQUEST_BODY_BYTES}-byte limit.",
}
_REQUEST_TIMEOUT_RESPONSE = {
    "model": schemas.ErrorEnvelope,
    "description": REQUEST_TIMEOUT_MESSAGE,
}

_ERROR_RESPONSES: dict[int | str, dict[str, Any]] = {
    408: _REQUEST_TIMEOUT_RESPONSE,
    413: _PAYLOAD_TOO_LARGE_RESPONSE,
    422: {
        "model": schemas.ErrorEnvelope,
        "description": "Malformed input, bad cursor or a reference that does not exist.",
    },
    500: {"model": schemas.ErrorEnvelope, "description": "Unexpected server error."},
    503: {
        "model": schemas.ErrorEnvelope,
        "description": "Database unavailable or the schema is not at the expected revision.",
    },
}

# A 409 from POST /vehicles is a duplicate resource; a 409 from a control command is
# the session state. The two must not share their documented meaning.
_RESOURCE_ALREADY_EXISTS = "Resource already exists."
_SESSION_STATE_CONFLICT = (
    "The session state does not allow this command; details name the state and allowed commands."
)
_STORED_SESSION_LIMIT = "The stored-session limit is reached; nothing is stored."
_LIVE_SESSION_LIMIT = "The live-session limit is reached; the state is unchanged."


def _responses(
    *,
    not_found: bool = False,
    conflict: str | None = None,
    limit: str | None = None,
) -> dict[int | str, dict[str, Any]]:
    responses = dict(_ERROR_RESPONSES)
    if not_found:
        responses[404] = {"model": schemas.ErrorEnvelope, "description": "Resource not found."}
    if conflict is not None:
        responses[409] = {"model": schemas.ErrorEnvelope, "description": conflict}
    if limit is not None:
        responses[429] = {"model": schemas.ErrorEnvelope, "description": limit}
    return responses


def _check_query(request: Request, allowed: frozenset[str]) -> None:
    """Refuse unknown or repeated query parameters without echoing their names."""

    seen: set[str] = set()
    for key, _value in request.query_params.multi_items():
        if key not in allowed:
            raise ApiError.validation("query", "unknown_parameter")
        if key in seen:
            raise ApiError.validation("query", "duplicate_parameter")
        seen.add(key)


def _decode_cursor[CursorT: (SessionCursor, VehicleCursor, ScenarioCursor)](
    decoder: Callable[[str], CursorT], raw: str | None
) -> CursorT | None:
    if raw is None:
        return None
    try:
        return decoder(raw)
    except InvalidCursor:
        raise ApiError.validation("query.cursor", "invalid_cursor") from None


class _DropAccessLog(logging.Filter):
    """Drop Uvicorn's access line, which would include a raw query string."""

    def filter(self, record: logging.LogRecord) -> bool:
        return False


def _configure_logging() -> None:
    """Keep submitted values out of the server log.

    Errors are logged by the API boundary with only the exception type, request ID
    and path. Uvicorn's access line prints the full request target including the
    query string, so it is dropped rather than risk echoing a cursor or other value.
    """

    access = logging.getLogger("uvicorn.access")
    access.disabled = True
    if not any(isinstance(item, _DropAccessLog) for item in access.filters):
        access.addFilter(_DropAccessLog())


def _conflict_error(error: SessionConflict) -> ApiError:
    state = error.state.value if error.state is not None else "UNKNOWN"
    allowed = list(error.allowed)
    if allowed:
        message = f"The session is {state}. Allowed commands: {', '.join(allowed)}."
    else:
        message = f"The session is {state}. No commands are allowed."
    return ApiError(
        409,
        "CONFLICT",
        message=message,
        details={"state": state, "allowed": allowed, "allowed_commands": allowed},
    )


def _limit_error(error: LimitExceeded) -> ApiError:
    message = f"Limit {error.limit} reached: {error.current} of {error.limit_value}. {error.action}"
    return ApiError(
        429,
        "LIMIT_EXCEEDED",
        message=message,
        details={
            "limit": error.limit,
            "limit_value": error.limit_value,
            "current": error.current,
            "action": error.action,
        },
    )


def create_app(
    app_pool: ApplicationPool,
    technician_pool: TechnicianPool,
    settings: Settings | None = None,
) -> FastAPI:
    """Build the app around exactly one application pool and one technician pool."""

    settings = settings or load_settings()
    runner = RunnerSupervisor(app_pool, technician_pool, limits=settings.limits)
    connections = ConnectionRegistry()
    technician_views.set_achieved_speed_provider(runner.achieved_speed)
    streams = technician_routes.StreamRegistry(technician_pool)

    def session_out(row: dict[str, Any]) -> schemas.SessionOut:
        payload = dict(row)
        payload["requested_speed"] = row["speed"]
        payload["event_numbering"] = "public-1"
        state = row["runner_state"]
        payload["achieved_speed"] = (
            runner.achieved_speed(UUID(str(row["id"]))) if state == "RUNNING" else None
        )
        return schemas.SessionOut.model_validate(payload)

    async def session_response(session_id: UUID) -> schemas.SessionOut:
        row = await technician_reads.get_session(technician_pool, session_id)
        if row is None:
            raise ApiError(500, "INTERNAL_ERROR")
        return session_out(row)

    def unavailable() -> ApiError:
        return ApiError(
            503,
            "DATABASE_UNAVAILABLE",
            message=COMMAND_RESULT_UNAVAILABLE_MESSAGE,
        )

    async def command_answer(command: Awaitable[Any], session_id: UUID) -> schemas.SessionOut:
        """Await one control command and its technician read under one answer deadline.

        The command keeps its own 5 s transaction timeout. This outer limit covers
        the whole HTTP answer, including the session read through the technician pool
        after the commit. The read is a task: if the database freezes, the deadline
        answers 503 without waiting for the read's cancellation to unwind; the one
        per-session cleanup task waits for it in the background. The session task
        cleanup is likewise bounded (see ``RunnerSupervisor._retire_task``). If the
        change is stored but its answer cannot be read in time, the request is 503
        DATABASE_UNAVAILABLE and says that the result could not be confirmed, the
        change may have been stored and repeating the command is safe; the retry
        then returns the stored state as a 200 no-op. The same message is used
        where a command certainly did not commit, so a client never has to tell the
        two 503 cases apart.
        """

        deadline = time.monotonic() + COMMAND_ANSWER_TIMEOUT_SECONDS
        try:
            await command
        except TimeoutError:
            raise unavailable() from None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise unavailable()
        read_task = asyncio.create_task(
            technician_reads.get_session(technician_pool, session_id),
            name=f"runner-answer-read-{session_id}",
        )
        try:
            done, _ = await asyncio.wait({read_task}, timeout=remaining)
        except asyncio.CancelledError:
            runner.retire_command_task(session_id, read_task)
            raise
        if read_task not in done:
            # Do not await the cancelled SQLAlchemy read: a frozen database must
            # not hold the answer past its deadline.  One per-session cleanup
            # task reaps the read and consumes its exception.
            runner.retire_command_task(session_id, read_task)
            raise unavailable()
        try:
            row = read_task.result()
        except Exception:
            raise unavailable() from None
        if row is None:
            raise unavailable()
        try:
            return session_out(row)
        except Exception:
            raise unavailable() from None

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        await runner.start()
        restore_signals = technician_routes.install_signal_stop(streams, connections)
        try:
            yield
        finally:
            # On a signal the open streams were already ended; this also ends any
            # stream that is still open when the lifespan shuts down normally.
            streams.stop_all()
            restore_signals()
            await runner.stop()
            await app_pool.dispose()
            await technician_pool.dispose()

    app = FastAPI(
        title="OTA Diagnostic Simulator API",
        version=ENGINE_VERSION,
        docs_url="/docs",
        redoc_url=None,
        openapi_url="/openapi.json",
        lifespan=lifespan,
    )
    app.state.app_pool = app_pool
    app.state.technician_pool = technician_pool
    app.state.runner = runner
    app.state.streams = streams
    install_exception_handlers(app)
    # Added first, so SafeApiMiddleware wraps it: the request ID and the envelope are
    # owned by SafeApiMiddleware, and the body limit covers every HTTP route.
    app.add_middleware(ConnectionAbortMiddleware, connections=connections)
    app.add_middleware(RequestBodyLimitMiddleware)
    app.add_middleware(SafeApiMiddleware)

    @app.get(
        "/api/v1/health/live",
        response_model=schemas.LiveOut,
        responses={408: _REQUEST_TIMEOUT_RESPONSE, 413: _PAYLOAD_TOO_LARGE_RESPONSE},
        tags=["health"],
    )
    async def health_live() -> schemas.LiveOut:
        """200 while the process runs, with or without a database."""

        return schemas.LiveOut(status="alive")

    @app.get(
        "/api/v1/health/ready",
        response_model=schemas.ReadyOut,
        responses={
            408: _REQUEST_TIMEOUT_RESPONSE,
            413: _PAYLOAD_TOO_LARGE_RESPONSE,
            503: NEW_SESSION_503,
        },
        tags=["health"],
    )
    async def health_ready() -> schemas.ReadyOut:
        """Both pools, the Alembic head and the default policy; recovers on its own."""

        if not runner.ready:
            raise ApiError(503, "DATABASE_UNAVAILABLE")
        await readiness.check_ready(app_pool, technician_pool)
        # The lock connection may have died since runner.ready was last refreshed
        # (the supervisor checks every 250 ms). A 200 must mean ownership is true
        # at the time of the answer, so confirm it now as the final check.
        if not await runner.confirm_ownership():
            raise ApiError(503, "DATABASE_UNAVAILABLE")
        return schemas.ReadyOut(status="ready")

    @app.get(
        "/api/v1/vehicles",
        response_model=schemas.VehicleList,
        responses=_responses(),
        tags=["vehicles"],
    )
    async def list_vehicles(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        cursor: str | None = None,
    ) -> schemas.VehicleList:
        _check_query(request, frozenset({"limit", "cursor"}))
        after = _decode_cursor(pagination.decode_vehicle_cursor, cursor)
        rows, more = await technician_reads.list_vehicles(technician_pool, limit=limit, after=after)
        items = [schemas.VehicleOut.model_validate(row) for row in rows]
        next_cursor = None
        if more and rows:
            last = rows[-1]
            next_cursor = pagination.encode_vehicle_cursor(last["created_at"], last["id"])
        return schemas.VehicleList(items=items, next_cursor=next_cursor)

    @app.get(
        "/api/v1/vehicles/{vehicle_id}",
        response_model=schemas.VehicleOut,
        responses=_responses(not_found=True),
        tags=["vehicles"],
    )
    async def read_vehicle(vehicle_id: UUID, request: Request) -> schemas.VehicleOut:
        _check_query(request, frozenset())
        row = await technician_reads.get_vehicle(technician_pool, vehicle_id)
        if row is None:
            raise ApiError.not_found()
        return schemas.VehicleOut.model_validate(row)

    @app.post(
        "/api/v1/vehicles",
        response_model=schemas.VehicleOut,
        status_code=201,
        responses=_responses(conflict=_RESOURCE_ALREADY_EXISTS),
        tags=["vehicles"],
    )
    async def create_vehicle(request: Request, body: schemas.VehicleCreate) -> schemas.VehicleOut:
        _check_query(request, frozenset())
        async with asyncio.timeout(COMMAND_TIMEOUT_SECONDS):
            vehicle_id = await writes.create_vehicle(
                app_pool,
                synthetic_code=body.synthetic_code,
                profile=body.profile,
                last_confirmed_version=body.last_confirmed_version,
            )
            row = await technician_reads.get_vehicle(technician_pool, vehicle_id)
        if row is None:
            raise ApiError(500, "INTERNAL_ERROR")
        return schemas.VehicleOut.model_validate(row)

    @app.get(
        "/api/v1/scenarios",
        response_model=schemas.ScenarioList,
        responses=_responses(),
        tags=["scenarios"],
    )
    async def list_scenarios(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        cursor: str | None = None,
    ) -> schemas.ScenarioList:
        _check_query(request, frozenset({"limit", "cursor"}))
        after = _decode_cursor(pagination.decode_scenario_cursor, cursor)
        rows, more = await lab_reads.list_scenarios(app_pool, limit=limit, after=after)
        items = [schemas.ScenarioOut.model_validate(row) for row in rows]
        next_cursor = None
        if more and rows:
            last = rows[-1]
            next_cursor = pagination.encode_scenario_cursor(last["slug"], last["version"])
        return schemas.ScenarioList(items=items, next_cursor=next_cursor)

    @app.get(
        "/api/v1/scenarios/{scenario_id}",
        response_model=schemas.ScenarioOut,
        responses=_responses(not_found=True),
        tags=["scenarios"],
    )
    async def read_scenario(scenario_id: UUID, request: Request) -> schemas.ScenarioOut:
        _check_query(request, frozenset())
        row = await lab_reads.get_scenario(app_pool, scenario_id)
        if row is None:
            raise ApiError.not_found()
        return schemas.ScenarioOut.model_validate(row)

    @app.get(
        "/api/v1/overview",
        response_model=overview.Overview,
        responses=_responses(),
        tags=["sessions"],
    )
    async def read_overview(request: Request, response: Response) -> overview.Overview:
        _check_query(request, frozenset())
        response.headers["Cache-Control"] = "no-store"
        try:
            return await overview.read_overview(technician_pool, session_out)
        except technician_views.ContractRefused:
            raise ApiError(500, "INTERNAL_ERROR") from None

    @app.get(
        "/api/v1/sessions",
        response_model=schemas.SessionList,
        responses=_responses(),
        tags=["sessions"],
    )
    async def list_sessions(
        request: Request,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
        cursor: str | None = None,
    ) -> schemas.SessionList:
        _check_query(request, frozenset({"limit", "cursor"}))
        after = _decode_cursor(pagination.decode_session_cursor, cursor)
        rows, more = await technician_reads.list_sessions(technician_pool, limit=limit, after=after)
        items = [session_out(row) for row in rows]
        next_cursor = None
        if more and rows:
            last = rows[-1]
            next_cursor = pagination.encode_session_cursor(last["created_at"], last["id"])
        return schemas.SessionList(items=items, next_cursor=next_cursor)

    @app.get(
        "/api/v1/sessions/{session_id}",
        response_model=schemas.SessionOut,
        responses=_responses(not_found=True),
        tags=["sessions"],
    )
    async def read_session(session_id: UUID, request: Request) -> schemas.SessionOut:
        _check_query(request, frozenset())
        row = await technician_reads.get_session(technician_pool, session_id)
        if row is None:
            raise ApiError.not_found()
        return session_out(row)

    @app.post(
        "/api/v1/sessions",
        response_model=schemas.SessionOut,
        status_code=201,
        responses=_responses(limit=_STORED_SESSION_LIMIT) | {503: NEW_SESSION_503},
        tags=["sessions"],
    )
    async def create_session(request: Request, body: schemas.SessionCreate) -> schemas.SessionOut:
        _check_query(request, frozenset())
        try:
            async with asyncio.timeout(COMMAND_TIMEOUT_SECONDS):
                session_id = await writes.create_session(
                    app_pool,
                    vehicle_id=body.vehicle_id,
                    scenario_id=body.scenario_id,
                    target_version=body.target_version,
                    seed=body.seed,
                    speed=body.speed,
                    limits=settings.limits,
                )
                # The response is read back through the technician view, never from write
                # values, so a POST cannot reveal more than a GET.
                return await session_response(session_id)
        except LimitExceeded as error:
            raise _limit_error(error) from None

    @app.post(
        "/api/v1/sessions/{session_id}/start",
        response_model=schemas.SessionOut,
        responses=_responses(
            not_found=True,
            conflict=_SESSION_STATE_CONFLICT,
            limit=_LIVE_SESSION_LIMIT,
        ),
        tags=["sessions"],
    )
    async def start_session(session_id: UUID, request: Request) -> schemas.SessionOut:
        _check_query(request, frozenset())
        try:
            return await command_answer(runner.start_session(session_id), session_id)
        except SessionNotFound:
            raise ApiError.not_found() from None
        except StateUnreadable:
            raise ApiError(
                409,
                "CONFLICT",
                message=(
                    "The session cannot be started because its stored state cannot be "
                    "read. The session is CREATED. Allowed commands: cancel, speed."
                ),
                details={
                    "state": "CREATED",
                    "allowed": ["cancel", "speed"],
                    "allowed_commands": ["cancel", "speed"],
                },
            ) from None
        except SessionConflict as error:
            raise _conflict_error(error) from None
        except LimitExceeded as error:
            raise _limit_error(error) from None
        except (
            *_COMMAND_DB_ERRORS,
            StaleOwner,
            RunnerUnavailable,
            ConnectionLayerError,
        ):
            raise unavailable() from None

    @app.post(
        "/api/v1/sessions/{session_id}/pause",
        response_model=schemas.SessionOut,
        responses=_responses(not_found=True, conflict=_SESSION_STATE_CONFLICT),
        tags=["sessions"],
    )
    async def pause_session(session_id: UUID, request: Request) -> schemas.SessionOut:
        _check_query(request, frozenset())
        try:
            return await command_answer(runner.pause_session(session_id), session_id)
        except SessionNotFound:
            raise ApiError.not_found() from None
        except SessionConflict as error:
            raise _conflict_error(error) from None
        except (
            *_COMMAND_DB_ERRORS,
            StaleOwner,
            RunnerUnavailable,
            ConnectionLayerError,
        ):
            raise unavailable() from None

    @app.post(
        "/api/v1/sessions/{session_id}/resume",
        response_model=schemas.SessionOut,
        responses=_responses(
            not_found=True,
            conflict=_SESSION_STATE_CONFLICT,
            limit=_LIVE_SESSION_LIMIT,
        ),
        tags=["sessions"],
    )
    async def resume_session(session_id: UUID, request: Request) -> schemas.SessionOut:
        _check_query(request, frozenset())
        try:
            return await command_answer(runner.resume_session(session_id), session_id)
        except SessionNotFound:
            raise ApiError.not_found() from None
        except SessionConflict as error:
            raise _conflict_error(error) from None
        except LimitExceeded as error:
            raise _limit_error(error) from None
        except (
            *_COMMAND_DB_ERRORS,
            StaleOwner,
            RunnerUnavailable,
            ConnectionLayerError,
        ):
            raise unavailable() from None

    @app.post(
        "/api/v1/sessions/{session_id}/cancel",
        response_model=schemas.SessionOut,
        responses=_responses(not_found=True, conflict=_SESSION_STATE_CONFLICT),
        tags=["sessions"],
    )
    async def cancel_session(session_id: UUID, request: Request) -> schemas.SessionOut:
        _check_query(request, frozenset())
        try:
            return await command_answer(runner.cancel_session(session_id), session_id)
        except SessionNotFound:
            raise ApiError.not_found() from None
        except SessionConflict as error:
            raise _conflict_error(error) from None
        except (
            *_COMMAND_DB_ERRORS,
            StaleOwner,
            RunnerUnavailable,
            ConnectionLayerError,
        ):
            raise unavailable() from None

    @app.patch(
        "/api/v1/sessions/{session_id}/speed",
        response_model=schemas.SessionOut,
        responses=_responses(not_found=True, conflict=_SESSION_STATE_CONFLICT),
        tags=["sessions"],
    )
    async def set_session_speed(
        session_id: UUID, request: Request, body: schemas.SpeedUpdate
    ) -> schemas.SessionOut:
        _check_query(request, frozenset())
        try:
            return await command_answer(runner.set_speed(session_id, body.speed), session_id)
        except SessionNotFound:
            raise ApiError.not_found() from None
        except SessionConflict as error:
            raise _conflict_error(error) from None
        except (
            *_COMMAND_DB_ERRORS,
            StaleOwner,
            RunnerUnavailable,
            ConnectionLayerError,
        ):
            raise unavailable() from None

    app.include_router(technician_routes.build_router(technician_pool, streams))
    comparison_report_routes.register_comparison_report_routes(
        app, app_pool=app_pool, technician_pool=technician_pool, settings=settings
    )

    return app


_configure_logging()
_settings = load_settings()
try:
    start_log_file(_settings.log_file)
except LogFileError as error:
    # One sentence on the terminal and exit status 1, before anything is started.
    raise SystemExit(str(error)) from None
application_pool, technician_pool = create_pools(_settings)
app = create_app(application_pool, technician_pool, _settings)
