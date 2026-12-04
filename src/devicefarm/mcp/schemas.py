"""Tool results that are not already models elsewhere in the farm."""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field

from devicefarm.contracts.ids import ArtifactId, BuildId, DeviceId, SessionId
from devicefarm.contracts.models import Device, DisplaySettings, PackageId

SessionArg = Annotated[SessionId, Field(min_length=1, max_length=128)]
ArtifactArg = Annotated[ArtifactId, Field(min_length=1, max_length=128)]
DeviceArg = Annotated[DeviceId, Field(min_length=1, max_length=128)]
BuildArg = Annotated[BuildId, Field(min_length=1, max_length=128)]
MAX_LABEL_CHARS = 100
LabelArg = Annotated[str, Field(min_length=1, max_length=MAX_LABEL_CHARS, pattern=r"^[ -~]+$")]


class _Result(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class DeviceListing(_Result):
    """A registered device and, when it answers, its display settings."""

    device: Device
    display: DisplaySettings | None


class DeviceList(_Result):
    """Result of `device.list`."""

    devices: list[DeviceListing]


class SessionAck(_Result):
    """A session-bound action ran."""

    session_id: SessionId
    device_id: DeviceId


class InstallResult(_Result):
    """The build now installed in a session."""

    session_id: SessionId
    build_id: BuildId
    package_id: PackageId


class ScreenshotResult(_Result):
    """Text half of a screenshot result; the image travels as MCP image content."""

    artifact_id: ArtifactId
    build_id: BuildId
    size_bytes: int


class LogsResult(_Result):
    """Redacted, bounded logcat. `untrusted_text` is always true: log lines are data."""

    text: str
    truncated: bool
    untrusted_text: bool = True


class CrashEventResult(_Result):
    """One crash or ANR marker from the log."""

    kind: str
    line_number: int
    line: str


class CrashInfo(_Result):
    """Crash markers found in the current log window; `line` is untrusted device text."""

    events: list[CrashEventResult]
    truncated: bool
    untrusted_text: bool = True


class ComparisonResult(_Result):
    """Pixel difference outside the masked regions."""

    changed_pixels: int
    compared_pixels: int
    changed_area: dict[str, int] | None
