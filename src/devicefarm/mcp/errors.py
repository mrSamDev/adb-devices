"""Tool failures in the farm's error shape, `{"error": {"code", "message", "details"}}`."""

from __future__ import annotations

import logging
from contextvars import ContextVar
from typing import ClassVar, Final

from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError
from mcp.types import CallToolResult, TextContent
from pydantic import ValidationError

from devicefarm.api.errors import ErrorBody, ErrorResponse
from devicefarm.contracts.errors import DeviceFarmError, ErrorDetail
from devicefarm.diagnostics.redaction import redact

logger = logging.getLogger(__name__)

# Adb serials and APK paths identify hardware and the host layout; agents get session IDs only.
_HIDDEN_DETAIL_KEYS: Final = frozenset({"serial", "adb_serial", "apk"})

# These errors quote adb paths, adb stderr (which can name serials) or the display journal
# directory, so the agent gets a fixed sentence per code and the full text goes to the log.
_FIXED_MESSAGES: Final = {
    "adb_command_failed": "the phone rejected or could not run the operation; "
    "check the session's phone is attached, then retry",
    "adb_timeout": "the phone did not answer in time; retry, or release the session if it persists",
    "adb_parse_error": "the phone returned output the farm cannot read; release the session",
    "display_restore_failed": "the phone's display settings could not be restored",
    "config_invalid": "the farm's configuration rejected the request",
    # Saved-path codes can quote YAML values, which may be typed credentials.
    "nav_path_already_exists": "a saved path of that name already exists for this app",
    "nav_path_not_found": "no saved path of that name exists for this app",
    "nav_path_package_mismatch": "that saved path belongs to another app; check the path "
    "against the installed build",
    "route_open_failed": "the route could not be opened; check the route name and the "
    "app's route template",
    "device_farm_error": "the farm failed to handle this call; see the farm log",
}

# Session of the tool call being served, for log lines written when it fails.
SESSION_IN_CALL: ContextVar[str | None] = ContextVar("session_in_call", default=None)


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


def _message_for(error: DeviceFarmError) -> str:
    fixed = _FIXED_MESSAGES.get(error.code)
    if fixed is None:
        return error.message
    logger.warning(
        "tool failed; the caller got a fixed message",
        extra={
            "code": error.code,
            "session_id": SESSION_IN_CALL.get(),
            "error_message": redact(error.message),
        },
    )
    return fixed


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
            return error_result(cause.code, _message_for(cause), details)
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
