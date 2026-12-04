"""`Inspector` backed by `uiautomator dump`, the native-Android view of the screen."""

from __future__ import annotations

from devicefarm.automation.hierarchy import parse_ui_xml
from devicefarm.contracts.ids import AdbSerial
from devicefarm.contracts.models import UiHierarchy
from devicefarm.contracts.protocols import AdbClient, Clock


class UiAutomatorInspector:
    """Captures the hierarchy through the injected `AdbClient`; satisfies `Inspector`."""

    def __init__(self, adb: AdbClient, clock: Clock) -> None:
        self._adb = adb
        self._clock = clock

    @property
    def name(self) -> str:
        """Name used in `devicefarm.yaml` `inspectors`."""
        return "uiautomator"

    async def inspect(self, serial: AdbSerial) -> UiHierarchy:
        """Dump and parse the current screen."""
        xml = await self._adb.dump_ui(serial)
        return parse_ui_xml(xml, self._clock.now())
