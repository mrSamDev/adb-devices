"""In-memory AdbClient that replays recorded command output per phone."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from devicefarm.contracts.errors import AdbCommandFailed
from devicefarm.contracts.ids import AdbSerial


@dataclass(slots=True)
class FakePhone:
    """Recorded output of one phone, plus the state the fake's commands mutate."""

    getprop: str
    wm_size: str
    wm_density: str
    ui_dump: str
    screencap: bytes
    logcat: str
    online: bool = True
    font_scale: str = "1.0"
    density_override: int | None = None
    installed_packages: set[str] = field(default_factory=set)
    cleared_packages: list[str] = field(default_factory=list)
    running_packages: set[str] = field(default_factory=set)
    opened_uris: list[str] = field(default_factory=list)
    taps: list[tuple[int, int]] = field(default_factory=list)
    swipes: list[tuple[tuple[int, int], tuple[int, int], int]] = field(default_factory=list)
    typed_text: list[str] = field(default_factory=list)
    back_presses: int = 0


class FakeAdbClient:
    """AdbClient over FakePhones keyed by adb serial.

    Args:
        devices_l: Recorded `adb devices -l` output returned verbatim.
        phones: Phones reachable by serial; an `online=False` phone fails every command.
        apk_packages: Package each installable APK contains, standing in for the APK itself.
    """

    def __init__(
        self,
        devices_l: str,
        phones: Mapping[AdbSerial, FakePhone],
        apk_packages: Mapping[Path, str],
    ) -> None:
        self._devices_l = devices_l
        self.phones = dict(phones)
        self._apk_packages = dict(apk_packages)

    def _phone(self, serial: AdbSerial, operation: str) -> FakePhone:
        phone = self.phones.get(serial)
        if phone is None or not phone.online:
            raise AdbCommandFailed(
                f"device {serial} not found or offline",
                {"serial": serial, "operation": operation},
            )
        return phone

    def _installed(self, serial: AdbSerial, package_id: str, operation: str) -> FakePhone:
        phone = self._phone(serial, operation)
        if package_id not in phone.installed_packages:
            raise AdbCommandFailed(
                f"package {package_id} is not installed on {serial}",
                {"serial": serial, "operation": operation, "package_id": package_id},
            )
        return phone

    async def devices_l(self) -> str:
        return self._devices_l

    async def connect(self, address: str) -> None:
        phone = self.phones.get(AdbSerial(address))
        if phone is None:
            raise AdbCommandFailed(f"cannot connect to {address}", {"address": address})
        phone.online = True

    async def getprop(self, serial: AdbSerial) -> str:
        return self._phone(serial, "getprop").getprop

    async def wm_size(self, serial: AdbSerial) -> str:
        return self._phone(serial, "wm_size").wm_size

    async def wm_density(self, serial: AdbSerial) -> str:
        phone = self._phone(serial, "wm_density")
        if phone.density_override is None:
            return phone.wm_density
        return f"{phone.wm_density}Override density: {phone.density_override}\n"

    async def font_scale(self, serial: AdbSerial) -> str:
        return self._phone(serial, "font_scale").font_scale

    async def set_density(self, serial: AdbSerial, dpi: int | None) -> None:
        self._phone(serial, "set_density").density_override = dpi

    async def set_font_scale(self, serial: AdbSerial, scale: float) -> None:
        self._phone(serial, "set_font_scale").font_scale = str(scale)

    async def install(self, serial: AdbSerial, apk: Path) -> None:
        phone = self._phone(serial, "install")
        package_id = self._apk_packages.get(apk)
        if package_id is None:
            raise AdbCommandFailed(
                f"install of {apk} failed: not a known APK",
                {"serial": serial, "operation": "install", "apk": str(apk)},
            )
        phone.installed_packages.add(package_id)

    async def uninstall(self, serial: AdbSerial, package_id: str) -> None:
        phone = self._installed(serial, package_id, "uninstall")
        phone.installed_packages.discard(package_id)
        phone.running_packages.discard(package_id)

    async def clear_data(self, serial: AdbSerial, package_id: str) -> None:
        phone = self._installed(serial, package_id, "clear_data")
        phone.cleared_packages.append(package_id)
        phone.running_packages.discard(package_id)

    async def launch(self, serial: AdbSerial, package_id: str) -> None:
        self._installed(serial, package_id, "launch").running_packages.add(package_id)

    async def force_stop(self, serial: AdbSerial, package_id: str) -> None:
        self._phone(serial, "force_stop").running_packages.discard(package_id)

    async def open_uri(self, serial: AdbSerial, uri: str, package_id: str) -> None:
        phone = self._installed(serial, package_id, "open_uri")
        phone.opened_uris.append(uri)
        phone.running_packages.add(package_id)

    async def screencap(self, serial: AdbSerial) -> bytes:
        return self._phone(serial, "screencap").screencap

    async def dump_ui(self, serial: AdbSerial) -> str:
        return self._phone(serial, "dump_ui").ui_dump

    async def tap(self, serial: AdbSerial, x: int, y: int) -> None:
        self._phone(serial, "tap").taps.append((x, y))

    async def swipe(
        self, serial: AdbSerial, start: tuple[int, int], end: tuple[int, int], duration_ms: int
    ) -> None:
        self._phone(serial, "swipe").swipes.append((start, end, duration_ms))

    async def input_text(self, serial: AdbSerial, text: str) -> None:
        self._phone(serial, "input_text").typed_text.append(text)

    async def press_back(self, serial: AdbSerial) -> None:
        self._phone(serial, "press_back").back_presses += 1

    async def logcat(self, serial: AdbSerial, since: datetime | None) -> str:
        """Return the recorded log; `since` is ignored because the fixture is one window."""
        return self._phone(serial, "logcat").logcat
