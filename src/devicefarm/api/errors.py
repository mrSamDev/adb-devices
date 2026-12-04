"""One error shape for every failure: `{"error": {"code", "message", "details"}}`."""

from __future__ import annotations

import logging
from typing import Final, cast

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException as StarletteHTTPException

from devicefarm.contracts.errors import DeviceFarmError, ErrorDetail
from devicefarm.diagnostics.redaction import redact

logger = logging.getLogger(__name__)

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
    """Redact `text` and keep it on one log line so it cannot forge a second record."""
    return redact(text).replace("\r", "\\r").replace("\n", "\\n")


def _cause_types(err: BaseException) -> list[str]:
    """Exception class names along the `__cause__` chain; their messages are never logged."""
    names: list[str] = []
    current: BaseException | None = err
    while current is not None:
        names.append(type(current).__name__)
        current = current.__cause__
    return names


async def _farm_error(_: Request, raised: Exception) -> JSONResponse:
    err = cast(DeviceFarmError, raised)  # registered for this type only
    status = STATUS_BY_CODE.get(err.code)
    if status is None:
        # A farm-side fault: its message and details can hold host paths. No traceback is
        # logged: it would print the raw message of this error and of every `__cause__`.
        logger.error(
            "unmapped farm error code=%s message=%s details=%s causes=%s",
            err.code,
            _loggable(err.message),
            {key: _loggable(str(value)) for key, value in err.details.items()},
            _cause_types(err),
        )
        return error_response(500, err.code, "the farm failed to handle this request")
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


async def _unexpected(_: Request, err: Exception) -> JSONResponse:
    logger.error(
        "unhandled error in request message=%s causes=%s", _loggable(str(err)), _cause_types(err)
    )
    return error_response(500, "internal_error", "the farm failed to handle this request")


def install_error_handlers(app: FastAPI) -> None:
    """Route every exception type the app can raise through the shared error shape."""
    app.add_exception_handler(DeviceFarmError, _farm_error)
    app.add_exception_handler(RequestValidationError, _invalid_request)
    app.add_exception_handler(StarletteHTTPException, _http_error)
    app.add_exception_handler(Exception, _unexpected)
