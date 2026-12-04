"""Interfaces injected into every component, so device workers can move to another host.

AdbClient exposes only named operations with typed arguments. There is deliberately no
method that takes a shell string or an adb argv. `devices_l`, `getprop`, `dump_ui` and
`logcat` return raw text because their parsers are pure functions owned by WP03/WP05/WP10
and tested on recordings; the other reads return typed models.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Protocol

from pydantic import SecretStr

from devicefarm.contracts.ids import AdbSerial, ArtifactId
from devicefarm.contracts.models import (
    AdbAddress,
    AppUri,
    ArtifactMeta,
    ArtifactRecord,
    BatteryStatus,
    BuildOutput,
    BuildRequest,
    DisplaySettings,
    DisplaySize,
    MdnsService,
    PackageId,
    UiHierarchy,
    UiNode,
)
from devicefarm.contracts.states import Framework


class Clock(Protocol):
    """Source of time. The only place anything may read the current time."""

    def now(self) -> datetime:
        """Return the current timezone-aware UTC time."""
        ...


class AdbClient(Protocol):
    """Allowlisted adb operations.

    Every method raises `AdbCommandFailed` on a non-zero exit or missing device and
    `AdbTimeout` when the operation is killed.

    Implementations must validate `PackageId` and `AppUri` arguments with a pydantic
    `TypeAdapter` on entry (annotations alone do not validate). `adb shell` joins its
    argv with spaces and hands the string to the phone's `sh`, so every argument bound
    for the device shell must also be quoted (`shlex.quote`) even after validation.
    """

    async def devices_l(self) -> str:
        """Return the stdout of `adb devices -l`."""
        ...

    async def mdns_services(self) -> list[MdnsService]:
        """Return wireless-debugging services advertised on the LAN (`adb mdns services`)."""
        ...

    async def pair(self, address: AdbAddress, pairing_code: SecretStr) -> None:
        """Pair with a phone's pairing endpoint; the code never appears in logs or errors."""
        ...

    async def connect(self, address: AdbAddress) -> None:
        """Connect to a paired phone's wireless-debugging endpoint."""
        ...

    async def disconnect(self, address: AdbAddress) -> None:
        """Drop a wireless connection."""
        ...

    async def getprop(self, serial: AdbSerial) -> str:
        """Return the full `getprop` listing."""
        ...

    async def battery_status(self, serial: AdbSerial) -> BatteryStatus:
        """Probe battery level, charging state and temperature."""
        ...

    async def display_settings(self, serial: AdbSerial) -> DisplaySettings:
        """Read physical and override display values; sessions store this to restore later."""
        ...

    async def set_display_size(self, serial: AdbSerial, size: DisplaySize | None) -> None:
        """Override display size; `None` resets it to the physical value."""
        ...

    async def set_density(self, serial: AdbSerial, dpi: int | None) -> None:
        """Override display density; `None` resets it to the physical value."""
        ...

    async def set_font_scale(self, serial: AdbSerial, scale: float) -> None:
        """Set the `system font_scale` setting."""
        ...

    async def install(self, serial: AdbSerial, apk: Path) -> None:
        """Install or replace an APK that the build framework already validated."""
        ...

    async def uninstall(self, serial: AdbSerial, package_id: PackageId) -> None:
        """Remove a package."""
        ...

    async def clear_data(self, serial: AdbSerial, package_id: PackageId) -> None:
        """Clear a package's data (`pm clear`)."""
        ...

    async def launch(self, serial: AdbSerial, package_id: PackageId) -> None:
        """Start a package's launcher activity."""
        ...

    async def force_stop(self, serial: AdbSerial, package_id: PackageId) -> None:
        """Stop a package."""
        ...

    async def open_uri(self, serial: AdbSerial, uri: AppUri, package_id: PackageId) -> None:
        """Fire a VIEW intent for `uri`, restricted to `package_id`."""
        ...

    async def screencap(self, serial: AdbSerial) -> bytes:
        """Return a PNG of the current screen."""
        ...

    async def dump_ui(self, serial: AdbSerial) -> str:
        """Return the `uiautomator dump` XML."""
        ...

    async def tap(self, serial: AdbSerial, x: int, y: int) -> None:
        """Tap at physical pixel coordinates already checked against the screen size."""
        ...

    async def swipe(  # two points plus duration is the operation itself
        self, serial: AdbSerial, start: tuple[int, int], end: tuple[int, int], duration_ms: int
    ) -> None:
        """Swipe between two checked points."""
        ...

    async def input_text(self, serial: AdbSerial, text: str) -> None:
        """Type text; the implementation escapes it for `input text`."""
        ...

    async def press_back(self, serial: AdbSerial) -> None:
        """Send the BACK key event."""
        ...

    async def logcat(self, serial: AdbSerial, since: datetime | None) -> str:
        """Return a bounded logcat dump, from `since` if given."""
        ...


class BuildProvider(Protocol):
    """Builds an APK for one framework inside its pinned container."""

    @property
    def framework(self) -> Framework:
        """Framework this provider builds."""
        ...

    async def build(self, request: BuildRequest) -> BuildOutput:
        """Run the build.

        Raises:
            BuildFailed: The tool failed or no APK was produced.
            BuildTimeout: `request.timeout_seconds` elapsed.
        """
        ...


class AppAdapter(Protocol):
    """Framework-specific knowledge about a running app."""

    @property
    def framework(self) -> Framework:
        """Framework this adapter understands."""
        ...

    @property
    def crash_patterns(self) -> Sequence[str]:
        """Regular expressions that mark a crash in logcat for this framework."""
        ...

    def test_id_of(self, node: UiNode) -> str | None:
        """Return the node's test ID, read from whichever attribute the framework uses."""
        ...

    def route_uri(self, route: str) -> str:
        """Return the URI that opens `route` directly."""
        ...


class Inspector(Protocol):
    """Produces a UI hierarchy (uiautomator, WebView over CDP, ...)."""

    @property
    def name(self) -> str:
        """Name used in `devicefarm.yaml` `inspectors`."""
        ...

    async def inspect(self, serial: AdbSerial) -> UiHierarchy:
        """Capture the current hierarchy."""
        ...


class ArtifactStore(Protocol):
    """Immutable evidence storage outside any worktree."""

    async def put(self, content: bytes, meta: ArtifactMeta) -> ArtifactRecord:
        """Store content and return its record with checksum and size."""
        ...

    async def get(self, artifact_id: ArtifactId) -> bytes:
        """Return stored content; raises `ArtifactNotFound`."""
        ...

    async def record(self, artifact_id: ArtifactId) -> ArtifactRecord:
        """Return the stored record; raises `ArtifactNotFound`."""
        ...
