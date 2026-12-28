"""Pure conversions from simulator tool output to the text forms adb produces.

The rest of the farm parses `devices -l`, `getprop`, uiautomator XML and threadtime logs.
Producing those here keeps discovery, selectors, evidence and the tools platform-blind.
Tool output models ignore unknown keys: Apple and AXe add fields between releases.
"""

from __future__ import annotations

import html
import re
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, TypeAdapter, ValidationError

from devicefarm.adb.parsers import sanitize_text
from devicefarm.contracts.errors import AdbParseError

_IOS_RUNTIME: Final = re.compile(r"\.SimRuntime\.iOS-(\d+)(?:-\d+)*$")
_DEVICE_TYPE_PREFIX: Final = "com.apple.CoreSimulator.SimDeviceType."
_APP_JOB: Final = re.compile(r"^(\d+)\t\S+\tUIKitApplication:([A-Za-z0-9._\-]+)\[")
_MAX_TEXT_CHARS: Final = 300
# THREADTIME in diagnostics/logcat.py ends the tag at the first colon and caps it at 64.
_MAX_TAG_CHARS: Final = 64
_LOG_LEVELS: Final = {"Default": "I", "Info": "I", "Debug": "D", "Error": "E", "Fault": "F"}
_LOG_TIME_FORMAT: Final = "%Y-%m-%d %H:%M:%S.%f%z"
_CLICKABLE_TYPES: Final = frozenset(
    {
        "Button",
        "Cell",
        "CheckBox",
        "Link",
        "MenuItem",
        "PopUpButton",
        "RadioButton",
        "SecureTextField",
        "Slider",
        "Switch",
        "Tab",
        "TabBarButton",
        "TextField",
        "Toggle",
    }
)
# Body text size of each Dynamic Type category over the 17 pt default (Apple Human Interface
# Guidelines, Typography). The largest is really 3.12; it is held at 3.0 because the display
# journal refuses anything larger, and `content_size_for` still maps 3.0 back to it.
CONTENT_SIZE_SCALES: Final = {
    "extra-small": 0.82,
    "small": 0.88,
    "medium": 0.94,
    "large": 1.0,
    "extra-large": 1.12,
    "extra-extra-large": 1.24,
    "extra-extra-extra-large": 1.35,
    "accessibility-medium": 1.65,
    "accessibility-large": 1.94,
    "accessibility-extra-large": 2.35,
    "accessibility-extra-extra-large": 2.76,
    "accessibility-extra-extra-extra-large": 3.0,
}


