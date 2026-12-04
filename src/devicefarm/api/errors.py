"""One error shape for every failure: `{"error": {"code", "message", "details"}}`."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Final, cast

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException as StarletteHTTPException

from devicefarm.contracts.errors import DeviceFarmError, ErrorDetail
from devicefarm.diagnostics.redaction import redact

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Message, Receive, Scope, Send

logger = logging.getLogger(__name__)

_GENERIC_500: Final = "the farm failed to handle this request"
_MAX_LOGGED_INPUT: Final = 16_384
_MAX_LOGGED_CHARS: Final = 2_000
_MAX_CAUSE_DEPTH: Final = 10

# By `DeviceFarmError.code`; a code missing here is a farm-side fault, hence 500.
STATUS_BY_CODE: Final = {
    "config_invalid": 400,
    "session_forbidden": 403,
    "device_unavailable": 409,
    "lease_expired": 409,
    "build_id_taken": 409,
    "job_already_finished": 409,
    "session_not_found": 404,
    "build_not_found": 404,
    "job_not_found": 404,
    "artifact_not_found": 404,
    "build_failed": 422,
    "job_queue_full": 429,
    "caller_job_limit": 429,
    "audit_unavailable": 503,
    "adb_command_failed": 502,
    "adb_timeout": 504,
    "build_timeout": 504,
}


class ErrorBody(BaseModel):
    """Inner object of the error shape."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    code: str
    message: str
    details: dict[str, ErrorDetail]


class ErrorResponse(BaseModel):
    """Body of every non-2xx response."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    error: ErrorBody


def error_response(
    status: int,
    code: str,
    message: str,
    details: dict[str, ErrorDetail] | None = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    """Build a response in the shared error shape."""
    body = ErrorResponse(error=ErrorBody(code=code, message=message, details=details or {}))
    return JSONResponse(body.model_dump(mode="json"), status_code=status, headers=headers)


def _loggable(text: str) -> str:
    """Redact `text`, cap its length and escape every non-printable character.

    The input is cut before redaction so a huge message costs bounded work, and the
    output is cut after it, at a shorter length than the input cut, so a secret split by
    the first cut never reaches the log as a fragment.
    """
    redacted = redact(text[:_MAX_LOGGED_INPUT])
    escaped = "".join(
        ch if ch.isprintable() else ch.encode("unicode_escape").decode("ascii") for ch in redacted
    )
    if len(escaped) <= _MAX_LOGGED_CHARS:
        return escaped
    return f"{escaped[:_MAX_LOGGED_CHARS]}...[truncated]"


def _safe_str(value: object) -> str:
    try:
        return str(value)
    except Exception:  # noqa: BLE001  # a hostile __str__ must not break error handling
        return f"<{type(value).__name__}.__str__ raised>"


def _cause_types(err: BaseException) -> list[str]:
    """Exception class names along the `__cause__` chain; their messages are never logged."""
    names: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = err
    while current is not None and id(current) not in seen and len(names) < _MAX_CAUSE_DEPTH:
        seen.add(id(current))
        names.append(type(current).__name__)
        current = current.__cause__
    return names


class _UnexpectedErrorMiddleware:
    """Turn an unhandled exception into the generic 500 inside the app.

    A handler registered for `Exception` runs in Starlette's outermost middleware, which
    re-raises afterwards; the server then logs the raw traceback. Catching here means
    nothing is re-raised. `CancelledError` and other `BaseException`s pass through.
    """

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        started = False

        async def tracking_send(message: Message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self._app(scope, receive, tracking_send)
        except Exception as err:  # noqa: BLE001  # the boundary: logged, answered, not re-raised
            # logger.exception would print the raw traceback this class exists to avoid.
            logger.error(  # noqa: TRY400
                "unhandled error in request message=%s causes=%s",
                _loggable(_safe_str(err)),
                _cause_types(err),
            )
            if started:
                return
            response = error_response(500, "internal_error", _GENERIC_500)
            await response(scope, receive, send)


async def _farm_error(_: Request, raised: Exception) -> JSONResponse:
    err = cast(DeviceFarmError, raised)  # registered for this type only
    status = STATUS_BY_CODE.get(err.code)
    if status is None:
        # A farm-side fault: its message and details can hold host paths. No traceback is
        # logged: it would print the raw message of this error and of every `__cause__`.
        logger.error(
            "unmapped farm error code=%s message=%s details=%s causes=%s",
            err.code,
            _loggable(_safe_str(err.message)),
            _loggable(", ".join(f"{key}={_safe_str(value)}" for key, value in err.details.items())),
            _cause_types(err),
        )
        return error_response(500, err.code, _GENERIC_500)
    return error_response(status, err.code, err.message, err.details)


async def _invalid_request(_: Request, raised: Exception) -> JSONResponse:
    err = cast(RequestValidationError, raised)  # registered for this type only
    first = err.errors()[0]
    field = ".".join(str(part) for part in first["loc"])
    # The offending input is deliberately not echoed; it may be a credential.
    return error_response(
        422,
        "invalid_request",
        f"{field}: {first['msg']}",
        {"field": field, "error_count": len(err.errors())},
    )


async def _http_error(_: Request, raised: Exception) -> JSONResponse:
    err = cast(StarletteHTTPException, raised)  # registered for this type only
    return error_response(err.status_code, f"http_{err.status_code}", str(err.detail))


def install_error_handlers(app: FastAPI) -> None:
    """Route every exception type the app can raise through the shared error shape."""
    app.add_exception_handler(DeviceFarmError, _farm_error)
    app.add_exception_handler(RequestValidationError, _invalid_request)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_middleware(_UnexpectedErrorMiddleware)
