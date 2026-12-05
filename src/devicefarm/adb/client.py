"""`AdbClient` over an injected `CommandRunner`.

Arguments bound for the phone's shell are validated, then `shlex.quote`d: the shell
subcommand joins its argv with spaces and gives the string to `sh` on the phone, so a list
element is not a safe boundary by itself. Arguments that the host tool itself consumes
(serial, host:port, APK path) are validated instead.
"""

from __future__ import annotations

import asyncio
import math
import shlex
from datetime import UTC, datetime
from pathlib import Path
from typing import Final

from pydantic import SecretStr, TypeAdapter

from devicefarm.adb.parsers import (
    extract_ui_xml,
    parse_battery,
    parse_display_settings,
    parse_font_scale,
    sanitize_text,
)
from devicefarm.adb.runner import AdbCommand, AdbOperation, CommandRunner
from devicefarm.contracts.errors import AdbCommandFailed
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

_PACKAGE_ID: Final[TypeAdapter[str]] = TypeAdapter(PackageId)
_APP_URI: Final[TypeAdapter[str]] = TypeAdapter(AppUri)
_QUICK_SECONDS: Final = 15.0
_SLOW_SECONDS: Final = 120.0
# Generous but still bounded: a Samsung M32's buffer measured ~33 MB on hardware. The cap
# exists so a runaway log cannot exhaust the host, not to limit a normal read.
_LOGCAT_MAX_BYTES: Final = 256 * 1024 * 1024
_LOGCAT_TIME_FORMAT: Final = "%m-%d %H:%M:%S.000"


