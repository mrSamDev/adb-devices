"""Observe and act on a leased phone, checking every input before it reaches adb.

Inputs that come from an agent (coordinates, text, selectors) are validated here; the
`AdbClient` then escapes them for the phone's shell. Element bounds come from the screen
and are treated the same way: a tap target must still be on the screen.
"""

from __future__ import annotations

import asyncio
from typing import ClassVar, Final

from pydantic import BaseModel, ConfigDict

from devicefarm.automation.compact import compact_hierarchy
from devicefarm.automation.selectors import Selector, resolve_node
from devicefarm.contracts.errors import DeviceFarmError
from devicefarm.contracts.ids import AdbSerial
from devicefarm.contracts.models import DisplaySize, UiNode
from devicefarm.contracts.protocols import AdbClient, AppAdapter, Inspector
from devicefarm.diagnostics.screenshots import crop_screenshot

MAX_TEXT_CHARS: Final = 200
MIN_SWIPE_MS: Final = 1
MAX_SWIPE_MS: Final = 10_000
_PRINTABLE_ASCII: Final = range(0x20, 0x7F)


class PointOutsideScreenError(DeviceFarmError):
    """A tap or swipe point is not on the screen."""

    code: ClassVar[str] = "point_outside_screen"


class InvalidSwipeError(DeviceFarmError):
    """The swipe duration is outside the allowed range."""

    code: ClassVar[str] = "invalid_swipe"


class InvalidTextError(DeviceFarmError):
    """The text cannot be typed through `input text`."""

    code: ClassVar[str] = "invalid_text"


class Point(BaseModel):
    """Physical pixel coordinates."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    x: int
    y: int


class UiAutomation:
    """Per-phone UI operations; the caller owns the lease and the session check."""

    def __init__(self, adb: AdbClient, inspector: Inspector, adapter: AppAdapter) -> None:
        self._adb = adb
        self._inspector = inspector
        self._adapter = adapter

    async def hierarchy_json(self, serial: AdbSerial, max_nodes: int) -> str:
        """Return the current screen as compact JSON (see `compact_hierarchy`)."""
        hierarchy = await self._inspector.inspect(serial)
        return compact_hierarchy(hierarchy, self._adapter, max_nodes)

    async def tap(self, serial: AdbSerial, target: Selector | Point) -> None:
        """Tap a point, or the centre of the one element `target` selects."""
        point = target if isinstance(target, Point) else await self._centre_of(serial, target)
        await self._require_on_screen(serial, point)
        await self._adb.tap(serial, point.x, point.y)

    async def swipe(self, serial: AdbSerial, start: Point, end: Point, duration_ms: int) -> None:
        """Swipe between two points that are both on the screen."""
        if not MIN_SWIPE_MS <= duration_ms <= MAX_SWIPE_MS:
            raise InvalidSwipeError(
                f"swipe duration must be {MIN_SWIPE_MS}-{MAX_SWIPE_MS} ms, got {duration_ms}",
                {"serial": serial, "duration_ms": duration_ms},
            )
        await self._require_on_screen(serial, start, end)
        await self._adb.swipe(serial, (start.x, start.y), (end.x, end.y), duration_ms)

    async def input_text(self, serial: AdbSerial, text: str) -> None:
        """Type printable ASCII text.

        `input text` cannot type other characters, and reads `%s` as a space, so text
        containing `%` is refused rather than typed as something else.
        """
        _require_typeable(serial, text)
        await self._adb.input_text(serial, text)

    async def press_back(self, serial: AdbSerial) -> None:
        """Send the BACK key."""
        await self._adb.press_back(serial)

    async def screenshot(self, serial: AdbSerial, element: Selector | None) -> bytes:
        """Return a PNG of the screen, or of the one element `element` selects."""
        if element is None:
            return await self._adb.screencap(serial)
        node = await self._resolve(serial, element)
        screen = await self._adb.screencap(serial)
        return await asyncio.to_thread(crop_screenshot, screen, node.bounds)

    async def _resolve(self, serial: AdbSerial, selector: Selector) -> UiNode:
        hierarchy = await self._inspector.inspect(serial)
        return resolve_node(hierarchy.root, selector, self._adapter)

    async def _centre_of(self, serial: AdbSerial, selector: Selector) -> Point:
        bounds = (await self._resolve(serial, selector)).bounds
        return Point(x=(bounds.left + bounds.right) // 2, y=(bounds.top + bounds.bottom) // 2)

    async def _require_on_screen(self, serial: AdbSerial, *points: Point) -> None:
        settings = await self._adb.display_settings(serial)
        size: DisplaySize = settings.override_size or settings.physical_size
        for point in points:
            if not (0 <= point.x < size.width and 0 <= point.y < size.height):
                raise PointOutsideScreenError(
                    f"point ({point.x},{point.y}) is outside the {size.width}x{size.height} "
                    "screen; read the hierarchy again for current coordinates",
                    {"serial": serial, "width": size.width, "height": size.height},
                )


def _require_typeable(serial: AdbSerial, text: str) -> None:
    if not text:
        reason = "is empty"
    elif text.startswith("-"):
        reason = "starts with '-', which the phone's input tool may read as an option"
    elif len(text) > MAX_TEXT_CHARS:
        reason = f"is longer than {MAX_TEXT_CHARS} characters"
    elif any(ord(char) not in _PRINTABLE_ASCII for char in text):
        reason = "has characters other than printable ASCII"
    elif "%" in text:
        reason = "contains '%', which `input text` treats specially"
    else:
        return
    raise InvalidTextError(
        f"text cannot be typed: it {reason}", {"serial": serial, "length": len(text)}
    )
