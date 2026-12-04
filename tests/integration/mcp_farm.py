"""Fixtures that run the MCP server over a migrated database and fake backends."""

from __future__ import annotations

import asyncio
import itertools
import json
import os
from collections.abc import AsyncIterator
from datetime import timedelta
from io import BytesIO
from pathlib import Path
from typing import Any

import aiosqlite
import pytest
from mcp import Client
from mcp.types import CallToolResult, ImageContent, TextContent
from PIL import Image

from devicefarm.api.audit import AuditLog
from devicefarm.automation.display import DisplayGuard
from devicefarm.automation.inspector import UiAutomatorInspector
from devicefarm.automation.service import UiAutomation
from devicefarm.build.store import BuildStore
from devicefarm.contracts.ids import AdbSerial, BuildId, JobId, SessionId
from devicefarm.contracts.models import BuildOutput, BuildRequest
from devicefarm.contracts.states import Framework
from devicefarm.db.connection import migrate, open_database
from devicefarm.discovery.registry import DeviceRegistry
from devicefarm.jobs.runner import JobRunner, RunnerSettings
from devicefarm.jobs.store import JobStore
from devicefarm.mcp.cleanup import clear_app_state_hook, restore_display_hook
from devicefarm.mcp.server import FarmMcpServer, create_mcp_server
from devicefarm.mcp.services import DeviceLocks, McpServices, PhoneRecords, ResetMode
from devicefarm.scheduling.service import LeaseService, SchedulerSettings
from devicefarm.testing.fakes import (
    FakeAdbClient,
    FakeAppAdapter,
    FakeArtifactStore,
    FakeBuildProvider,
    FakeClock,
)
from tests.conftest import ADB_FIXTURES, PHONE_MODELS, SAMPLE_PACKAGE, SERIALS, load_phone
from tests.integration.api_farm import _seed_devices

AUTOMATION_FIXTURES = Path(__file__).parents[1] / "fixtures" / "automation"
SHA = "d" * 40
SECOND_PACKAGE = "org.example.second"
CALLERS = frozenset({"alice", "bob"})
PIXEL = SERIALS["pixel_7"]


def screen_png(width: int = 1080, height: int = 2400) -> bytes:
    image = Image.new("RGB", (width, height), (0, 0, 255))
    image.paste((255, 0, 0), (96, 1800, 984, 1944))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def screen_png_with_dot() -> bytes:
    """The screen with a 10x10 black square at (10, 100), the only difference."""
    image = Image.open(BytesIO(screen_png()))
    image.paste((0, 0, 0), (10, 100, 20, 110))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


class FakeForeground:
    """Reports the sample app in front unless a test puts something else there."""

    def __init__(self) -> None:
        self.shown: dict[AdbSerial, str | None] = {}

    async def foreground_package(self, serial: AdbSerial) -> str | None:
        return self.shown.get(serial, SAMPLE_PACKAGE)


class HangingBuildProvider:
    """A build that blocks once armed, so a test can hold a build at "no manifest yet".

    Arm it before submitting: the worker may start at any moment after the submit, and a
    test that instead waits for the build to be running is back to racing the worker.
    """

    def __init__(self, framework: Framework, package_id: str) -> None:
        self._framework = framework
        self._package_id = package_id
        self._armed = False
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    @property
    def framework(self) -> Framework:
        return self._framework

    def hold(self) -> None:
        """Arm the hold; every later build waits for `release`."""
        self._armed = True

    async def build(self, request: BuildRequest) -> BuildOutput:
        if not self._armed:
            return await self._delegate(request)
        self.started.set()
        await self.release.wait()
        return await self._delegate(request)

    async def _delegate(self, request: BuildRequest) -> BuildOutput:
        return await FakeBuildProvider(self._framework, self._package_id, b"PK2", {}).build(request)


class McpFarm:
    """In-process MCP clients for named callers over one shared set of services."""

    def __init__(  # noqa: PLR0917  # a test holder of the farm's parts
        self,
        services: McpServices,
        adb: FakeAdbClient,
        artifacts: FakeArtifactStore,
        runner: JobRunner,
        clock: FakeClock,
        db_path: Path,
        foreground: FakeForeground,
        held: HangingBuildProvider,
    ) -> None:
        self.services = services
        self.adb = adb
        self.artifacts = artifacts
        self.runner = runner
        self.clock = clock
        self.db_path = db_path
        self.foreground = foreground
        self.held = held
        self._servers: dict[str, FarmMcpServer] = {}

    def server_for(self, caller: str) -> FarmMcpServer:
        if caller not in self._servers:
            self._servers[caller] = create_mcp_server(self.services, caller, CALLERS)
        return self._servers[caller]

    async def break_audit_log(self) -> None:
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute("DROP TABLE audit_events")
            await conn.commit()

    async def call(self, caller: str, tool: str, **arguments: Any) -> CallToolResult:
        async with Client(self.server_for(caller)) as client:
            return await client.call_tool(tool, arguments)

    async def ok(self, caller: str, tool: str, **arguments: Any) -> dict[str, Any]:
        result = await self.call(caller, tool, **arguments)
        assert not result.is_error, result.content
        return json.loads(_text(result))

    async def failed(self, caller: str, tool: str, **arguments: Any) -> dict[str, Any]:
        result = await self.call(caller, tool, **arguments)
        assert result.is_error, result.content
        body: dict[str, Any] = json.loads(_text(result))
        assert set(body) == {"error"}
        assert set(body["error"]) == {"code", "message", "details"}
        return body["error"]

    async def reserve(self, caller: str, device_id: str = "dev-pixel_7") -> str:
        reserved = await self.ok(caller, "device.reserve", strategy="explicit", device_id=device_id)
        return str(reserved["session_id"])

    async def install_build(self, caller: str, session_id: str, framework: str = "prebuilt") -> str:
        job = await self.ok(
            caller,
            "app.build",
            source={
                "framework": framework,
                "commit_sha": SHA,
                "worktree": "/srv/worktrees/app",
                "timeout_seconds": 60,
            },
        )
        await self.runner.join()
        await self.ok(caller, "app.install", session_id=session_id, build_id=job["build_id"])
        return str(job["build_id"])


