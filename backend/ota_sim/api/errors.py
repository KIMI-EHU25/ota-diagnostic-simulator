"""The single error envelope, request IDs and safe exception handling.

Every error body has exactly ``code``, ``message``, ``request_id`` and ``details``.
Messages are fixed strings. Details never repeat a submitted value: validation
locations are built from a closed allowlist of field names and error-type codes.
Logs may name the exception type, the request ID and the request path only.
"""

from __future__ import annotations

import logging
import re
import uuid
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ota_sim.persistence.errors import (
    DatabaseUnavailable,
    SchemaMismatch,
    is_database_unavailable,
    is_schema_mismatch,
)

logger = logging.getLogger("ota_sim.api")

ERROR_MESSAGES: dict[str, str] = {
    "NOT_FOUND": "The requested resource was not found.",
    "VALIDATION_ERROR": "The request is invalid.",
    "CONFLICT": "The resource already exists.",
    "DATABASE_UNAVAILABLE": "The database is unavailable.",
    "SCHEMA_MISMATCH": "The database schema is not at the expected revision.",
    "INTERNAL_ERROR": "An unexpected error occurred.",
    "METHOD_NOT_ALLOWED": "The method is not allowed for this resource.",
}

_REQUEST_ID_HEADER = "X-Request-ID"

# Only these field names may appear in a validation detail location. Anything a
# client invented (an unknown extra key, for example) is dropped, so a submitted
# value can never be echoed through ``details``.
_SAFE_LOCATION_PARTS = frozenset(
    {
        "body",
        "query",
        "path",
        "header",
        "cookie",
        "request",
        "id",
        "vehicle_id",
        "scenario_id",
        "session_id",
        "target_version",
        "seed",
        "speed",
        "synthetic_code",
        "profile",
        "last_confirmed_version",
        "limit",
        "cursor",
    }
)
_REASON_PATTERN = re.compile(r"^[a-z_]{1,64}$")


