"""Error hierarchy. `code` is the stable string in the API/MCP error shape."""

from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

type ErrorDetail = str | int | float | bool | None


class DeviceFarmError(Exception):
    """Root of every error the farm raises on purpose.

    Args:
        message: Human-readable; says what failed and what the caller can do.
        details: Offending ids, serials or paths (already redacted).
    """

    code: ClassVar[str] = "device_farm_error"

    def __init__(self, message: str, details: Mapping[str, ErrorDetail] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details: dict[str, ErrorDetail] = dict(details or {})


class ConfigInvalid(DeviceFarmError):
    """`devicefarm.yaml` is missing, unparsable or fails validation."""

    code = "config_invalid"


class DeviceUnavailable(DeviceFarmError):
    """No device matches, or the requested one is not `available`."""

    code = "device_unavailable"


class LeaseExpired(DeviceFarmError):
    """The session's lease ran out before the call."""

    code = "lease_expired"


class AdbCommandFailed(DeviceFarmError):
    """An allowlisted adb operation exited non-zero or the device is gone."""

    code = "adb_command_failed"


class AdbTimeout(DeviceFarmError):
    """An adb operation exceeded its timeout and was killed."""

    code = "adb_timeout"


class AdbParseError(DeviceFarmError):
    """adb printed output the parser does not understand."""

    code = "adb_parse_error"


class BuildFailed(DeviceFarmError):
    """The build tool exited non-zero or produced no valid APK."""

    code = "build_failed"


class BuildTimeout(DeviceFarmError):
    """The build exceeded `timeout_seconds` and its container was killed."""

    code = "build_timeout"


class ArtifactNotFound(DeviceFarmError):
    """No artifact with the given ID."""

    code = "artifact_not_found"
