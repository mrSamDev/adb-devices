"""Inspector that returns a fixed hierarchy per serial, stamped by the injected Clock."""

from __future__ import annotations

from collections.abc import Mapping

from devicefarm.contracts.errors import AdbCommandFailed
from devicefarm.contracts.ids import AdbSerial
from devicefarm.contracts.models import UiHierarchy, UiNode
from devicefarm.contracts.protocols import Clock


class FakeInspector:
    """Returns `roots[serial]`; an unknown serial fails like a missing device."""

    def __init__(self, clock: Clock, roots: Mapping[AdbSerial, UiNode]) -> None:
        self._clock = clock
        self._roots = dict(roots)

    @property
    def name(self) -> str:
        return "fake"

    async def inspect(self, serial: AdbSerial) -> UiHierarchy:
        root = self._roots.get(serial)
        if root is None:
            raise AdbCommandFailed(
                f"device {serial} not found", {"serial": serial, "operation": "inspect"}
            )
        return UiHierarchy(captured_at=self._clock.now(), root=root)