class _ToolOutput(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")


class _SimctlDevice(_ToolOutput):
    udid: str
    state: str
    device_type: str = Field(alias="deviceTypeIdentifier")


class _SimctlList(_ToolOutput):
    devices: dict[str, list[_SimctlDevice]]


class Simulator(_ToolOutput):
    """A booted iOS simulator; `ios_major` fills the registry's `api_level`."""

    udid: str
    model: str
    ios_major: int


class _Frame(_ToolOutput):
    x: FiniteFloat
    y: FiniteFloat
    width: FiniteFloat
    height: FiniteFloat


class AxElement(_ToolOutput):
    """One node of `axe describe-ui`; frames are in points."""

    type: str | None = None
    pid: int | None = None
    frame: _Frame
    identifier: str | None = Field(default=None, alias="AXUniqueId")
    label: str | None = Field(default=None, alias="AXLabel")
    value: str | int | float | None = Field(default=None, alias="AXValue")
    enabled: bool | None = None
    children: list[AxElement] | None = None


class _LogEntry(_ToolOutput):
    kind: str | None = Field(default=None, alias="eventType")
    level: str | None = Field(default=None, alias="messageType")
    timestamp: str = ""
    message: str | None = Field(default=None, alias="eventMessage")
    process_id: int = Field(default=0, alias="processID")
    thread_id: int = Field(default=0, alias="threadID")
    sender_path: str | None = Field(default=None, alias="senderImagePath")
    process_path: str | None = Field(default=None, alias="processImagePath")


_AX_ROOTS: Final = TypeAdapter(list[AxElement])


def parse_booted(text: str) -> list[Simulator]:
    """Read `simctl list devices booted --json`, keeping booted iOS simulators only.

    Raises:
        AdbParseError: The output is not the expected JSON.
    """
    try:
        listing = _SimctlList.model_validate_json(text)
    except ValidationError as err:
        raise AdbParseError("simctl list printed JSON the farm does not understand") from err
    found: list[Simulator] = []
    for runtime, devices in listing.devices.items():
        version = _IOS_RUNTIME.search(runtime)
        if version is None:
            continue
        found.extend(
            Simulator(
                udid=device.udid,
                model=device.device_type.removeprefix(_DEVICE_TYPE_PREFIX).replace("-", " "),
                ios_major=int(version[1]),
            )
            for device in devices
            if device.state == "Booted"
        )
    return found


def render_devices_l(simulators: Iterable[Simulator]) -> str:
    """Render the listing in the `adb devices -l` form."""
    lines = [
        f"{sim.udid} device product:ios_simulator model:{sim.model.replace(' ', '_')}"
        for sim in simulators
    ]
    return "\n".join(["List of devices attached", *lines, ""])


def render_getprop(simulator: Simulator, abi: str) -> str:
    """Render the identity properties the registry reads, in the `getprop` form."""
    props = {
        "ro.serialno": simulator.udid,
        "ro.product.model": simulator.model,
        "ro.product.manufacturer": "Apple",
        "ro.build.version.sdk": str(simulator.ios_major),
        "ro.product.cpu.abi": abi,
    }
    return "".join(f"[{key}]: [{value}]\n" for key, value in props.items())


def parse_scale(text: str) -> float:
    """Pixels per point from `SIMULATOR_MAINSCREEN_SCALE`."""
    try:
        scale = float(text)
    except ValueError as err:
        raise AdbParseError(f"screen scale is {sanitize_text(text, 40)!r}, not a number") from err
    if not 1 <= scale <= 4:  # noqa: PLR2004  # iOS ships @1x to @3x
        raise AdbParseError(f"screen scale {scale} is outside 1-4")
    return scale


def content_size_for(scale: float) -> str:
    """Return the Dynamic Type category closest to a font scale."""
    return min(CONTENT_SIZE_SCALES, key=lambda name: abs(CONTENT_SIZE_SCALES[name] - scale))


def foreground_bundles(launchctl_list: str) -> dict[int, str]:
    """Map pid to bundle ID for the running apps in `launchctl list`."""
    matches = (_APP_JOB.match(line) for line in launchctl_list.splitlines())
    return {int(match[1]): match[2] for match in matches if match is not None}


def render_ui_xml(axe_json: str, bundles: dict[int, str], scale: float) -> str:
    """Render `axe describe-ui` as uiautomator XML in physical pixels.

    `text` is what the element shows (its value, else its label) and `content-desc` is the
    label when a value hides it, so one selector vocabulary covers both platforms.

    Raises:
        AdbParseError: Not the expected JSON, or not exactly one app on screen.
    """
    try:
        roots = _AX_ROOTS.validate_json(axe_json)
    except ValidationError as err:
        raise AdbParseError("axe describe-ui printed JSON the farm does not understand") from err
    if len(roots) != 1:
        raise AdbParseError(
            f"expected one app on screen, axe reported {len(roots)}; leave split view and retry"
        )
    root = roots[0]
    package = "" if root.pid is None else bundles.get(root.pid, "")
    return f"<hierarchy>{_node(root, package, scale)}</hierarchy>"


def _node(element: AxElement, package: str, scale: float) -> str:
    value = "" if element.value is None else str(element.value)
    label = element.label or ""
    attributes = {
        "class": element.type or "Unknown",
        "package": package,
        "resource-id": element.identifier or "",
        "text": value or label,
        "content-desc": label if value else "",
        "bounds": _bounds(element.frame, scale),
        "clickable": "true" if element.type in _CLICKABLE_TYPES else "false",
        "enabled": "false" if element.enabled is False else "true",
    }
    rendered = " ".join(
        f'{key}="{html.escape(sanitize_text(text, _MAX_TEXT_CHARS))}"'
        for key, text in attributes.items()
    )
    children = "".join(_node(child, package, scale) for child in element.children or [])
    return f"<node {rendered}>{children}</node>"


def _bounds(frame: _Frame, scale: float) -> str:
    left, top = round(frame.x * scale), round(frame.y * scale)
    right = round((frame.x + frame.width) * scale)
    bottom = round((frame.y + frame.height) * scale)
    return f"[{left},{top}][{right},{bottom}]"


def render_threadtime(ndjson: str) -> str:
    """Render `log show --style ndjson` in logcat's threadtime form, in UTC.

    The tag is the image that logged the line, so an app's own lines carry its executable
    name. Every line of a multi-line message gets the full prefix: a message cannot forge a
    record of another process.

    Records are split on newlines only: JSON strings may carry U+2028 unescaped.

    Raises:
        AdbParseError: A line is not a log record.
    """
    return "".join(line for raw in ndjson.split("\n") if raw for line in _log_lines(raw))


def _log_lines(raw: str) -> list[str]:
    try:
        entry = _LogEntry.model_validate_json(raw)
        if entry.kind != "logEvent":
            return []
        at = datetime.strptime(entry.timestamp, _LOG_TIME_FORMAT).astimezone(UTC)
    except ValueError as err:
        raise AdbParseError("log show printed a line the farm does not understand") from err
    image = PurePosixPath(entry.sender_path or entry.process_path or "unknown").name
    tag = sanitize_text(image.replace(":", "_"), _MAX_TAG_CHARS)
    level = _LOG_LEVELS.get(entry.level or "", "I")
    stamp = f"{at:%m-%d %H:%M:%S}.{at.microsecond // 1000:03d}"
    prefix = f"{stamp} {entry.process_id} {entry.thread_id} {level} {tag}: "
    message = entry.message or ""
    return [f"{prefix}{sanitize_text(line, len(line))}\n" for line in message.splitlines()]
