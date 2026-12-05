"""`open_mcp` composes the real services; the tools run over them against a fake phone."""

from __future__ import annotations

import json
import os
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any

import pytest
from mcp import Client
from mcp.types import TextContent

from devicefarm.farm import FarmSettings, McpFarm, builds_root, load_farm_settings, open_mcp
from devicefarm.mcp.server import create_mcp_server
from devicefarm.testing.fakes import FakeAdbClient, FakeClock
from tests.conftest import SERIALS

pytestmark = pytest.mark.integration

PIXEL = SERIALS["pixel_7"]
TOKEN = "t" * 32
REPO_YAML = """
app:
  framework: android-native
  package_id: org.example.dfsample
build:
  provider: prebuilt
  timeout_seconds: 60
  project_file: app.apk
navigation:
  route_url: "dfsample://route/{route}"
  paths_dir: .devicefarm/paths
"""


def _settings(root: Path) -> FarmSettings:
    worktrees = root / "worktrees"
    worktrees.mkdir(mode=0o700)
    (root / "devicefarm.yaml").write_text(REPO_YAML)
    (root / "farm.toml").write_text(
        f"""
data_dir = "{root / "farm"}"
caller = "claude-code"
repo_config = "{root / "devicefarm.yaml"}"

[tokens]
claude-code = "env:DF_TOKEN"

[build]
worktree_root = "{worktrees}"
gradle_image = "registry.example/gradle@sha256:{"a" * 64}"
"""
    )
    return load_farm_settings(root / "farm.toml")


@pytest.fixture
def farm_root(tmp_path: Path) -> Path:
    return Path(os.path.realpath(tmp_path))


@pytest.fixture
async def farm(
    farm_root: Path, fake_adb: FakeAdbClient, clock: FakeClock
) -> AsyncIterator[McpFarm]:
    settings = _settings(farm_root)
    async with AsyncExitStack() as stack:
        opened = await open_mcp(stack, settings, {"DF_TOKEN": TOKEN}, fake_adb, clock)
        await opened.core.discovery.reconcile()
        yield opened


async def _call(farm: McpFarm, tool: str, **arguments: Any) -> dict[str, Any]:
    server = create_mcp_server(farm.services, "claude-code", farm.callers)
    async with Client(server) as client:
        result = await client.call_tool(tool, arguments)
    first = result.content[0]
    assert isinstance(first, TextContent)
    body: dict[str, Any] = json.loads(first.text)
    assert not result.is_error, body
    return body


async def test_discovery_feeds_device_list_through_the_composed_services(farm: McpFarm) -> None:
    listed = await _call(farm, "device.list")

    devices = [listing["device"] for listing in listed["devices"]]
    # The fixture listing also holds an unauthorized and an offline phone; neither is registered.
    assert {device["adb_serial"] for device in devices} == {str(PIXEL), "192.168.50.21:37145"}
    assert {device["status"] for device in devices} == {"available"}


async def test_release_restores_the_display_through_the_wired_cleanup_hook(
    farm: McpFarm, fake_adb: FakeAdbClient
) -> None:
    reserved = await _call(farm, "device.reserve", strategy="explicit", device_id="SYNTHPIXEL0001")
    await _call(farm, "device.set_display", session_id=reserved["session_id"], font_scale=1.3)
    assert fake_adb.phones[PIXEL].display.font_scale == 1.3

    await _call(farm, "device.release", session_id=reserved["session_id"])

    assert fake_adb.phones[PIXEL].display.font_scale == 1.0


def test_builds_root_is_where_the_app_store_publishes(tmp_path: Path) -> None:
    assert builds_root(tmp_path / "farm") == Path(os.path.realpath(tmp_path)) / "farm" / "builds"
