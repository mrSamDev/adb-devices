"""Tool failures in the farm's error shape, `{"error": {"code", "message", "details"}}`."""

from __future__ import annotations

import logging
from typing import ClassVar, Final

from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.types import CallToolResult, TextContent
from pydantic import ValidationError

from devicefarm.api.errors import ErrorBody, ErrorResponse
from devicefarm.contracts.errors import DeviceFarmError, ErrorDetail

logger = logging.getLogger(__name__)

# Adb serials and APK paths identify hardware and the host layout; agents get session IDs only.
_HIDDEN_DETAIL_KEYS: Final = frozenset({"serial", "adb_serial", "apk"})


class InvalidToolArguments(DeviceFarmError):  # noqa: N818  # named for the outcome, like contracts.errors
    """The arguments do not fit the tool's schema or its rules."""

    code: ClassVar[str] = "invalid_request"


class NoAppInstalledError(DeviceFarmError):
    """The session has not installed a build, so there is no app to act on."""

    code: ClassVar[str] = "no_app_installed"


class ResetNotAllowedError(DeviceFarmError):
    """The operator's policy does not allow this reset mode."""

    code: ClassVar[str] = "reset_not_allowed"


class WaitTimedOutError(DeviceFarmError):
    """The awaited element did not appear within the attempt limit."""

    code: ClassVar[str] = "wait_timed_out"


class HierarchyTooLargeError(DeviceFarmError):
    """The compact hierarchy is over the size cap; the caller can ask for fewer nodes."""

    code: ClassVar[str] = "hierarchy_too_large"


class ForegroundMismatchError(DeviceFarmError):
    """The session's app is not on screen, so a UI action could land in another app."""

    code: ClassVar[str] = "app_not_in_foreground"


class QuotaExceededError(DeviceFarmError):
    """A per-session limit on stored evidence was reached."""

    code: ClassVar[str] = "artifact_quota_exceeded"


class ScreenshotTooLargeError(DeviceFarmError):
    """The screenshot is too big to return inline."""

    code: ClassVar[str] = "screenshot_too_large"


def invalid_arguments(err: ValidationError) -> InvalidToolArguments:
    """Turn a validation failure of the caller's own input into a typed error, field names only."""
    fields = sorted({".".join(str(part) for part in e["loc"]) for e in err.errors()})
    # Pydantic messages can quote the rejected value, which may be a secret.
    return InvalidToolArguments(
        f"invalid arguments: check {', '.join(f for f in fields if f) or 'the request'} "
        "against the schema",
        {"fields": ", ".join(fields)},
    )


def error_result(
    code: str, message: str, details: dict[str, ErrorDetail] | None = None
) -> CallToolResult:
    """Build a failed tool result whose text is the shared error shape."""
    body = ErrorResponse(error=ErrorBody(code=code, message=message, details=details or {}))
    return CallToolResult(content=[TextContent(text=body.model_dump_json())], is_error=True)


def tool_not_found() -> CallToolResult:
    """Answer a call to a tool this server does not have."""
    return error_result("tool_not_found", "no such tool; list the server's tools and retry")


def failure_result(error: ToolError) -> CallToolResult:
    """Map whatever escaped a tool call to the shared shape.

    Only a `ValidationError` raised by the SDK while checking the caller's arguments is the
    caller's fault. One raised inside a tool or while converting its output is a farm fault
    and is logged by type and field only, because its messages can quote input.
    """
    cause = error.__cause__
    if isinstance(error, UnexpectedToolError):
        if isinstance(cause, DeviceFarmError):
            details = {k: v for k, v in cause.details.items() if k not in _HIDDEN_DETAIL_KEYS}
            return error_result(cause.code, cause.message, details)
        if isinstance(cause, ValidationError):
            logger.error(
                "tool raised a validation error internally",
                extra={"error_types": ",".join(sorted({e["type"] for e in cause.errors()}))},
            )
        else:
            logger.error("tool failed without a typed error", exc_info=error)
    elif isinstance(cause, ValidationError):
        invalid = invalid_arguments(cause)
        return error_result(invalid.code, invalid.message, invalid.details)
    else:
        logger.error("tool call failed without a typed error", exc_info=error)
    return error_result("internal_error", "the farm failed to handle this call; see the farm log")
