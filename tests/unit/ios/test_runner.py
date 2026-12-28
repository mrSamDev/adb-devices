from __future__ import annotations

from pathlib import Path

import pytest

from devicefarm.contracts.errors import AdbCommandFailed
from devicefarm.ios.runner import (
    AxeOperation,
    SimctlOperation,
    SimulatorCommand,
    SubprocessSimulatorRunner,
)
from tests.unit.ios.fakes import UDID

pytestmark = pytest.mark.integration


def script(tmp_path: Path, name: str) -> Path:
    """A stand-in tool that prints its argv, then its environment."""
    path = tmp_path / name
    path.write_text('#!/bin/sh\nfor a in "$@"; do echo "arg=$a"; done\n/usr/bin/env\n')
    path.chmod(0o700)
    return path


def test_only_these_operations_can_be_run() -> None:
    assert {o.value for o in SimctlOperation} == {
        "list",
        "getenv",
        "ui",
        "install",
        "uninstall",
        "get_app_container",
        "launch",
        "terminate",
        "openurl",
        "io",
        "spawn",
    }
    assert {o.value for o in AxeOperation} == {"describe-ui", "tap", "swipe", "type"}


async def test_argv_and_environment(tmp_path: Path) -> None:
    environ = {
        "PATH": "/bin",
        "DEVELOPER_DIR": "/Xcode",
        "SIMCTL_CHILD_DYLD_INSERT_LIBRARIES": "/evil",
        "API_TOKEN": "secret",
    }
    runner = SubprocessSimulatorRunner(script(tmp_path, "xcrun"), script(tmp_path, "axe"), environ)
    simctl = (await runner.run(SimulatorCommand(SimctlOperation.LAUNCH, ("a;b",), UDID))).decode()
    assert simctl.startswith("arg=simctl\narg=launch\narg=a;b\n")
    assert "DEVELOPER_DIR=/Xcode" in simctl
    assert "SIMCTL_CHILD" not in simctl
    assert "secret" not in simctl
    axe = (await runner.run(SimulatorCommand(AxeOperation.TAP, ("-x",), UDID))).decode()
    assert axe.startswith("arg=tap\narg=-x\n")


async def test_without_axe_only_axe_operations_fail(tmp_path: Path) -> None:
    runner = SubprocessSimulatorRunner(script(tmp_path, "xcrun"), None, {})
    with pytest.raises(AdbCommandFailed, match="brew install") as failure:
        await runner.run(SimulatorCommand(AxeOperation.TAP, (), UDID))
    assert failure.value.details == {"operation": "tap", "serial": UDID}
    assert await runner.run(SimulatorCommand(SimctlOperation.LIST, ()))


async def test_nul_bytes_are_refused(tmp_path: Path) -> None:
    runner = SubprocessSimulatorRunner(script(tmp_path, "xcrun"), None, {})
    with pytest.raises(AdbCommandFailed, match="NUL"):
        await runner.run(SimulatorCommand(SimctlOperation.OPENURL, ("a\x00",), UDID))


@pytest.mark.parametrize(
    "args",
    [
        (UDID, "/bin/sh", "-c", "id"),
        (UDID, "launchctl", "remove", "x"),
        (UDID, "launchctl", "list", "x"),
        (UDID, "log", "erase"),
        ("-w", "log", "show"),
        (),
    ],
)
async def test_spawn_runs_only_the_two_forms_the_farm_uses(
    tmp_path: Path, args: tuple[str, ...]
) -> None:
    runner = SubprocessSimulatorRunner(script(tmp_path, "xcrun"), None, {})
    with pytest.raises(AdbCommandFailed, match="spawn"):
        await runner.run(SimulatorCommand(SimctlOperation.SPAWN, args, UDID))


@pytest.mark.parametrize("args", [("launchctl", "list"), ("log", "show", "--style", "ndjson")])
async def test_allowed_spawn_forms_run(tmp_path: Path, args: tuple[str, ...]) -> None:
    runner = SubprocessSimulatorRunner(script(tmp_path, "xcrun"), None, {})
    out = await runner.run(SimulatorCommand(SimctlOperation.SPAWN, (UDID, *args), UDID))
    assert out.startswith(b"arg=simctl\narg=spawn\n")