class ApiError(Exception):
    """An expected HTTP error carrying the envelope fields."""

    def __init__(
        self,
        status_code: int,
        code: str,
        *,
        message: str | None = None,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(code)
        self.status_code = status_code
        self.code = code
        self.message = message or ERROR_MESSAGES.get(code, "The request could not be completed.")
        self.details = details if details is not None else {}
        self.headers = headers or {}

    @classmethod
    def validation(cls, location: str, reason: str) -> ApiError:
        return cls(
            422,
            "VALIDATION_ERROR",
            details={"errors": [{"location": location, "reason": reason}]},
        )

    @classmethod
    def not_found(cls) -> ApiError:
        return cls(404, "NOT_FOUND")


def new_request_id() -> str:
    return uuid.uuid4().hex


def request_id_for(request: Request) -> str:
    value = getattr(request.state, "request_id", None)
    if isinstance(value, str) and value:
        return value
    return new_request_id()


def error_response(
    status_code: int,
    code: str,
    *,
    request_id: str,
    message: str | None = None,
    details: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Build the only error body shape this API returns."""

    content = {
        "code": code,
        "message": message or ERROR_MESSAGES.get(code, "The request could not be completed."),
        "request_id": request_id,
        "details": details if details is not None else {},
    }
    return JSONResponse(status_code=status_code, content=content, headers=headers or None)


def _safe_location(location: object) -> str:
    parts: list[str] = []
    if isinstance(location, (list, tuple)):
        for part in location:
            if isinstance(part, int) and not isinstance(part, bool):
                parts.append(str(part))
            elif isinstance(part, str) and part in _SAFE_LOCATION_PARTS:
                parts.append(part)
            else:
                break
    joined = ".".join(parts)
    return joined or "request"


def _safe_reason(reason: object) -> str:
    if isinstance(reason, str) and _REASON_PATTERN.fullmatch(reason):
        return reason
    return "invalid"


def validation_details(errors: list[Any]) -> dict[str, Any]:
    """Describe validation failures without any submitted value."""

    described: list[dict[str, str]] = []
    for error in errors[:20]:
        if not isinstance(error, dict):
            continue
        described.append(
            {
                "location": _safe_location(error.get("loc")),
                "reason": _safe_reason(error.get("type")),
            }
        )
    return {"errors": described}


async def api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
    return error_response(
        exc.status_code,
        exc.code,
        request_id=request_id_for(request),
        message=exc.message,
        details=exc.details,
        headers=exc.headers,
    )


async def validation_error_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
    return error_response(
        422,
        "VALIDATION_ERROR",
        request_id=request_id_for(request),
        details=validation_details(list(exc.errors())),
    )


async def http_exception_handler(request: Request, exc: StarletteHTTPException) -> JSONResponse:
    status = exc.status_code
    headers: dict[str, str] = {}
    raw_headers = exc.headers or {}
    allow = raw_headers.get("allow") or raw_headers.get("Allow")
    if isinstance(allow, str):
        headers["Allow"] = allow
    if status == 400:
        # FastAPI reports a body it could not decode (for example invalid UTF-8 or
        # an out-of-range integer literal) as HTTP 400; the contract calls that a
        # validation failure.
        return error_response(
            422,
            "VALIDATION_ERROR",
            request_id=request_id_for(request),
            details={"errors": [{"location": "body", "reason": "invalid_body"}]},
        )
    if status == 404:
        return error_response(404, "NOT_FOUND", request_id=request_id_for(request))
    if status == 405:
        return error_response(
            405,
            "METHOD_NOT_ALLOWED",
            request_id=request_id_for(request),
            headers=headers,
        )
    if status == 409:
        return error_response(409, "CONFLICT", request_id=request_id_for(request))
    if status == 422:
        return error_response(
            422,
            "VALIDATION_ERROR",
            request_id=request_id_for(request),
            details={"errors": [{"location": "request", "reason": "invalid_request"}]},
        )
    if status >= 500:
        return error_response(500, "INTERNAL_ERROR", request_id=request_id_for(request))
    return error_response(
        status,
        "VALIDATION_ERROR",
        request_id=request_id_for(request),
        message="The request could not be completed.",
    )


def _classify(exc: BaseException) -> tuple[int, str, str]:
    if isinstance(exc, ApiError):
        return exc.status_code, exc.code, exc.message
    if isinstance(exc, SchemaMismatch) or is_schema_mismatch(exc):
        return 503, "SCHEMA_MISMATCH", ERROR_MESSAGES["SCHEMA_MISMATCH"]
    if isinstance(exc, DatabaseUnavailable) or is_database_unavailable(exc):
        return 503, "DATABASE_UNAVAILABLE", ERROR_MESSAGES["DATABASE_UNAVAILABLE"]
    return 500, "INTERNAL_ERROR", ERROR_MESSAGES["INTERNAL_ERROR"]


def _log_failure(request_id: str, scope: Scope, exc: BaseException) -> None:
    path = str(scope.get("path") or "")[:512].replace("\r", "%0D").replace("\n", "%0A")
    # Only the exception type, the request ID and the request path. Never str(exc):
    # a driver message can contain SQL or a submitted marker.
    logger.error(
        "request failed request_id=%s path=%s exception_type=%s",
        request_id,
        path,
        type(exc).__name__,
    )


class SafeApiMiddleware:
    """Assigns a request ID, adds it to headers and owns the 500/503 envelope.

    This pure-ASGI middleware is the last line of defence. Because it handles an
    unexpected exception itself, Starlette's ServerErrorMiddleware never re-raises
    it into Uvicorn, so no traceback or driver message can reach the log.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = new_request_id()
        state = scope.get("state")
        if not isinstance(state, dict):
            state = {}
            scope["state"] = state
        state["request_id"] = request_id

        response_started = False

        async def send_with_request_id(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                headers = MutableHeaders(scope=message)
                headers[_REQUEST_ID_HEADER] = request_id
            await send(message)

        try:
            await self.app(scope, receive, send_with_request_id)
        except Exception as exc:
            if response_started:
                _log_failure(request_id, scope, exc)
                raise
            status, code, message = _classify(exc)
            _log_failure(request_id, scope, exc)
            response = error_response(
                status,
                code,
                request_id=request_id,
                message=message,
            )
            await response(scope, receive, send_with_request_id)


def install_exception_handlers(app: FastAPI) -> None:
    """Register envelope handlers. Deliberately no handler for bare Exception.

    A handler for ``Exception`` would live on the outermost ServerErrorMiddleware,
    which re-raises after responding and lets Uvicorn print a traceback. The
    middleware owns that case instead.
    """

    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
