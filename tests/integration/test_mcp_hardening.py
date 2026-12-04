from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

import aiosqlite
import pytest
from pydantic import BaseModel

from tests.conftest import SERIALS
from tests.integration.mcp_farm import McpFarm

pytestmark = pytest.mark.integration

PIXEL = SERIALS["pixel_7"]


async def test_heartbeat_extends_the_lease(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    mcp_farm.clock.advance(timedelta(minutes=10))
    lease = await mcp_farm.ok("alice", "device.heartbeat", session_id=session_id)
    assert datetime.fromisoformat(lease["expires_at"]) == mcp_farm.clock.now() + timedelta(
        minutes=15
    )
    mcp_farm.clock.advance(timedelta(minutes=10))
    assert not (await mcp_farm.call("alice", "ui.inspect", session_id=session_id)).is_error


async def test_no_other_call_extends_the_lease(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    mcp_farm.clock.advance(timedelta(minutes=10))
    await mcp_farm.ok("alice", "ui.inspect", session_id=session_id)
    mcp_farm.clock.advance(timedelta(minutes=6))
    error = await mcp_farm.failed("alice", "ui.inspect", session_id=session_id)
    assert error["code"] == "lease_expired"


async def _recording_logcat(farm: McpFarm) -> list[datetime | None]:
    seen: list[datetime | None] = []
    original = farm.adb.logcat

    async def record(serial: str, since: datetime | None) -> str:
        seen.append(since)
        return await original(serial, since)  # type: ignore[arg-type]

    farm.adb.logcat = record  # type: ignore[method-assign]
    return seen


async def test_logs_default_to_the_start_of_the_lease(mcp_farm: McpFarm) -> None:
    seen = await _recording_logcat(mcp_farm)
    session_id = await mcp_farm.reserve("alice")
    started = mcp_farm.clock.now()
    mcp_farm.clock.advance(timedelta(minutes=5))
    await mcp_farm.ok("alice", "diag.logs", session_id=session_id)
    assert seen == [started]


async def test_logs_cannot_be_read_from_before_the_lease(mcp_farm: McpFarm) -> None:
    seen = await _recording_logcat(mcp_farm)
    session_id = await mcp_farm.reserve("alice")
    started = mcp_farm.clock.now()
    early = datetime(2020, 1, 1, tzinfo=UTC).isoformat()
    later = (started + timedelta(minutes=1)).isoformat()
    await mcp_farm.ok("alice", "diag.logs", session_id=session_id, since=early)
    await mcp_farm.ok("alice", "diag.logs", session_id=session_id, since=later)
    assert seen == [started, started + timedelta(minutes=1)]


async def test_crash_info_scans_only_since_the_lease_started(mcp_farm: McpFarm) -> None:
    seen = await _recording_logcat(mcp_farm)
    session_id = await mcp_farm.reserve("alice")
    started = mcp_farm.clock.now()
    await mcp_farm.install_build("alice", session_id)
    await mcp_farm.ok("alice", "diag.crash_info", session_id=session_id)
    assert seen == [started]


async def test_an_unknown_tool_is_tool_not_found_and_logs_no_error(
    mcp_farm: McpFarm, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        error = await mcp_farm.failed("alice", "device.shell", command="id")
    assert error["code"] == "tool_not_found"
    assert "device.shell" not in str(error)
    assert caplog.records == []


class _Inner(BaseModel):
    value: int


async def test_a_validation_error_inside_a_tool_is_an_internal_error_not_a_bad_request(
    mcp_farm: McpFarm, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.install_build("alice", session_id)

    async def broken(serial: object) -> None:
        _Inner.model_validate({"value": "secret-token-123"})

    mcp_farm.services.automation.press_back = broken  # type: ignore[method-assign,assignment]
    with caplog.at_level(logging.ERROR):
        error = await mcp_farm.failed("alice", "ui.press_back", session_id=session_id)
    assert error["code"] == "internal_error"
    assert "secret-token-123" not in str(error) + caplog.text
    assert [r.error_types for r in caplog.records] == ["int_parsing"]  # type: ignore[attr-defined]


async def test_an_expired_lease_refusal_is_audited_as_denied(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    mcp_farm.clock.advance(timedelta(minutes=16))
    await mcp_farm.failed("alice", "ui.inspect", session_id=session_id)
    assert await _audit(mcp_farm, "ui.inspect.denied") == [
        ("alice", session_id, "dev-pixel_7", '{"code": "lease_expired"}')
    ]


async def test_a_session_whose_device_vanished_is_refused_and_audited(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    async with aiosqlite.connect(mcp_farm.db_path) as conn:
        await conn.execute("DELETE FROM devices WHERE id = 'dev-pixel_7'")
        await conn.commit()
    error = await mcp_farm.failed("alice", "ui.inspect", session_id=session_id)
    assert error["code"] == "device_unavailable"
    assert await _audit(mcp_farm, "ui.inspect.denied") == [
        ("alice", session_id, "dev-pixel_7", '{"code": "device_unavailable"}')
    ]


async def test_a_failed_display_probe_is_logged_not_silent(
    mcp_farm: McpFarm, caplog: pytest.LogCaptureFixture
) -> None:
    mcp_farm.adb.phones[PIXEL].online = False
    with caplog.at_level(logging.WARNING, logger="devicefarm.mcp.devices"):
        await mcp_farm.ok("alice", "device.list")
    assert [r.device_id for r in caplog.records] == ["dev-pixel_7"]  # type: ignore[attr-defined]
    assert PIXEL not in caplog.text


async def _audit(farm: McpFarm, action: str) -> list[tuple[object, ...]]:
    async with (
        aiosqlite.connect(farm.db_path) as conn,
        conn.execute(
            "SELECT actor, session_id, device_id, details_json FROM audit_events WHERE action = ?",
            (action,),
        ) as cursor,
    ):
        return [tuple(row) for row in await cursor.fetchall()]
