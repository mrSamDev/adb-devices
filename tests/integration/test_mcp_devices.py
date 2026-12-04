from __future__ import annotations

from datetime import timedelta

import aiosqlite
import pytest

from devicefarm.contracts.models import DisplaySize
from tests.conftest import SERIALS
from tests.integration.mcp_farm import McpFarm

pytestmark = pytest.mark.integration

PIXEL = SERIALS["pixel_7"]


async def test_list_returns_every_device_with_display_settings(mcp_farm: McpFarm) -> None:
    listed = await mcp_farm.ok("alice", "device.list")
    by_model = {entry["device"]["model"]: entry for entry in listed["devices"]}
    assert set(by_model) == {"Pixel 7", "SM-A356B"}
    assert by_model["Pixel 7"]["display"]["physical_size"] == {"width": 1080, "height": 2400}
    assert by_model["Pixel 7"]["device"]["status"] == "available"


async def test_list_filters_by_requirements(mcp_farm: McpFarm) -> None:
    listed = await mcp_farm.ok("alice", "device.list", filters={"min_api_level": 35})
    assert [e["device"]["model"] for e in listed["devices"]] == ["SM-A356B"]


async def test_list_shows_an_unreachable_device_without_display(mcp_farm: McpFarm) -> None:
    mcp_farm.adb.phones[PIXEL].online = False
    listed = await mcp_farm.ok("alice", "device.list")
    pixel = next(e for e in listed["devices"] if e["device"]["model"] == "Pixel 7")
    assert pixel["display"] is None


async def test_explicit_reserve_leases_that_device(mcp_farm: McpFarm) -> None:
    reserved = await mcp_farm.ok(
        "alice", "device.reserve", strategy="explicit", device_id="dev-pixel_7"
    )
    assert reserved["lease"]["device_id"] == "dev-pixel_7"
    listed = await mcp_farm.ok("alice", "device.list")
    leased = {e["device"]["id"]: e["device"]["status"] for e in listed["devices"]}
    assert leased["dev-pixel_7"] == "leased"


async def test_automatic_reserve_honours_requirements(mcp_farm: McpFarm) -> None:
    reserved = await mcp_farm.ok(
        "alice", "device.reserve", strategy="automatic", requirements={"min_api_level": 35}
    )
    assert reserved["lease"]["device_id"] == "dev-galaxy_a35"


async def test_reserving_a_leased_device_is_device_unavailable(mcp_farm: McpFarm) -> None:
    await mcp_farm.reserve("alice")
    error = await mcp_farm.failed(
        "bob", "device.reserve", strategy="explicit", device_id="dev-pixel_7"
    )
    assert error["code"] == "device_unavailable"


@pytest.mark.parametrize(
    "arguments",
    [
        {"strategy": "explicit"},
        {"strategy": "explicit", "device_id": "dev-pixel_7", "requirements": {"abi": "x"}},
        {"strategy": "automatic", "device_id": "dev-pixel_7"},
    ],
)
async def test_reserve_rejects_a_strategy_that_contradicts_its_arguments(
    mcp_farm: McpFarm, arguments: dict[str, object]
) -> None:
    error = await mcp_farm.failed("alice", "device.reserve", **arguments)
    assert error["code"] == "invalid_request"
    assert error["details"] == {"strategy": arguments["strategy"]}


async def test_schema_violation_uses_the_error_shape_and_does_not_echo_input(
    mcp_farm: McpFarm,
) -> None:
    error = await mcp_farm.failed("alice", "device.reserve", strategy="sk-secret-value")
    assert error["code"] == "invalid_request"
    assert "sk-secret-value" not in str(error)
    assert error["details"] == {"fields": "strategy"}


