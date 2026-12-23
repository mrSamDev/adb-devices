"""`open_mcp` composes the real services; the tools run over them against a fake phone."""

from __future__ import annotations

import asyncio
import json
import os
import socket
from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
import httpx2
import pytest
import uvicorn
from mcp import Client, ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.types import TextContent

from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.farm import FarmSettings, McpFarm, builds_root, load_farm_settings, open_mcp
from devicefarm.mcp.server import create_mcp_server
from devicefarm.serve import open_http_app
from devicefarm.testing.fakes import FakeAdbClient, FakeClock
from tests.conftest import SERIALS

if TYPE_CHECKING:
    from fastapi import FastAPI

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


@asynccontextmanager
async def _listening(app: FastAPI) -> AsyncIterator[str]:
    """Serve `app` on a free loopback port, lifespan included, and yield its base URL."""
    ready = asyncio.Event()

    class SignallingServer(uvicorn.Server):
        async def startup(self, sockets: list[socket.socket] | None = None) -> None:
            await super().startup(sockets)
            ready.set()

    server = SignallingServer(uvicorn.Config(app, host="127.0.0.1", port=0, log_config=None))
    serving = asyncio.create_task(server.serve())
    try:
        await asyncio.wait_for(ready.wait(), timeout=10)
        yield f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    finally:
        server.should_exit = True
        await serving


async def _serve_app(farm_root: Path, fake_adb: FakeAdbClient, clock: FakeClock) -> FastAPI:
    return await open_http_app(
        _settings(farm_root), {"DF_TOKEN": TOKEN}, fake_adb, clock, "127.0.0.1"
    )


async def _wait_for_devices(http: httpx.AsyncClient, headers: dict[str, str]) -> None:
    for _ in range(200):
        if (await http.get("/devices", headers=headers)).json():
            return
        await asyncio.sleep(0.01)  # discovery is a background loop
    pytest.fail("discovery never registered a device")


async def test_rest_and_mcp_share_one_farm_core(
    farm_root: Path, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    app = await _serve_app(farm_root, fake_adb, clock)
    auth = {"Authorization": f"Bearer {TOKEN}"}
    async with (
        _listening(app) as base,
        httpx.AsyncClient(base_url=base) as rest,
        httpx2.AsyncClient(headers=auth) as mcp_http,
        streamable_http_client(f"{base}/mcp", http_client=mcp_http) as (read, write),
        ClientSession(read, write) as mcp,
    ):
        await _wait_for_devices(rest, auth)
        await mcp.initialize()
        reserved = await mcp.call_tool(
            "device.reserve", {"strategy": "explicit", "device_id": "SYNTHPIXEL0001"}
        )
        assert not reserved.is_error

        listed = (await rest.get("/devices", headers=auth)).json()

    statuses = {device["adb_serial"]: device["status"] for device in listed}
    assert statuses[str(PIXEL)] == "leased"


async def test_mcp_endpoint_refuses_requests_without_the_callers_token(
    farm_root: Path, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    app = await _serve_app(farm_root, fake_adb, clock)
    async with _listening(app) as base, httpx.AsyncClient(base_url=base) as http:
        anonymous = await http.post("/mcp", json={})
        wrong = await http.post("/mcp", json={}, headers={"Authorization": "Bearer nope"})

    for refused in (anonymous, wrong):
        assert refused.status_code == 401
        assert refused.json()["error"]["code"] == "unauthorized"


async def test_rest_still_requires_a_token_beside_the_mcp_route(
    farm_root: Path, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    app = await _serve_app(farm_root, fake_adb, clock)
    async with _listening(app) as base, httpx.AsyncClient(base_url=base) as http:
        health = await http.get("/health")
        unknown = await http.get("/no-such-path")

    assert health.status_code == 401
    assert unknown.status_code == 401


async def test_serving_refuses_to_start_without_the_token_variable(
    farm_root: Path, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    with pytest.raises(ConfigInvalid, match="DF_TOKEN"):
        await open_http_app(_settings(farm_root), {}, fake_adb, clock, "127.0.0.1")