class SubprocessAdbClient:
    """Allowlisted operations; satisfies `contracts.protocols.AdbClient`.

    Args:
        runner: Starts the host tool; the only way this class touches a process.
        apk_root: Directory every installable APK must live under (the build output root).
    """

    def __init__(self, runner: CommandRunner, apk_root: Path) -> None:
        self._runner = runner
        self._apk_root = apk_root

    async def _host(
        self,
        operation: AdbOperation,
        *args: str,
        serial: AdbSerial | None = None,
        timeout_seconds: float = _QUICK_SECONDS,
    ) -> str:
        command = AdbCommand(operation, args, serial, timeout_seconds)
        return (await self._runner.run(command)).decode(errors="replace")

    async def _shell(self, serial: AdbSerial, *words: str) -> str:
        """Run `words` on the phone; every word must be a literal or already quoted."""
        return await self._host(AdbOperation.SHELL, *words, serial=serial)

    async def devices_l(self) -> str:
        """Return the stdout of the device listing with long output."""
        return await self._host(AdbOperation.DEVICES, "-l")

    async def mdns_services(self) -> list[MdnsService]:
        """Not implemented: the mDNS listing output format is unverified."""
        raise AdbCommandFailed(
            "mDNS discovery is not implemented: the output format of the mdns listing "
            "has not been verified on hardware; connect known phones by address instead"
        )

    async def pair(self, address: AdbAddress, pairing_code: SecretStr) -> None:
        """Not implemented: passing the code in argv would expose it in /proc."""
        raise AdbCommandFailed(
            f"pairing with {address.host}:{address.port} is not implemented: whether the pair "
            "command can read the code from stdin has not been verified on hardware; pair "
            "the phone by hand on the gateway"
        )

    async def connect(self, address: AdbAddress) -> None:
        """Connect to a paired wireless endpoint.

        The tool can exit 0 when the connection failed, so success is read from its message.
        """
        target = f"{address.host}:{address.port}"
        out = await self._host(AdbOperation.CONNECT, target)
        if "connected to" not in out:
            raise AdbCommandFailed(
                f"could not connect to {target}: got {sanitize_text(out, 200)!r}; "
                "check the phone is paired and wireless debugging is on",
                {"operation": "connect", "address": target},
            )

    async def disconnect(self, address: AdbAddress) -> None:
        """Drop a wireless connection."""
        await self._host(AdbOperation.DISCONNECT, f"{address.host}:{address.port}")

    async def getprop(self, serial: AdbSerial) -> str:
        """Return the full `getprop` listing."""
        return await self._shell(serial, "getprop")

    async def battery_status(self, serial: AdbSerial) -> BatteryStatus:
        """Probe battery level, charging state and temperature."""
        return parse_battery(await self._shell(serial, "dumpsys", "battery"))

    async def display_settings(self, serial: AdbSerial) -> DisplaySettings:
        """Read physical and override display values."""
        size = await self._shell(serial, "wm", "size")
        density = await self._shell(serial, "wm", "density")
        font_scale = parse_font_scale(
            await self._shell(serial, "settings", "get", "system", "font_scale")
        )
        return parse_display_settings(size, density, font_scale)

    async def set_display_size(self, serial: AdbSerial, size: DisplaySize | None) -> None:
        """Override display size; `None` resets it."""
        value = "reset" if size is None else f"{size.width}x{size.height}"
        await self._shell(serial, "wm", "size", value)

    async def set_density(self, serial: AdbSerial, dpi: int | None) -> None:
        """Override display density; `None` resets it."""
        if dpi is not None and dpi <= 0:
            raise AdbCommandFailed(
                f"density must be a positive number of dpi, got {dpi}", {"serial": serial}
            )
        await self._shell(serial, "wm", "density", "reset" if dpi is None else str(dpi))

    async def set_font_scale(self, serial: AdbSerial, scale: float) -> None:
        """Set the `system font_scale` setting."""
        if not 0 < scale < math.inf:
            raise AdbCommandFailed(
                f"font scale must be a positive finite number, got {scale}", {"serial": serial}
            )
        await self._shell(serial, "settings", "put", "system", "font_scale", str(scale))

    async def install(self, serial: AdbSerial, apk: Path) -> None:
        """Install or replace an APK.

        The path must already be in resolved form (no `..`, no symlink anywhere in it), be
        an existing `.apk` file under the build root, and, being absolute, can never read
        as an option.
        """
        checked = await asyncio.to_thread(self._checked_apk, apk, serial)
        await self._host(
            AdbOperation.INSTALL, "-r", str(checked), serial=serial, timeout_seconds=_SLOW_SECONDS
        )

    def _checked_apk(self, apk: Path, serial: AdbSerial) -> Path:
        details = {"serial": serial, "operation": "install"}
        try:
            resolved = apk.resolve(strict=True)
        except OSError as err:
            raise AdbCommandFailed(
                f"install needs an existing .apk file, got {apk}", details
            ) from err
        inside = resolved.is_relative_to(self._apk_root.resolve())
        if resolved != apk or not inside or resolved.suffix != ".apk" or not resolved.is_file():
            raise AdbCommandFailed(
                f"install needs a resolved path to an .apk file under {self._apk_root} "
                f"(no '..' or symlinks), got {apk}",
                details,
            )
        return resolved

    async def uninstall(self, serial: AdbSerial, package_id: PackageId) -> None:
        """Remove a package."""
        _PACKAGE_ID.validate_python(package_id)
        await self._host(AdbOperation.UNINSTALL, package_id, serial=serial)

    async def clear_data(self, serial: AdbSerial, package_id: PackageId) -> None:
        """Clear a package's data."""
        await self._shell(serial, "pm", "clear", _package(package_id))

    async def launch(self, serial: AdbSerial, package_id: PackageId) -> None:
        """Start a package's launcher activity."""
        await self._shell(
            serial,
            "monkey",
            "-p",
            _package(package_id),
            "-c",
            "android.intent.category.LAUNCHER",
            "1",
        )

    async def force_stop(self, serial: AdbSerial, package_id: PackageId) -> None:
        """Stop a package."""
        await self._shell(serial, "am", "force-stop", _package(package_id))

    async def open_uri(self, serial: AdbSerial, uri: AppUri, package_id: PackageId) -> None:
        """Fire a VIEW intent for `uri`, restricted to `package_id`."""
        _APP_URI.validate_python(uri)
        await self._shell(
            serial,
            "am",
            "start",
            "-a",
            "android.intent.action.VIEW",
            "-d",
            shlex.quote(uri),
            _package(package_id),
        )

    async def screencap(self, serial: AdbSerial) -> bytes:
        """Return a PNG of the current screen."""
        command = AdbCommand(
            AdbOperation.EXEC_OUT, ("screencap", "-p"), serial, timeout_seconds=_QUICK_SECONDS
        )
        return await self._runner.run(command)

    async def dump_ui(self, serial: AdbSerial) -> str:
        """Return the `uiautomator dump` XML."""
        out = await self._host(
            AdbOperation.EXEC_OUT, "uiautomator", "dump", "/dev/tty", serial=serial
        )
        return extract_ui_xml(out)

    async def tap(self, serial: AdbSerial, x: int, y: int) -> None:
        """Tap at physical pixel coordinates."""
        _require_non_negative(serial, x, y)
        await self._shell(serial, "input", "tap", str(x), str(y))

    async def swipe(
        self, serial: AdbSerial, start: tuple[int, int], end: tuple[int, int], duration_ms: int
    ) -> None:
        """Swipe between two points."""
        _require_non_negative(serial, *start, *end, duration_ms)
        await self._shell(serial, "input", "swipe", *map(str, (*start, *end, duration_ms)))

    async def input_text(self, serial: AdbSerial, text: str) -> None:
        """Type text; `input text` reads `%s` as a space, and the shell sees one quoted word."""
        if text.startswith("-"):
            raise AdbCommandFailed(
                "input text with a leading '-' is not supported: the phone's input tool may "
                "read it as an option and quoting cannot prevent that; rephrase the text",
                {"serial": serial, "operation": "input_text"},
            )
        await self._shell(serial, "input", "text", shlex.quote(text.replace(" ", "%s")))

    async def press_back(self, serial: AdbSerial) -> None:
        """Send the BACK key event."""
        await self._shell(serial, "input", "keyevent", "KEYCODE_BACK")

    async def logcat(self, serial: AdbSerial, since: datetime | None) -> str:
        """Return a logcat dump, from `since` (converted to UTC) if given.

        The whole log buffer is read, so this is the one command allowed past the runner's
        default output limit: the buffer is legitimately larger than it and grows with use.
        Callers bound what they keep (`diagnostics.logcat` takes `max_bytes`), which is the
        right place to truncate, because a half-read log still parses while a failed
        command loses the evidence entirely.
        """
        args = ["-d"]
        if since is not None:
            if since.utcoffset() is None:
                raise AdbCommandFailed("logcat `since` must be timezone-aware", {"serial": serial})
            args += ["-T", since.astimezone(UTC).strftime(_LOGCAT_TIME_FORMAT)]
        command = AdbCommand(
            AdbOperation.LOGCAT,
            tuple(args),
            serial,
            timeout_seconds=_SLOW_SECONDS,
            max_stdout_bytes=_LOGCAT_MAX_BYTES,
        )
        return (await self._runner.run(command)).decode(errors="replace")


def _package(package_id: str) -> str:
    return shlex.quote(_PACKAGE_ID.validate_python(package_id))


def _require_non_negative(serial: AdbSerial, *values: int) -> None:
    if any(value < 0 for value in values):
        raise AdbCommandFailed(
            f"input coordinates and durations must be non-negative, got {values}",
            {"serial": serial},
        )
