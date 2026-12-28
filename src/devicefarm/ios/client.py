"""`AdbClient` over iOS simulators: `simctl` for the device, AXe for input and the UI tree.

A simulator that is already booted is the equivalent of a plugged-in phone; the farm does
not boot or shut simulators down.
"""

from __future__ import annotations

import asyncio
import math
import re
import shutil
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Final, Never

import structlog
from pydantic import SecretStr, TypeAdapter

from devicefarm.contracts.errors import AdbCommandFailed, AdbParseError, AdbTimeout, BuildFailed
from devicefarm.contracts.ids import AdbSerial
from devicefarm.contracts.models import (
    AdbAddress,
    AppUri,
    BatteryStatus,
    DisplaySettings,
    DisplaySize,
    MdnsService,
    PackageId,
)
from devicefarm.ios.bundle import read_info, unpack_bundle
from devicefarm.ios.parsers import (
    CONTENT_SIZE_SCALES,
    Simulator,
    content_size_for,
    foreground_bundles,
    parse_booted,
    parse_scale,
    render_devices_l,
    render_getprop,
    render_threadtime,
    render_ui_xml,
)
from devicefarm.ios.runner import (
    SCHEME_APPROVAL_DOMAIN,
    SCHEME_APPROVAL_KEY_PREFIX,
    AxeOperation,
    SimctlOperation,
    SimulatorCommand,
    SimulatorRunner,
)

_log = structlog.get_logger()

_PACKAGE_ID: Final[TypeAdapter[str]] = TypeAdapter(PackageId)
_APP_URI: Final[TypeAdapter[str]] = TypeAdapter(AppUri)
# Exactly a UDID: simctl also accepts the word "booted" and device names, which would let a
# command land on a simulator the session does not hold.
_UDID: Final = re.compile(r"^[0-9A-F]{8}(-[0-9A-F]{4}){3}-[0-9A-F]{12}$")
_SLOW_SECONDS: Final = 120.0
_LOG_MAX_BYTES: Final = 256 * 1024 * 1024
# The whole system log grows by megabytes a minute; apps installed on a simulator run from
# this directory, system apps and daemons do not.
_INSTALLED_APPS_ONLY: Final = 'processImagePath CONTAINS "/Containers/Bundle/Application/"'
# simctl exits with the POSIX code of its error; ESRCH means the app was not running.
_NOT_RUNNING_EXIT: Final = 3
# Android defines 160 dpi as one pixel per layout unit, so this keeps px = unit * dpi / 160.
_DPI_PER_SCALE: Final = 160


