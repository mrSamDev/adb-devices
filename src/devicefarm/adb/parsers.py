"""Pure parsers for adb output. Each raises `AdbParseError` instead of guessing.

Tested on recordings in `tests/fixtures/adb/`; no function here starts a process.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

from devicefarm.contracts.errors import DeviceFarmError
from devicefarm.contracts.ids import AdbSerial
from devicefarm.contracts.models import BatteryStatus, DeviceInfo, DisplaySettings, DisplaySize
from devicefarm.contracts.states import AdbConnectionState

_DEVICES_HEADER: Final = "List of devices attached"
# A leading letter or digit keeps a serial from being read as an adb flag; the rest covers
# USB serials, ip:port and mDNS names (`adb-XXXX._adb-tls-connect._tcp`).
ADB_SERIAL: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\-]{0,127}$")
_ECHO_CHARS: Final = 40
_REJECTED_CHARS: Final = 80
_PROP_LINE: Final = re.compile(r"^\[([^\]]+)\]: \[(.*)\]$")
_SIZE: Final = re.compile(r"^(Physical|Override) size: (\d+)x(\d+)$", re.MULTILINE)
_DENSITY: Final = re.compile(r"^(Physical|Override) density: (\d+)$", re.MULTILINE)
_BATTERY_FIELD: Final = re.compile(r"^\s*(level|status|temperature): (-?\d+)\s*$", re.MULTILINE)
# android.os.BatteryManager.BATTERY_STATUS_CHARGING
_STATUS_CHARGING: Final = 2
_MAX_FIELD_CHARS: Final = 64
_MAX_SERIAL_CHARS: Final = 64
_HIERARCHY_END: Final = "</hierarchy>"


class AdbParseError(DeviceFarmError):
    """adb printed output the parser does not understand."""

    code = "adb_parse_error"


@dataclass(frozen=True, slots=True)
class DeviceIdentity:
    """What the registry stores about a phone, read from `getprop`."""

    hardware_serial: str
    model: str
    manufacturer: str
    api_level: int
    abi: str


@dataclass(frozen=True, slots=True)
class DeviceListing:
    """Parsed `adb devices -l`.

    `rejected` holds sanitized, capped text of lines that could not be parsed (unsupported
    state, serial that is not a plain identifier, malformed transport_id), so one bad
    entry cannot block discovery for the other phones.
    """

    devices: tuple[DeviceInfo, ...]
    rejected: tuple[str, ...]


def _lines(text: str) -> list[str]:
    """Split on newline only.

    `splitlines` also breaks on VT, FF, FS, NEL and U+2028, which would let a phone-supplied
    value forge a second entry.
    """
    return [line.removesuffix("\r") for line in text.split("\n")]


def parse_devices_l(text: str) -> DeviceListing:
    """Parse `adb devices -l`, skipping and reporting lines it cannot classify.

    Raises:
        AdbParseError: The header is missing, so the output is not a device listing at all.
    """
    lines = [line for line in _lines(text) if line.strip() and not line.startswith("* ")]
    if not lines or lines[0].strip() != _DEVICES_HEADER:
        raise AdbParseError("adb devices -l output has no 'List of devices attached' header")
    devices: list[DeviceInfo] = []
    rejected: list[str] = []
    for line in lines[1:]:
        try:
            devices.append(_parse_device_line(line))
        except AdbParseError:
            rejected.append(sanitize_text(line.strip(), _REJECTED_CHARS))
    return DeviceListing(tuple(devices), tuple(rejected))


def _parse_device_line(line: str) -> DeviceInfo:
    serial, _, rest = line.strip().partition(" ")
    if not ADB_SERIAL.fullmatch(serial):
        raise AdbParseError(
            f"adb listed a device whose serial {sanitize_text(serial, _ECHO_CHARS)!r} is not a "
            "plain identifier; unplug it, since one such device blocks discovery for all"
        )
    state_text, _, attributes = rest.strip().partition(" ")
    try:
        state = AdbConnectionState(state_text)
    except ValueError as err:
        shown = sanitize_text(state_text, _ECHO_CHARS)
        raise AdbParseError(
            f"device {serial} has unsupported adb state {shown!r}; "
            "fix its USB permissions or authorization, then retry",
            {"serial": serial},
        ) from err
    fields = dict(token.split(":", 1) for token in attributes.split() if ":" in token)
    transport = fields.get("transport_id")
    if transport is not None and not transport.isdecimal():
        raise AdbParseError(
            f"device {serial} has malformed transport_id {sanitize_text(transport, _ECHO_CHARS)!r}"
        )
    return DeviceInfo(
        serial=AdbSerial(serial),
        state=state,
        product=fields.get("product"),
        model=fields.get("model"),
        device=fields.get("device"),
        usb=fields.get("usb"),
        transport_id=int(transport) if transport is not None else None,
    )


def parse_getprop(text: str) -> dict[str, str]:
    """Parse `getprop`.

    Lines that are not `[key]: [value]` continue a multi-line value and are skipped, so
    absent keys surface in `parse_identity`.
    """
    props: dict[str, str] = {}
    for line in _lines(text):
        match = _PROP_LINE.match(line)
        if match is not None:
            props[match[1]] = match[2]
    return props


def parse_identity(props: dict[str, str]) -> DeviceIdentity:
    """Pick the registry fields out of parsed properties.

    Raises:
        AdbParseError: A required property is missing or the API level is not a number.
    """
    values = {
        key: _required(props, key)
        for key in (
            "ro.serialno",
            "ro.product.model",
            "ro.product.manufacturer",
            "ro.build.version.sdk",
            "ro.product.cpu.abi",
        )
    }
    serial = values["ro.serialno"]
    if sanitize_text(serial, _MAX_SERIAL_CHARS) != serial:
        raise AdbParseError(
            f"ro.serialno is longer than {_MAX_SERIAL_CHARS} characters or has control "
            "characters; refusing to register a phone whose identity would have to be altered"
        )
    sdk = values["ro.build.version.sdk"]
    if not sdk.isdecimal():
        raise AdbParseError(
            f"ro.build.version.sdk is {sanitize_text(sdk, _ECHO_CHARS)!r}, expected a number"
        )
    return DeviceIdentity(
        hardware_serial=serial,
        model=sanitize_text(values["ro.product.model"], _MAX_FIELD_CHARS),
        manufacturer=sanitize_text(values["ro.product.manufacturer"], _MAX_FIELD_CHARS),
        api_level=int(sdk),
        abi=sanitize_text(values["ro.product.cpu.abi"], _MAX_FIELD_CHARS),
    )


def sanitize_text(text: str, limit: int) -> str:
    """Make phone- or adb-supplied text safe to show to an agent.

    Whitespace controls become spaces, other non-printable characters are dropped, and
    the result is cut to `limit` characters. Phone text is untrusted data, never
    instructions; this only limits what it can smuggle through formatting.
    """
    cleaned = "".join(c if c.isprintable() else " " if c.isspace() else "" for c in text)
    return cleaned[:limit]


def _required(props: dict[str, str], key: str) -> str:
    value = props.get(key)
    if not value:
        raise AdbParseError(f"getprop output has no {key}; the phone may still be booting")
    return value


def parse_battery(text: str) -> BatteryStatus:
    """Parse `dumpsys battery`; temperature is reported in tenths of a degree Celsius."""
    fields = {m[1]: int(m[2]) for m in _BATTERY_FIELD.finditer(text)}
    if "level" not in fields or "status" not in fields:
        raise AdbParseError("dumpsys battery output has no level or status line")
    temperature = fields.get("temperature")
    return BatteryStatus(
        level_percent=fields["level"],
        charging=fields["status"] == _STATUS_CHARGING,
        temperature_c=temperature / 10 if temperature is not None else None,
    )


def parse_display_settings(size_text: str, density_text: str, font_scale: float) -> DisplaySettings:
    """Combine `wm size`, `wm density` and the font scale into one record."""
    sizes = {
        m[1]: DisplaySize(width=int(m[2]), height=int(m[3])) for m in _SIZE.finditer(size_text)
    }
    densities = {m[1]: int(m[2]) for m in _DENSITY.finditer(density_text)}
    if "Physical" not in sizes or "Physical" not in densities:
        raise AdbParseError("wm size/density output has no 'Physical' line")
    return DisplaySettings(
        physical_size=sizes["Physical"],
        override_size=sizes.get("Override"),
        physical_density=densities["Physical"],
        override_density=densities.get("Override"),
        font_scale=font_scale,
    )


def parse_font_scale(text: str) -> float:
    """Parse `settings get system font_scale`; `null` means unset, which Android treats as 1.0."""
    value = text.strip()
    if value == "null":
        return 1.0
    try:
        return float(value)
    except ValueError as err:
        raise AdbParseError(
            f"font_scale is {sanitize_text(value, _ECHO_CHARS)!r}, expected a number or 'null'"
        ) from err


def extract_ui_xml(text: str) -> str:
    """Return the XML of a `uiautomator dump` printed to stdout, without its status line.

    Raises:
        AdbParseError: There is no closing `</hierarchy>`; uiautomator prints an error
            instead when the screen has no accessible root.
    """
    end = text.find(_HIERARCHY_END)
    if end == -1:
        raise AdbParseError("uiautomator dump has no <hierarchy> element; the screen may be locked")
    return text[: end + len(_HIERARCHY_END)]