async def test_release_frees_the_device(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    released = await mcp_farm.ok("alice", "device.release", session_id=session_id)
    assert released == {"device_status": "available"}
    again = await mcp_farm.failed("alice", "device.release", session_id=session_id)
    assert again["code"] == "lease_expired"


async def test_release_restores_display_settings_changed_in_the_session(
    mcp_farm: McpFarm,
) -> None:
    session_id = await mcp_farm.reserve("alice")
    changed = await mcp_farm.ok(
        "alice", "device.set_display", session_id=session_id, font_scale=1.5, density=600
    )
    assert changed["font_scale"] == 1.5
    assert changed["override_density"] == 600
    await mcp_farm.ok("alice", "device.release", session_id=session_id)
    settings = mcp_farm.adb.phones[PIXEL].display
    assert (settings.font_scale, settings.override_density) == (1.0, None)
    assert settings.physical_size == DisplaySize(width=1080, height=2400)


async def test_release_with_a_failed_display_restore_sends_the_phone_to_maintenance(
    mcp_farm: McpFarm,
) -> None:
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.ok("alice", "device.set_display", session_id=session_id, font_scale=1.5)
    mcp_farm.adb.phones[PIXEL].online = False
    released = await mcp_farm.ok("alice", "device.release", session_id=session_id)
    assert released == {"device_status": "maintenance"}


@pytest.mark.parametrize(
    "arguments",
    [{}, {"density": 10}, {"font_scale": 99.0}, {"font_scale": 0.0}],
)
async def test_set_display_rejects_empty_or_implausible_changes(
    mcp_farm: McpFarm, arguments: dict[str, object]
) -> None:
    session_id = await mcp_farm.reserve("alice")
    error = await mcp_farm.failed("alice", "device.set_display", session_id=session_id, **arguments)
    assert error["code"] == "invalid_request"
    assert mcp_farm.adb.phones[PIXEL].display.override_density is None


async def test_an_expired_lease_refuses_session_tools(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    mcp_farm.clock.advance(timedelta(minutes=16))
    error = await mcp_farm.failed(
        "alice", "device.set_display", session_id=session_id, font_scale=1.2
    )
    assert error["code"] == "lease_expired"
    assert error["details"] == {"session_id": session_id}


async def test_a_foreign_session_is_indistinguishable_from_a_missing_one(
    mcp_farm: McpFarm,
) -> None:
    session_id = await mcp_farm.reserve("alice")
    foreign = await mcp_farm.failed("bob", "device.release", session_id=session_id)
    missing = await mcp_farm.failed("bob", "device.release", session_id="sess-999")
    assert foreign["code"] == missing["code"] == "session_not_found"
    assert foreign["message"] == f"no session {session_id}"
    assert missing["message"] == "no session sess-999"
    assert foreign["details"] == {"session_id": session_id}
    assert missing["details"] == {"session_id": "sess-999"}
    assert "alice" not in str(foreign)
    still_alice = await mcp_farm.ok("alice", "device.release", session_id=session_id)
    assert still_alice == {"device_status": "available"}


async def test_denied_attempts_are_audited_the_same_for_foreign_and_missing_sessions(
    mcp_farm: McpFarm,
) -> None:
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.failed("bob", "device.release", session_id=session_id)
    await mcp_farm.failed("bob", "device.release", session_id="sess-999")
    async with (
        aiosqlite.connect(mcp_farm.db_path) as conn,
        conn.execute(
            "SELECT actor, action, details_json FROM audit_events WHERE actor = 'bob'"
        ) as cursor,
    ):
        rows = [tuple(row) for row in await cursor.fetchall()]
    assert rows == [("bob", "device.release.denied", '{"code": "session_not_found"}')] * 2


async def test_an_expiry_sweep_restores_display_settings_too(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.ok("alice", "device.set_display", session_id=session_id, font_scale=1.5)
    mcp_farm.clock.advance(timedelta(minutes=16))
    assert await mcp_farm.services.leases.sweep_expired() == [session_id]
    assert mcp_farm.adb.phones[PIXEL].display.font_scale == 1.0


async def test_a_reservation_that_cannot_be_audited_is_undone(mcp_farm: McpFarm) -> None:
    await mcp_farm.break_audit_log()
    error = await mcp_farm.failed(
        "alice", "device.reserve", strategy="explicit", device_id="dev-pixel_7"
    )
    assert error["code"] == "audit_unavailable"
    devices = await mcp_farm.services.registry.list_devices()
    assert {d.id: d.status.value for d in devices}["dev-pixel_7"] == "available"
