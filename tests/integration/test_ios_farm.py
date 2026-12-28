"""An `ios-simulator` farm end to end: real services and tools over a scripted `simctl`/AXe."""

from __future__ import annotations

import json
import os
import plistlib
import shutil
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from mcp.types import TextContent

from devicefarm.app import prepare_data_dir
from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.contracts.states import Framework
from devicefarm.farm import (
    FarmSettings,
    McpFarm,
    build_providers,
    builds_root,
    device_client,
    load_farm_settings,
    open_mcp,
)
from devicefarm.ios.client import SimulatorClient
from devicefarm.ios.runner import SimulatorCommand
from devicefarm.mcp.server import create_mcp_server
from devicefarm.testing.fakes import FakeClock
from tests.unit.ios.fakes import UDID, fixture

pytestmark = pytest.mark.integration

APP = "com.example.demo"
TOKEN = "t" * 32
SHA = "d" * 40
PID = 4242
REPO_YAML = f"""
app:
  framework: ios-simulator
  package_id: {APP}
build:
  provider: ios-simulator
  timeout_seconds: 60
  project_file: Demo.app
"""


class FakeSimulator:
    """A booted simulator that keeps installed apps on disk, as `simctl` does."""

    def __init__(self, device_root: Path) -> None:
        self._root = device_root
        self.installed: Path | None = None
        # Stands for the app's data container: written by use, dropped with the app.
        self.app_data = device_root / "app-data"
        self.running = False
        self.taps: list[tuple[str, ...]] = []

    async def run(self, command: SimulatorCommand) -> bytes:  # noqa: PLR0911, PLR0912  # one branch per verb
        match command.operation.value, command.args[1:]:
            case "list", _:
                return fixture("list_booted.json").encode()
            case "getenv", (name,):
                return {
                    "SIMULATOR_MAINSCREEN_SCALE": b"3.0",
                    "SIMULATOR_MAINSCREEN_WIDTH": b"1179",
                    "SIMULATOR_MAINSCREEN_HEIGHT": b"2556",
                    "SIMULATOR_ARCHS": b"arm64 x86_64",
                }[name]
            case "ui", _:
                return b"large\n"
            case "install", (path,):
                self.installed = Path(shutil.copytree(path, self._root / Path(path).name))
            case "uninstall", _:
                assert self.installed is not None
                shutil.rmtree(self.installed)
                self.app_data.unlink(missing_ok=True)
                self.installed = None
            case "get_app_container", _:
                return f"{self.installed}\n".encode()
            case "launch", _:
                self.running = True
                self.app_data.write_text("signed in")
            case "terminate", _:
                self.running = False
            case "spawn", ("launchctl", "list"):
                return f"{PID}\t0\tUIKitApplication:{APP}[1][rb-legacy]\n".encode()
            case "spawn", ("log", *_):
                entry = {
                    "eventType": "logEvent",
                    "messageType": "Default",
                    "timestamp": "2030-01-01 00:00:00.000000+0000",
                    "eventMessage": "hello from the demo",
                    "processID": PID,
                    "processImagePath": "/x/Demo.app/Demo",
                }
                return json.dumps(entry).encode()
            case "describe-ui", _:
                button = {
                    "type": "Button",
                    "AXUniqueId": "sign_in",
                    "AXLabel": "Sign in",
                    "frame": {"x": 10, "y": 20, "width": 100, "height": 40},
                }
                root = {
                    "type": "Application",
                    "pid": PID,
                    "frame": {"x": 0, "y": 0, "width": 393, "height": 852},
                    "children": [button],
                }
                return json.dumps([root]).encode()
            case _:
                if command.operation.value != "tap":
                    raise AssertionError(f"unexpected command {command}")
                self.taps.append(command.args)
        return b""


def _settings(root: Path) -> FarmSettings:
    app = root / "worktrees" / "demo" / "Demo.app"
    app.mkdir(mode=0o700, parents=True)
    (root / "worktrees").chmod(0o700)
    info = {
        "CFBundleIdentifier": APP,
        "CFBundleSupportedPlatforms": ["iPhoneSimulator"],
        "DTSDKName": "iphonesimulator18.1",
    }
    (app / "Info.plist").write_bytes(plistlib.dumps(info))
    (root / "devicefarm.yaml").write_text(REPO_YAML)
    (root / "farm.toml").write_text(
        f"""
data_dir = "{root / "farm"}"
caller = "claude-code"
repo_config = "{root / "devicefarm.yaml"}"

[tokens]
claude-code = "env:DF_TOKEN"

[build]
worktree_root = "{root / "worktrees"}"
"""
    )
    return load_farm_settings(root / "farm.toml")


@pytest.fixture
def farm_root(tmp_path: Path) -> Path:
    return Path(os.path.realpath(tmp_path))


@pytest.fixture
def simulator(farm_root: Path) -> FakeSimulator:
    (farm_root / "device").mkdir()
    return FakeSimulator(farm_root / "device")