class SimulatorClient:
    """Allowlisted simulator operations; satisfies `contracts.protocols.AdbClient`.

    Args:
        runner: Starts the host tools; the only way this class touches a process.
        bundle_root: Directory every installable build must live under.
    """

    def __init__(self, runner: SimulatorRunner, bundle_root: Path) -> None:
        self._runner = runner
        self._bundle_root = bundle_root
        # Screen and architecture variables are fixed by a UDID's device type, and every
        # tap would otherwise start an extra process to read the scale.
        self._env_values: dict[tuple[AdbSerial, str], str] = {}
        # Discovery reads the identity of every simulator right after listing them. Each entry
        # is used once, so any later `getprop` asks `simctl` whether it is still booted.
        self._listed: dict[str, Simulator] = {}

    async def _simctl(
        self,
        operation: SimctlOperation,
        serial: AdbSerial,
        *args: str,
        timeout_seconds: float = 30.0,
    ) -> str:
        command = SimulatorCommand(operation, (_udid(serial), *args), serial, timeout_seconds)
        return (await self._runner.run(command)).decode(errors="replace")

    async def _axe(self, operation: AxeOperation, serial: AdbSerial, *args: str) -> str:
        command = SimulatorCommand(operation, (*args, "--udid", _udid(serial)), serial)
        return (await self._runner.run(command)).decode(errors="replace")

    async def _booted(self) -> list[Simulator]:
        command = SimulatorCommand(SimctlOperation.LIST, ("devices", "booted", "--json"))
        return parse_booted((await self._runner.run(command)).decode(errors="replace"))

    async def _getenv(self, serial: AdbSerial, name: str) -> str:
        cached = self._env_values.get((serial, name))
        if cached is not None:
            return cached
        value = (await self._simctl(SimctlOperation.GETENV, serial, name)).strip()
        if value:
            self._env_values[serial, name] = value
        return value

    async def _scale(self, serial: AdbSerial) -> float:
        return parse_scale(await self._getenv(serial, "SIMULATOR_MAINSCREEN_SCALE"))

    async def devices_l(self) -> str:
        """Return the booted iOS simulators in the `adb devices -l` form."""
        booted = await self._booted()
        self._listed = {simulator.udid: simulator for simulator in booted}
        return render_devices_l(booted)

    async def mdns_services(self) -> list[MdnsService]:
        """Simulators are local, so nothing is advertised."""
        return []

    async def pair(self, address: AdbAddress, pairing_code: SecretStr) -> None:
        """Not supported: simulators have no wireless debugging."""
        _no_network(address)

    async def connect(self, address: AdbAddress) -> None:
        """Not supported: simulators have no wireless debugging."""
        _no_network(address)

    async def disconnect(self, address: AdbAddress) -> None:
        """Not supported: simulators have no wireless debugging."""
        _no_network(address)

    async def getprop(self, serial: AdbSerial) -> str:
        """Return the simulator's identity in the `getprop` form."""
        _udid(serial)
        simulator = self._listed.pop(serial, None)
        if simulator is None:
            simulator = next((sim for sim in await self._booted() if sim.udid == serial), None)
        if simulator is None:
            raise AdbCommandFailed(f"simulator {serial} is not booted", {"serial": serial})
        # "arm64 x86_64": the host's own architecture comes first.
        archs = (await self._getenv(serial, "SIMULATOR_ARCHS")).split()
        if not archs:
            raise AdbParseError(f"simulator {serial} reports no architecture", {"serial": serial})
        return render_getprop(simulator, archs[0])

    async def battery_status(self, serial: AdbSerial) -> BatteryStatus:
        """Report mains power: a simulator has no battery, so it never limits scheduling."""
        _udid(serial)
        return BatteryStatus(level_percent=100, charging=True)

    async def display_settings(self, serial: AdbSerial) -> DisplaySettings:
        """Read the screen size, scale and Dynamic Type size."""
        size: list[int] = []
        for name in ("SIMULATOR_MAINSCREEN_WIDTH", "SIMULATOR_MAINSCREEN_HEIGHT"):
            text = await self._getenv(serial, name)
            if not text.isdecimal():
                raise AdbParseError(f"{name} of {serial} is not a number", {"serial": serial})
            size.append(int(text))
        scale = await self._scale(serial)
        category = (await self._simctl(SimctlOperation.UI, serial, "content_size")).strip()
        if category not in CONTENT_SIZE_SCALES:
            raise AdbParseError(
                f"simulator {serial} reports content size {category[:40]!r}", {"serial": serial}
            )
        return DisplaySettings(
            physical_size=DisplaySize(width=size[0], height=size[1]),
            physical_density=round(scale * _DPI_PER_SCALE),
            font_scale=CONTENT_SIZE_SCALES[category],
        )

    async def set_display_size(self, serial: AdbSerial, size: DisplaySize | None) -> None:
        """Refuse an override; `None` is accepted because there is never one to reset."""
        _udid(serial)
        if size is not None:
            _unsupported(serial, "set_display_size", "reserve a different simulator model")

    async def set_density(self, serial: AdbSerial, dpi: int | None) -> None:
        """Refuse an override; `None` is accepted because there is never one to reset."""
        _udid(serial)
        if dpi is not None:
            _unsupported(serial, "set_density", "use font_scale, or a different simulator model")

    async def set_font_scale(self, serial: AdbSerial, scale: float) -> None:
        """Set the Dynamic Type category closest to `scale`."""
        if not 0 < scale < math.inf:
            raise AdbCommandFailed(
                f"font scale must be a positive finite number, got {scale}", {"serial": serial}
            )
        await self._simctl(SimctlOperation.UI, serial, "content_size", content_size_for(scale))

    async def install(self, serial: AdbSerial, apk: Path) -> None:
        """Install a stored simulator build, a zip holding one `.app`."""
        checked = await asyncio.to_thread(self._checked_archive, apk, serial)
        workspace = Path(tempfile.mkdtemp(prefix="devicefarm-ios-"))
        try:
            app = await _in_thread(partial(unpack_bundle, checked, workspace))
            await self._install_app(serial, app)
        finally:
            await _remove_tree(workspace)

    async def _install_app(self, serial: AdbSerial, app: Path) -> None:
        await self._simctl(SimctlOperation.INSTALL, serial, str(app), timeout_seconds=_SLOW_SECONDS)

    def _checked_archive(self, archive: Path, serial: AdbSerial) -> Path:
        root = self._bundle_root.resolve()
        resolved = archive.resolve()
        if (
            resolved != archive
            or not resolved.is_relative_to(root)
            or resolved.suffix != ".zip"
            or not resolved.is_file()
        ):
            raise AdbCommandFailed(
                f"install needs a resolved path to a simulator build (.zip) under {root}, "
                f"got {archive}",
                {"serial": serial, "operation": "install"},
            )
        return resolved

    async def uninstall(self, serial: AdbSerial, package_id: PackageId) -> None:
        """Remove an app and its data container."""
        await self._simctl(SimctlOperation.UNINSTALL, serial, _package(package_id))

    async def clear_data(self, serial: AdbSerial, package_id: PackageId) -> None:
        """Reinstall the app, which is how a simulator drops its data container.

        Keychain items outlive this: `simctl` can only reset the keychain of the whole device.
        """
        installed = await self._app_path(serial, package_id)
        workspace = Path(tempfile.mkdtemp(prefix="devicefarm-ios-"))
        kept = workspace / installed.name
        # From the uninstall until the reinstall succeeds the copy may be the only one left,
        # even when the uninstall itself reports failure.
        only_copy = False
        try:
            try:
                await _in_thread(partial(shutil.copytree, installed, kept, symlinks=True))
            except OSError as err:
                raise AdbCommandFailed(
                    f"cannot keep a copy of {package_id} to reinstall, so it was left as is: {err}",
                    {"serial": serial, "operation": "clear_data"},
                ) from err
            only_copy = True
            await self._replace_app(serial, package_id, kept)
            only_copy = False
        finally:
            if not only_copy:
                await _remove_tree(workspace)

    async def _replace_app(self, serial: AdbSerial, package_id: PackageId, kept: Path) -> None:
        try:
            await self.uninstall(serial, package_id)
            await self._install_app(serial, kept)
        except (AdbCommandFailed, AdbTimeout) as err:
            raise type(err)(
                f"{package_id} may be removed and not reinstalled; its copy is kept at {kept}: "
                f"{err.message}",
                err.details,
            ) from err
        except asyncio.CancelledError:
            _log.warning(
                "simulator_app_copy_kept", serial=serial, package_id=package_id, path=str(kept)
            )
            raise

    async def _app_path(self, serial: AdbSerial, package_id: PackageId) -> Path:
        out = await self._simctl(
            SimctlOperation.GET_APP_CONTAINER, serial, _package(package_id), "app"
        )
        path = Path(out.strip())
        if not path.is_absolute() or path.suffix != ".app":
            raise AdbParseError(
                f"simctl gave no bundle path for {package_id} on {serial}", {"serial": serial}
            )
        return path

    async def launch(self, serial: AdbSerial, package_id: PackageId) -> None:
        """Start an app, or bring it to the front when it already runs."""
        await self._simctl(SimctlOperation.LAUNCH, serial, _package(package_id))

    async def force_stop(self, serial: AdbSerial, package_id: PackageId) -> None:
        """Stop an app; like `am force-stop`, stopping one that is not running succeeds."""
        try:
            await self._simctl(SimctlOperation.TERMINATE, serial, _package(package_id))
        except AdbCommandFailed as err:
            if err.details.get("exit_code") != _NOT_RUNNING_EXIT:
                raise

    async def open_uri(self, serial: AdbSerial, uri: AppUri, package_id: PackageId) -> None:
        """Open `uri` if `package_id` registers its scheme.

        `simctl openurl` cannot name the receiving app, so without the check `https://` would
        open Safari. iOS also asks "Open in <app>?" the first time, and the session cannot
        answer a system prompt, so the scheme is approved for the app beforehand.
        """
        _APP_URI.validate_python(uri)
        app = await self._app_path(serial, package_id)
        try:
            info = await asyncio.to_thread(read_info, app)
        except BuildFailed as err:
            raise AdbCommandFailed(
                f"cannot read the URL schemes of {package_id}: {err.message}", {"serial": serial}
            ) from err
        scheme = uri.partition(":")[0]
        if scheme not in info.url_schemes:
            raise AdbCommandFailed(
                f"{package_id} does not register the URL scheme {scheme!r}; add it to "
                "CFBundleURLTypes or fix navigation.route_url",
                {"serial": serial, "package_id": package_id},
            )
        approval = f"{SCHEME_APPROVAL_KEY_PREFIX}{scheme}"
        write = ("defaults", "write", SCHEME_APPROVAL_DOMAIN, approval, "-string", package_id)
        await self._simctl(SimctlOperation.SPAWN, serial, *write)
        await self._simctl(SimctlOperation.OPENURL, serial, uri)

    async def screencap(self, serial: AdbSerial) -> bytes:
        """Return a PNG of the current screen."""
        args = (_udid(serial), "screenshot", "--type=png", "-")
        return await self._runner.run(SimulatorCommand(SimctlOperation.IO, args, serial))

    async def dump_ui(self, serial: AdbSerial) -> str:
        """Return the accessibility tree in the `uiautomator dump` form."""
        scale = await self._scale(serial)
        tree = await self._axe(AxeOperation.DESCRIBE_UI, serial)
        # Read after the tree: an app that came to the front is in the later list.
        jobs = await self._simctl(SimctlOperation.SPAWN, serial, "launchctl", "list")
        return await asyncio.to_thread(render_ui_xml, tree, foreground_bundles(jobs), scale)

    async def tap(self, serial: AdbSerial, x: int, y: int) -> None:
        """Tap at physical pixel coordinates."""
        _require_non_negative(serial, x, y)
        at_x, at_y = _points(await self._scale(serial), x, y)
        await self._axe(AxeOperation.TAP, serial, "-x", at_x, "-y", at_y)

    async def swipe(
        self, serial: AdbSerial, start: tuple[int, int], end: tuple[int, int], duration_ms: int
    ) -> None:
        """Swipe between two points given in physical pixels."""
        _require_non_negative(serial, *start, *end, duration_ms)
        x1, y1, x2, y2 = _points(await self._scale(serial), *start, *end)
        path = ("--start-x", x1, "--start-y", y1, "--end-x", x2, "--end-y", y2)
        seconds = f"{duration_ms / 1000:.3f}"
        await self._axe(AxeOperation.SWIPE, serial, *path, "--duration", seconds)

    async def input_text(self, serial: AdbSerial, text: str) -> None:
        """Type text into the focused field."""
        if text.startswith("-"):
            raise AdbCommandFailed(
                "input text with a leading '-' is not supported: axe would read it as an option; "
                "rephrase the text",
                {"serial": serial, "operation": "input_text"},
            )
        await self._axe(AxeOperation.TYPE, serial, text)

    async def press_back(self, serial: AdbSerial) -> None:
        """Not supported: iOS has no BACK key."""
        _udid(serial)
        _unsupported(serial, "press_back", "tap the app's own back button")

    async def logcat(self, serial: AdbSerial, since: datetime | None) -> str:
        """Return the log of installed apps in the threadtime form, from `since` if given."""
        args = ["log", "show", "--style", "ndjson", "--predicate", _INSTALLED_APPS_ONLY]
        if since is not None:
            if since.utcoffset() is None:
                raise AdbCommandFailed("logcat `since` must be timezone-aware", {"serial": serial})
            args += ["--start", since.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S%z")]
        command = SimulatorCommand(
            SimctlOperation.SPAWN, (_udid(serial), *args), serial, _SLOW_SECONDS, _LOG_MAX_BYTES
        )
        out = await self._runner.run(command)
        return await asyncio.to_thread(_decode_log, out)


def _decode_log(out: bytes) -> str:
    return render_threadtime(out.decode(errors="replace"))


async def _in_thread[T](work: Callable[[], T]) -> T:
    """`asyncio.to_thread` that a cancellation does not leave running behind the cleanup."""
    task = asyncio.create_task(asyncio.to_thread(work))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait({task})
        raise


async def _remove_tree(directory: Path) -> None:
    await asyncio.to_thread(shutil.rmtree, directory, ignore_errors=True)


def _udid(serial: AdbSerial) -> str:
    if _UDID.fullmatch(serial) is None:
        raise AdbCommandFailed("not a simulator UDID", {"serial": serial[:64]})
    return serial


def _package(package_id: str) -> str:
    return _PACKAGE_ID.validate_python(package_id)


def _points(scale: float, *pixels: int) -> tuple[str, ...]:
    return tuple(f"{value / scale:.2f}" for value in pixels)


def _require_non_negative(serial: AdbSerial, *values: int) -> None:
    if any(value < 0 for value in values):
        raise AdbCommandFailed(
            f"input coordinates and durations must be non-negative, got {values}",
            {"serial": serial},
        )


def _unsupported(serial: AdbSerial, operation: str, instead: str) -> Never:
    raise AdbCommandFailed(
        f"{operation} is not available on an iOS simulator; {instead}",
        {"serial": serial, "operation": operation},
    )


def _no_network(address: AdbAddress) -> Never:
    raise AdbCommandFailed(
        f"cannot use {address.host}:{address.port}: iOS simulators are local; boot one with "
        "`xcrun simctl boot`"
    )
