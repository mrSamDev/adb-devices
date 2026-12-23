"""`ForegroundProbe` read from the package of the window `uiautomator dump` captures."""

from __future__ import annotations

from defusedxml import DefusedXmlException
from defusedxml.ElementTree import ParseError, fromstring

from devicefarm.automation.hierarchy import MAX_XML_CHARS, UiParseError
from devicefarm.contracts.ids import AdbSerial
from devicefarm.contracts.protocols import AdbClient


def foreground_package_of(xml: str) -> str | None:
    """Return the package of the dump's top-level window, or `None` if it names none.

    `uiautomator dump` captures the active window, so a lock screen, the notification shade
    or the launcher reports its own package (`com.android.systemui`, the launcher's), never
    the app underneath.

    Raises:
        UiParseError: Too large, has a DTD, is not well-formed, or has no `<node>` window.
    """
    if len(xml) > MAX_XML_CHARS:
        raise UiParseError(f"UI dump has {len(xml)} characters, over the limit of {MAX_XML_CHARS}")
    try:
        hierarchy = fromstring(xml)
    except (ParseError, DefusedXmlException) as err:
        raise UiParseError(f"UI dump is not acceptable XML: {type(err).__name__}") from err
    window = next((child for child in hierarchy if child.tag == "node"), None)
    if window is None:
        raise UiParseError("UI dump has no window node")
    return window.get("package") or None


class UiAutomatorForeground:
    """Satisfies `mcp.services.ForegroundProbe` through the injected `AdbClient`."""

    def __init__(self, adb: AdbClient) -> None:
        self._adb = adb

    async def foreground_package(self, serial: AdbSerial) -> str | None:
        """Return the foreground package, or `None` when the window names none."""
        return foreground_package_of(await self._adb.dump_ui(serial))