@pytest.fixture
async def farm(
    farm_root: Path, simulator: FakeSimulator, clock: FakeClock
) -> AsyncIterator[McpFarm]:
    settings = _settings(farm_root)
    client = SimulatorClient(simulator, builds_root(settings.data_dir))
    async with AsyncExitStack() as stack:
        opened = await open_mcp(stack, settings, {"DF_TOKEN": TOKEN}, client, clock)
        await opened.core.discovery.reconcile()
        async with opened.core.runner.running():
            yield opened


async def _call(farm: McpFarm, tool: str, **arguments: Any) -> str:
    server = create_mcp_server(farm.services, "claude-code", farm.callers)
    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)
    first = result.content[0]
    assert isinstance(first, TextContent)
    assert not result.is_error, first.text
    return first.text


async def test_list_reserve_build_install_launch_inspect_tap_logs_release(
    farm: McpFarm, farm_root: Path, simulator: FakeSimulator
) -> None:
    listed = json.loads(await _call(farm, "device.list"))
    assert [d["device"]["adb_serial"] for d in listed["devices"]] == [UDID]
    reserved = json.loads(await _call(farm, "device.reserve", strategy="explicit", device_id=UDID))
    session = reserved["session_id"]
    source = {
        "framework": "ios-simulator",
        "commit_sha": SHA,
        "worktree": str(farm_root / "worktrees" / "demo"),
        "project_file": "Demo.app",
        "timeout_seconds": 60,
    }
    build_id = json.loads(await _call(farm, "app.build", source=source))["build_id"]
    await farm.core.runner.join()
    build = json.loads(await _call(farm, "app.get_build", build_id=build_id))
    assert build["job"]["state"] == "succeeded", build["job"]
    assert build["manifest"]["package_id"] == APP

    await _call(farm, "app.install", session_id=session, build_id=build_id)
    assert simulator.installed is not None
    assert (simulator.installed / "Info.plist").is_file()
    await _call(farm, "app.launch", session_id=session)
    assert simulator.running
    assert "sign_in" in await _call(farm, "ui.inspect", session_id=session)
    await _call(farm, "ui.tap", session_id=session, target={"test_id": "sign_in"})
    # Centre of the button in points: the pixel round trip through scale 3 must cancel out.
    assert simulator.taps == [("-x", "60.00", "-y", "40.00", "--udid", UDID)]
    logs = json.loads(await _call(farm, "diag.logs", session_id=session))
    assert "hello from the demo" in logs["text"]

    assert simulator.app_data.exists()
    await _call(farm, "device.release", session_id=session)

    # The release hook reinstalls the app to drop its data.
    assert not simulator.app_data.exists()
    assert simulator.installed is not None
    assert (simulator.installed / "Info.plist").is_file()
    listed = json.loads(await _call(farm, "device.list"))
    assert [d["device"]["status"] for d in listed["devices"]] == ["available"]


async def test_device_client_passes_axe_to_the_runner(farm_root: Path) -> None:
    settings = _settings(farm_root)
    tools = farm_root / "bin"
    tools.mkdir()
    called = farm_root / "axe.args"
    for name, body in (("xcrun", "echo 3"), ("axe", f'echo "$@" > "{called}"')):
        (tools / name).write_text(f"#!/bin/sh\n{body}\n")
        (tools / name).chmod(0o700)
    client = await device_client(settings, {"PATH": str(tools)})
    await client.tap(UDID, 30, 60)
    assert called.read_text() == f"tap -x 10.00 -y 20.00 --udid {UDID}\n"


@pytest.mark.parametrize(
    ("used_by", "started_as"),
    [
        (Framework.ANDROID_NATIVE, Framework.IOS_SIMULATOR),
        (Framework.IOS_SIMULATOR, Framework.ANDROID_NATIVE),
    ],
)
def test_a_data_dir_of_the_other_platform_is_refused(
    farm_root: Path, used_by: Framework, started_as: Framework
) -> None:
    settings = _settings(farm_root)
    settings = settings.model_copy(
        update={
            "build": settings.build.model_copy(update={"gradle_image": "gradle@sha256:" + "a" * 64})
        }
    )
    data_dir = prepare_data_dir(settings.data_dir, os.geteuid())
    build_providers(settings, used_by, data_dir, os.geteuid())
    build_providers(settings, used_by, data_dir, os.geteuid())
    with pytest.raises(ConfigInvalid, match="other platform"):
        build_providers(settings, started_as, data_dir, os.geteuid())


def test_a_database_without_a_platform_marker_is_android(farm_root: Path) -> None:
    settings = _settings(farm_root)
    data_dir = prepare_data_dir(settings.data_dir, os.geteuid())
    (data_dir / "devicefarm.db").touch()
    with pytest.raises(ConfigInvalid, match="other platform"):
        build_providers(settings, Framework.IOS_SIMULATOR, data_dir, os.geteuid())
