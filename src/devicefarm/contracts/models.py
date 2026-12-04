"""Data that crosses module boundaries. Every model is frozen and rejects unknown fields."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Final

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    PositiveInt,
)

from devicefarm.contracts.ids import AdbSerial, ArtifactId, BuildId, DeviceId, SessionId
from devicefarm.contracts.states import (
    AdbConnectionState,
    ArtifactKind,
    DeviceHealth,
    DeviceStatus,
    Framework,
)

type CommitSha = Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")]
type Port = Annotated[int, Field(ge=1, le=65535)]

PACKAGE_ID_PATTERN: Final = r"^[A-Za-z][A-Za-z0-9_]*(\.[A-Za-z][A-Za-z0-9_]*)+$"
type PackageId = Annotated[str, Field(pattern=PACKAGE_ID_PATTERN)]

# Schemes that reach device content or other apps' components rather than the app
# under test; a deep link must never open them.
BLOCKED_URI_SCHEMES: Final = frozenset({"file", "content", "intent", "javascript", "data"})


def _allowed_scheme(uri: str) -> str:
    scheme = uri.partition(":")[0]
    if scheme in BLOCKED_URI_SCHEMES:
        raise ValueError(f"URI scheme {scheme!r} is not allowed for deep links")
    return uri


# `scheme://` followed only by RFC 3986 characters minus quote, backtick, `$`,
# backslash and whitespace, so a URI cannot carry shell syntax or a second argument.
type AppUri = Annotated[
    str,
    Field(pattern=r"^[a-z][a-z0-9+.\-]*://[A-Za-z0-9\-._~:/?#\[\]@!&()*+,;=%]*$"),
    AfterValidator(_allowed_scheme),
]


class _Contract(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AdbAddress(_Contract):
    """Wireless-debugging endpoint.

    The host must start alphanumeric, so it can never be read as an adb flag.
    """

    host: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9.:\-]*$")
    port: Port


class MdnsService(_Contract):
    """One entry of `adb mdns services`; parsed by WP03 from a recording."""

    name: str
    service_type: str
    host: str
    port: Port


class DeviceInfo(_Contract):
    """One line of `adb devices -l`. Only serial and state are always present."""

    serial: AdbSerial
    state: AdbConnectionState
    product: str | None = None
    model: str | None = None
    device: str | None = None
    usb: str | None = None
    transport_id: int | None = None


class BatteryStatus(_Contract):
    """Battery probe used for health and scheduling score."""

    level_percent: Annotated[int, Field(ge=0, le=100)]
    charging: bool
    temperature_c: float | None = None


class DisplaySize(_Contract):
    """Width and height in physical pixels."""

    width: PositiveInt
    height: PositiveInt


class DisplaySettings(_Contract):
    """Physical values plus any override, so a session can restore what it found."""

    physical_size: DisplaySize
    override_size: DisplaySize | None = None
    physical_density: PositiveInt
    override_density: PositiveInt | None = None
    font_scale: Annotated[float, Field(gt=0)]


class Lease(_Contract):
    """Exclusive hold on a device. `lease_id` is the holding session's ID."""

    device_id: DeviceId
    lease_id: SessionId
    expires_at: AwareDatetime


class Device(_Contract):
    """Registry record, one per `ro.serialno`; mirrors the `devices` table."""

    id: DeviceId
    hardware_serial: str
    adb_serial: AdbSerial
    model: str
    manufacturer: str
    api_level: PositiveInt
    abi: str
    status: DeviceStatus
    health: DeviceHealth
    last_seen_at: AwareDatetime
    lease: Lease | None = None


class Bounds(_Contract):
    """Screen rectangle in physical pixels, as `uiautomator dump` reports it."""

    left: NonNegativeInt
    top: NonNegativeInt
    right: NonNegativeInt
    bottom: NonNegativeInt


class UiNode(_Contract):
    """One view in the hierarchy.

    Holds the raw Android attributes only; which one is the app's test ID is the
    AppAdapter's decision, because it differs per framework.
    """

    class_name: str
    resource_id: str | None = None
    text: str | None = None
    content_desc: str | None = None
    bounds: Bounds
    clickable: bool = False
    enabled: bool = True
    children: tuple[UiNode, ...] = ()


class UiHierarchy(_Contract):
    """Snapshot returned by an Inspector."""

    captured_at: AwareDatetime
    root: UiNode


class BuildRequest(_Contract):
    """Input to a BuildProvider.

    Paths come from validated config; `worktree` is mounted read-only and the APK
    must land under `output_dir`, which is outside any worktree.
    """

    build_id: BuildId
    commit_sha: CommitSha
    worktree: Path
    output_dir: Path
    timeout_seconds: PositiveInt
    project_file: str | None = None
    target_framework: str | None = None


class BuildManifest(_Contract):
    """Identity of an immutable APK: what was built, from which commit, with which tools."""

    build_id: BuildId
    commit_sha: CommitSha
    framework: Framework
    package_id: str
    apk_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    toolchain: dict[str, str]


class BuildOutput(_Contract):
    """What a provider produced."""

    apk_path: Path
    log_path: Path
    manifest: BuildManifest


class ArtifactMeta(_Contract):
    """Caller-supplied description of an artifact; every artifact is tied to a build."""

    kind: ArtifactKind
    media_type: str
    build_id: BuildId
    commit_sha: CommitSha
    session_id: SessionId | None = None
    label: str | None = None


class ArtifactRecord(_Contract):
    """Stored artifact: the metadata plus what the store measured."""

    id: ArtifactId
    meta: ArtifactMeta
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size_bytes: NonNegativeInt
    created_at: AwareDatetime
