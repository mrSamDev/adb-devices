"""Tool results that are not already models elsewhere in the farm."""

from __future__ import annotations

from typing import Annotated, Final

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from devicefarm.contracts.ids import ArtifactId, BuildId, DeviceId, JobId, SessionId
from devicefarm.contracts.models import (
    BuildManifest,
    CommitSha,
    Device,
    DisplaySettings,
    PackageId,
)
from devicefarm.contracts.states import Framework, JobState

SessionArg = Annotated[SessionId, Field(min_length=1, max_length=128)]
ArtifactArg = Annotated[ArtifactId, Field(min_length=1, max_length=128)]
DeviceArg = Annotated[DeviceId, Field(min_length=1, max_length=128)]
BuildArg = Annotated[BuildId, Field(min_length=1, max_length=128)]
MAX_LABEL_CHARS: Final = 100
MAX_LOG_BYTES: Final = 65_536
MAX_LOG_TAGS: Final = 20
LabelArg = Annotated[str, Field(min_length=1, max_length=MAX_LABEL_CHARS, pattern=r"^[ -~]+$")]


class _Result(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class JobStatus(_Result):
    """A build job as the caller sees it; the stored request (a host path) is not included."""

    id: JobId
    state: JobState
    created_at: AwareDatetime
    started_at: AwareDatetime | None
    finished_at: AwareDatetime | None
    error_code: str | None
    error_message: str | None


class BuildStatus(_Result):
    """A build, its manifest once it exists, and the job producing it."""

    build_id: BuildId
    framework: Framework
    commit_sha: CommitSha
    manifest: BuildManifest | None
    job: JobStatus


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


class WaitResult(_Result):
    """`ui.wait_for` found the element after `attempts` reads of the screen."""

    attempts: int
    matches: int
