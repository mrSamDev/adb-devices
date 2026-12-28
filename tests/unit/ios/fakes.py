"""A recording `SimulatorRunner` and the recorded tool output the iOS tests share."""

from __future__ import annotations

from pathlib import Path
from typing import Final

from devicefarm.contracts.ids import AdbSerial
from devicefarm.ios.runner import SimulatorCommand

IOS_FIXTURES: Final = Path(__file__).parents[2] / "fixtures" / "ios"
UDID: Final = AdbSerial("00000000-0000-4000-8000-000000000001")


def fixture(name: str) -> str:
    return (IOS_FIXTURES / name).read_text()


class RecordingRunner:
    """Returns canned stdout (or raises a canned error) and records the commands."""

    def __init__(self, *outputs: str | bytes | Exception) -> None:
        self.commands: list[SimulatorCommand] = []
        self._outputs = list(outputs)

    async def run(self, command: SimulatorCommand) -> bytes:
        self.commands.append(command)
        output = self._outputs.pop(0) if self._outputs else b""
        if isinstance(output, Exception):
            raise output
        return output.encode() if isinstance(output, str) else output

    @property
    def argv(self) -> list[tuple[str, ...]]:
        return [(c.operation.value, *c.args) for c in self.commands]
