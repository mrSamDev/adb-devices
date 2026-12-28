"""Allowlisted `simctl` and AXe commands, run through the shared process core."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final, Protocol

from devicefarm.adb.runner import DEFAULT_MAX_STDOUT_BYTES, ToolInvocation, run_tool
from devicefarm.contracts.errors import AdbCommandFailed
from devicefarm.contracts.ids import AdbSerial

# DEVELOPER_DIR selects the Xcode install. SIMCTL_CHILD_* variables are left out on purpose:
# simctl would inject them into the app under test.
_ENV_ALLOWED: Final = frozenset({"PATH", "HOME", "TMPDIR", "DEVELOPER_DIR"})

# Where iOS records which app may be opened through a URL scheme without asking. The key names
# the requester, which for `simctl openurl` is CoreSimulatorBridge, and then the scheme.
SCHEME_APPROVAL_DOMAIN: Final = "com.apple.launchservices.schemeapproval"
SCHEME_APPROVAL_KEY_PREFIX: Final = "com.apple.CoreSimulator.CoreSimulatorBridge-->"


class SimctlOperation(StrEnum):
    """The `simctl` subcommands the farm may run, and no others."""

    LIST = "list"
    GETENV = "getenv"
    UI = "ui"
    INSTALL = "install"
    UNINSTALL = "uninstall"
    GET_APP_CONTAINER = "get_app_container"
    LAUNCH = "launch"
    TERMINATE = "terminate"
    OPENURL = "openurl"
    IO = "io"
    SPAWN = "spawn"


class AxeOperation(StrEnum):
    """The AXe subcommands the farm may run.

    `simctl` has no input or accessibility verb, so these go through AXe
    (https://github.com/cameroncooke/AXe).
    """

    DESCRIBE_UI = "describe-ui"
    TAP = "tap"
    SWIPE = "swipe"
    TYPE = "type"


@dataclass(frozen=True, slots=True)
class SimulatorCommand:
    """One tool invocation; `args` follow the operation verbatim as argv elements."""

    operation: SimctlOperation | AxeOperation
    args: tuple[str, ...]
    udid: AdbSerial | None = None
    timeout_seconds: float = 30.0
    max_stdout_bytes: int = DEFAULT_MAX_STDOUT_BYTES


class SimulatorRunner(Protocol):
    """Runs a `SimulatorCommand` and returns its stdout."""

    async def run(self, command: SimulatorCommand) -> bytes:
        """Run `command`.

        Raises:
            AdbCommandFailed: Non-zero exit, oversized output, or the tool is not installed.
            AdbTimeout: The command exceeded its timeout and was killed.
        """
        ...


class SubprocessSimulatorRunner:
    """Runs `xcrun simctl` and `axe` as argv lists.

    Args:
        xcrun_path: The `xcrun` executable.
        axe_path: The `axe` executable, or None when it is not installed; then only the
            operations that need it fail.
        environ: Source of the child's environment; everything outside a fixed list is dropped.
    """

    def __init__(self, xcrun_path: Path, axe_path: Path | None, environ: Mapping[str, str]) -> None:
        self._xcrun_path = xcrun_path
        self._axe_path = axe_path
        self._env = {key: value for key, value in environ.items() if key in _ENV_ALLOWED}

    async def run(self, command: SimulatorCommand) -> bytes:
        """Run `command` with its timeout; see `SimulatorRunner.run` for the errors."""
        details = {"operation": command.operation.value, "serial": command.udid}
        if any("\x00" in item for item in command.args):
            raise AdbCommandFailed("simulator arguments must not contain NUL bytes", details)
        if command.operation is SimctlOperation.SPAWN and not _allowed_spawn(command):
            raise AdbCommandFailed(
                "spawn runs only `log show`, `launchctl list` and the URL scheme approval", details
            )
        prefix: tuple[str, ...]
        if isinstance(command.operation, SimctlOperation):
            tool, prefix = "simctl", (str(self._xcrun_path), "simctl")
        elif self._axe_path is not None:
            tool, prefix = "axe", (str(self._axe_path),)
        else:
            raise AdbCommandFailed(
                f"{command.operation.value} needs AXe, which is not on PATH; install it with "
                "`brew install cameroncooke/axe/axe` and restart the farm",
                details,
            )
        return await run_tool(
            ToolInvocation(
                label=f"{tool} {command.operation.value}",
                argv=(*prefix, command.operation.value, *command.args),
                env=self._env,
                details=details,
                timeout_seconds=command.timeout_seconds,
                max_stdout_bytes=command.max_stdout_bytes,
            )
        )


def _allowed_spawn(command: SimulatorCommand) -> bool:
    # `spawn` runs any program inside the simulator, and its own options precede the device.
    if command.args[:1] != (command.udid,):
        return False
    match command.args[1:]:
        case ("launchctl", "list") | ("log", "show", *_):
            return True
        case ("defaults", "write", domain, key, "-string", _):
            return domain == SCHEME_APPROVAL_DOMAIN and key.startswith(SCHEME_APPROVAL_KEY_PREFIX)
        case _:
            return False
