"""In-memory AdbClient that replays recorded command output per phone."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from pydantic import SecretStr, TypeAdapter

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

_PACKAGE_ID: TypeAdapter[str] = TypeAdapter(PackageId)
_APP_URI: TypeAdapter[str] = TypeAdapter(AppUri)


def _serial_of(address: AdbAddress) -> AdbSerial:
    return AdbSerial(f"{address.host}:{address.port}")


@dataclass(slots=True)
class FakePhone:
    """Recorded output of one phone, plus the state the fake's commands mutate."""

    getprop: str
    ui_dump: str
    screencap: bytes
    logcat: str
    display: DisplaySettings
    battery: BatteryStatus
    online: bool = True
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
        mdns_services: Services `mdns_services` reports.
        pairing_codes: Code each pairing endpoint accepts.
    """

    def __init__(
        self,
        devices_l: str,
        phones: Mapping[AdbSerial, FakePhone],
        apk_packages: Mapping[Path, str],
        mdns_services: Sequence[MdnsService] = (),
        pairing_codes: Mapping[AdbAddress, str] | None = None,
    ) -> None:
        self._devices_l = devices_l
        self.phones = dict(phones)
        self._apk_packages = dict(apk_packages)
        self._mdns_services = list(mdns_services)
        self._pairing_codes = dict(pairing_codes or {})
        self.paired: set[AdbAddress] = set()

    def _phone(self, serial: AdbSerial, operation: str) -> FakePhone:
        phone = self.phones.get(serial)
        if phone is None or not phone.online:
            raise AdbCommandFailed(
                f"device {serial} not found or offline",
                {"serial": serial, "operation": operation},
            )
        return phone

    def _installed(self, serial: AdbSerial, package_id: str, operation: str) -> FakePhone:
        _PACKAGE_ID.validate_python(package_id)
        phone = self._phone(serial, operation)
        if package_id not in phone.installed_packages:
            raise AdbCommandFailed(
                f"package {package_id} is not installed on {serial}",
                {"serial": serial, "operation": operation, "package_id": package_id},
            )
        return phone

    async def devices_l(self) -> str:
        return self._devices_l

    async def mdns_services(self) -> list[MdnsService]:
        return list(self._mdns_services)

    async def pair(self, address: AdbAddress, pairing_code: SecretStr) -> None:
        if self._pairing_codes.get(address) != pairing_code.get_secret_value():
            raise AdbCommandFailed(
                f"pairing with {_serial_of(address)} failed",
                {"address": _serial_of(address), "operation": "pair"},
            )
        self.paired.add(address)

    async def connect(self, address: AdbAddress) -> None:
        phone = self.phones.get(_serial_of(address))
        if phone is None:
            raise AdbCommandFailed(
                f"cannot connect to {_serial_of(address)}",
                {"address": _serial_of(address), "operation": "connect"},
            )
        phone.online = True

    async def disconnect(self, address: AdbAddress) -> None:
        self._phone(_serial_of(address), "disconnect").online = False

    async def getprop(self, serial: AdbSerial) -> str:
        return self._phone(serial, "getprop").getprop

    async def battery_status(self, serial: AdbSerial) -> BatteryStatus:
        return self._phone(serial, "battery_status").battery

    async def display_settings(self, serial: AdbSerial) -> DisplaySettings:
        return self._phone(serial, "display_settings").display

    async def set_display_size(self, serial: AdbSerial, size: DisplaySize | None) -> None:
        phone = self._phone(serial, "set_display_size")
        phone.display = phone.display.model_copy(update={"override_size": size})

    async def set_density(self, serial: AdbSerial, dpi: int | None) -> None:
        phone = self._phone(serial, "set_density")
        phone.display = phone.display.model_copy(update={"override_density": dpi})

    async def set_font_scale(self, serial: AdbSerial, scale: float) -> None:
        phone = self._phone(serial, "set_font_scale")
        phone.display = phone.display.model_copy(update={"font_scale": scale})

    async def install(self, serial: AdbSerial, apk: Path) -> None:
        phone = self._phone(serial, "install")
        package_id = self._apk_packages.get(apk)
        if package_id is None:
            raise AdbCommandFailed(
                f"install of {apk} failed: not a known APK",
                {"serial": serial, "operation": "install", "apk": str(apk)},
            )
        phone.installed_packages.add(package_id)

    async def uninstall(self, serial: AdbSerial, package_id: PackageId) -> None:
        phone = self._installed(serial, package_id, "uninstall")
        phone.installed_packages.discard(package_id)
        phone.running_packages.discard(package_id)

    async def clear_data(self, serial: AdbSerial, package_id: PackageId) -> None:
        phone = self._installed(serial, package_id, "clear_data")
        phone.cleared_packages.append(package_id)
        phone.running_packages.discard(package_id)

    async def launch(self, serial: AdbSerial, package_id: PackageId) -> None:
        self._installed(serial, package_id, "launch").running_packages.add(package_id)

    async def force_stop(self, serial: AdbSerial, package_id: PackageId) -> None:
        _PACKAGE_ID.validate_python(package_id)
        self._phone(serial, "force_stop").running_packages.discard(package_id)

    async def open_uri(self, serial: AdbSerial, uri: AppUri, package_id: PackageId) -> None:
        _APP_URI.validate_python(uri)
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
