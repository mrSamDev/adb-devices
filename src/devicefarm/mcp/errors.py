"""Tool failures in the farm's error shape, `{"error": {"code", "message", "details"}}`."""

from __future__ import annotations

import logging
from typing import ClassVar

from mcp_types import CallToolResult, TextContent
from pydantic import ValidationError

from devicefarm.api.errors import ErrorBody, ErrorResponse
from devicefarm.contracts.errors import DeviceFarmError, ErrorDetail

logger = logging.getLogger(__name__)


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


def error_result(
    code: str, message: str, details: dict[str, ErrorDetail] | None = None
) -> CallToolResult:
    """Build a failed tool result whose text is the shared error shape."""
    body = ErrorResponse(error=ErrorBody(code=code, message=message, details=details or {}))
    return CallToolResult(
        content=[TextContent(text=body.model_dump_json())],
        is_error=True,
    )


def failure_result(error: Exception) -> CallToolResult:
    """Map whatever escaped a tool to the shared shape without echoing caller input."""
    cause = error.__cause__
    if isinstance(cause, DeviceFarmError):
        return error_result(cause.code, cause.message, cause.details)
    if isinstance(cause, ValidationError):
        fields = sorted({".".join(str(part) for part in err["loc"]) for err in cause.errors()})
        # Pydantic messages can quote the rejected value, which may be a secret.
        return error_result(
            InvalidToolArguments.code,
            f"invalid arguments: check {', '.join(fields) or 'the request'} against the schema",
            {"fields": ", ".join(fields)},
        )
    logger.error("tool failed without a typed error", exc_info=error)
    return error_result("internal_error", "the farm failed to handle this call; see the farm log")
