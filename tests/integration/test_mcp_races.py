"""Calls still running when their session ends must not touch the next tenant's phone."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any

import pytest

from devicefarm.mcp import ui
from tests.conftest import SAMPLE_PACKAGE, SERIALS
from tests.integration.mcp_farm import McpFarm

pytestmark = pytest.mark.integration

PIXEL = SERIALS["pixel_7"]
HOLD_SECONDS = 0.3


class Hold:
    """Parks one adb operation until the test lets it finish."""

    def __init__(self, farm: McpFarm, operation: str) -> None:
        self.started = asyncio.Event()
        self.proceed = asyncio.Event()
        original = getattr(farm.adb, operation)

        async def parked(*args: Any, **kwargs: Any) -> Any:
            self.started.set()
            await self.proceed.wait()
            return await original(*args, **kwargs)

        setattr(farm.adb, operation, parked)


async def _end_session_while_call_runs(
    farm: McpFarm, call: Awaitable[Any], end: Callable[[], Awaitable[Any]], hold: Hold
) -> tuple[asyncio.Task[Any], bool]:
    """Start `call`, end the session meanwhile; return the call and whether the end finished."""
    running = asyncio.create_task(call)  # type: ignore[arg-type]
    await hold.started.wait()
    ending = asyncio.create_task(end())
    finished, _ = await asyncio.wait({ending}, timeout=HOLD_SECONDS)
    hold.proceed.set()
    await ending
    await running
    return running, bool(finished)


async def test_an_install_in_flight_finishes_before_release_cleans_up(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    accepted = await mcp_farm.ok(
        "alice",
        "app.build",
        source={
            "framework": "prebuilt",
            "commit_sha": "d" * 40,
            "worktree": "/srv/worktrees/app",
            "timeout_seconds": 60,
        },
    )
    await mcp_farm.runner.join()
    hold = Hold(mcp_farm, "install")
    _, ended_early = await _end_session_while_call_runs(
        mcp_farm,
        mcp_farm.call("alice", "app.install", session_id=session_id, build_id=accepted["build_id"]),
        lambda: mcp_farm.call("alice", "device.release", session_id=session_id),
        hold,
    )
    assert not ended_early
    bob_session = await mcp_farm.reserve("bob")
    phone = mcp_farm.adb.phones[PIXEL]
    assert phone.cleared_packages == [SAMPLE_PACKAGE]
    assert not mcp_farm.services.records.installed
    assert not mcp_farm.services.records.installed_packages
    assert bob_session != session_id


async def test_an_install_in_flight_finishes_before_an_expiry_sweep_cleans_up(
    mcp_farm: McpFarm,
) -> None:
    session_id = await mcp_farm.reserve("alice")
    accepted = await mcp_farm.ok(
        "alice",
        "app.build",
        source={
            "framework": "prebuilt",
            "commit_sha": "d" * 40,
            "worktree": "/srv/worktrees/app",
            "timeout_seconds": 60,
        },
    )
    await mcp_farm.runner.join()
    hold = Hold(mcp_farm, "install")

    async def sweep() -> None:
        mcp_farm.clock.advance(timedelta(minutes=16))
        await mcp_farm.services.leases.sweep_expired()

    _, ended_early = await _end_session_while_call_runs(
        mcp_farm,
        mcp_farm.call("alice", "app.install", session_id=session_id, build_id=accepted["build_id"]),
        sweep,
        hold,
    )
    assert not ended_early
    assert mcp_farm.adb.phones[PIXEL].cleared_packages == [SAMPLE_PACKAGE]
    assert not mcp_farm.services.records.installed


async def test_a_screenshot_in_flight_never_returns_the_next_tenants_screen(
    mcp_farm: McpFarm,
) -> None:
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.install_build("alice", session_id)
    hold = Hold(mcp_farm, "screencap")
    running, ended_early = await _end_session_while_call_runs(
        mcp_farm,
        mcp_farm.call("alice", "ui.screenshot", session_id=session_id),
        lambda: mcp_farm.call("alice", "device.release", session_id=session_id),
        hold,
    )
    assert not ended_early
    assert not running.result().is_error
    assert not mcp_farm.services.records.screenshot_usage
    bob_session = await mcp_farm.reserve("bob")
    error = await mcp_farm.failed("alice", "ui.screenshot", session_id=session_id)
    assert error["code"] == "lease_expired"
    assert bob_session != session_id


async def test_input_in_flight_finishes_before_release(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.install_build("alice", session_id)
    hold = Hold(mcp_farm, "tap")
    _, ended_early = await _end_session_while_call_runs(
        mcp_farm,
        mcp_farm.call("alice", "ui.tap", session_id=session_id, target={"x": 5, "y": 5}),
        lambda: mcp_farm.call("alice", "device.release", session_id=session_id),
        hold,
    )
    assert not ended_early
    await mcp_farm.reserve("bob")
    error = await mcp_farm.failed("alice", "ui.tap", session_id=session_id, target={"x": 6, "y": 6})
    assert error["code"] == "lease_expired"
    assert mcp_farm.adb.phones[PIXEL].taps == [(5, 5)]


async def test_concurrent_screenshots_cannot_pass_the_quota(
    mcp_farm: McpFarm, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ui, "MAX_SCREENSHOTS_PER_SESSION", 3)
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.install_build("alice", session_id)
    for _ in range(2):
        assert not (await mcp_farm.call("alice", "ui.screenshot", session_id=session_id)).is_error
    go = asyncio.Event()
    original = mcp_farm.adb.screencap

    async def parked(serial: Any) -> bytes:
        await go.wait()
        return await original(serial)

    mcp_farm.adb.screencap = parked  # type: ignore[method-assign]
    calls = [
        asyncio.create_task(mcp_farm.call("alice", "ui.screenshot", session_id=session_id))
        for _ in range(10)
    ]
    await asyncio.wait(calls, timeout=HOLD_SECONDS)
    go.set()
    results = await asyncio.gather(*calls)
    assert sum(not r.is_error for r in results) == 1
    assert len(mcp_farm.artifacts._records) == 3  # the fake has no listing