def _text(result: CallToolResult) -> str:
    first = result.content[0]
    assert isinstance(first, TextContent)
    return first.text


def image_blocks(result: CallToolResult) -> list[ImageContent]:
    return [block for block in result.content if isinstance(block, ImageContent)]


@pytest.fixture
def farm_root(tmp_path: Path) -> Path:
    return Path(os.path.realpath(tmp_path))


@pytest.fixture
async def mcp_farm(farm_root: Path, clock: FakeClock) -> AsyncIterator[McpFarm]:
    root = farm_root
    fake_adb = FakeAdbClient(
        devices_l=(ADB_FIXTURES / "devices_l.txt").read_text(),
        phones={SERIALS[model]: load_phone(model) for model in PHONE_MODELS},
        apk_packages={
            root / "store" / "builds" / f"build-{n}" / "app.apk": (
                SECOND_PACKAGE if n == 2 else SAMPLE_PACKAGE
            )
            for n in range(1, 7)
        },
    )
    db_path = root / "farm.db"
    lease_conn, job_conn, audit_conn, read_conn = [await open_database(db_path) for _ in range(4)]
    await migrate(lease_conn)
    await _seed_devices(lease_conn)
    for name in ("outputs", "store", "journal"):
        (root / name).mkdir(mode=0o700)
    fake_adb.phones[PIXEL].ui_dump = (AUTOMATION_FIXTURES / "sample_app_login.xml").read_text()
    fake_adb.phones[PIXEL].screencap = screen_png()
    session_counter = itertools.count(1)
    job_counter = itertools.count(1)
    build_counter = itertools.count(1)
    display = DisplayGuard(fake_adb, root / "journal")
    records = PhoneRecords()
    locks = DeviceLocks()
    foreground = FakeForeground()
    jobs = JobStore(job_conn, clock)
    # The held provider keeps ANDROID_NATIVE's build 2 behaviour when it is not armed.
    held = HangingBuildProvider(Framework.ANDROID_NATIVE, SECOND_PACKAGE)
    runner = JobRunner(
        jobs,
        BuildStore(root / "store" / "builds", os.geteuid()),
        {
            Framework.PREBUILT: FakeBuildProvider(Framework.PREBUILT, SAMPLE_PACKAGE, b"PK", {}),
            Framework.ANDROID_NATIVE: held,
        },
        RunnerSettings(
            workers=1,
            max_queued=3,
            max_active_per_caller=3,
            known_callers=frozenset({"alice", "bob"}),
            output_root=root / "outputs",
            new_job_id=lambda: JobId(f"job-{next(job_counter)}"),
            new_build_id=lambda: BuildId(f"build-{next(build_counter)}"),
        ),
    )
    adapter = FakeAppAdapter(SAMPLE_PACKAGE, "dfsample://{route}")
    inspector = UiAutomatorInspector(fake_adb, clock)
    artifacts = FakeArtifactStore(clock)
    services = McpServices(
        leases=LeaseService(
            lease_conn,
            fake_adb,
            clock,
            lambda: SessionId(f"sess-{next(session_counter)}"),
            SchedulerSettings(
                timedelta(minutes=15),
                (
                    restore_display_hook(display, locks),
                    clear_app_state_hook(fake_adb, records, locks),
                ),
            ),
        ),
        registry=DeviceRegistry(lease_conn, clock),
        runner=runner,
        jobs=jobs,
        artifacts=artifacts,
        audit=AuditLog(audit_conn, clock),
        sessions_conn=read_conn,
        adb=fake_adb,
        automation=UiAutomation(fake_adb, inspector, adapter),
        display=display,
        adapter=adapter,
        inspector=inspector,
        clock=clock,
        foreground=foreground,
        reset_modes=frozenset({ResetMode.CLEAR_DATA}),
        records=records,
        locks=locks,
    )
    try:
        async with runner.running():
            yield McpFarm(services, fake_adb, artifacts, runner, clock, db_path, foreground, held)
    finally:
        # A failed test leaves the build parked; the runner cancels it on exit regardless.
        held.release.set()
    for connection in (lease_conn, job_conn, audit_conn, read_conn):
        await connection.close()
