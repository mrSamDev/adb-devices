from __future__ import annotations

import asyncio
from datetime import timedelta

import aiosqlite
import pytest

from devicefarm.contracts.ids import JobId, SessionId
from devicefarm.mcp.services import ResetMode
from tests.conftest import SAMPLE_PACKAGE, SERIALS
from tests.integration.mcp_farm import SECOND_PACKAGE, SHA, McpFarm

pytestmark = pytest.mark.integration

PIXEL = SERIALS["pixel_7"]
SOURCE = {
    "framework": "prebuilt",
    "commit_sha": SHA,
    "worktree": "/srv/worktrees/app",
    "timeout_seconds": 60,
}


async def test_build_returns_ids_and_get_build_reports_the_manifest(mcp_farm: McpFarm) -> None:
    accepted = await mcp_farm.ok("alice", "app.build", source=SOURCE)
    await mcp_farm.runner.join()
    build = await mcp_farm.ok("alice", "app.get_build", build_id=accepted["build_id"])
    assert build["job"]["state"] == "succeeded"
    assert build["commit_sha"] == SHA
    assert build["manifest"]["package_id"] == SAMPLE_PACKAGE
    assert "apk_path" not in build
    assert set(build["job"]) == {
        "id",
        "state",
        "created_at",
        "started_at",
        "finished_at",
        "error_code",
        "error_message",
    }


async def test_build_rejects_a_source_with_extra_fields_such_as_a_command(
    mcp_farm: McpFarm,
) -> None:
    error = await mcp_farm.failed("alice", "app.build", source={**SOURCE, "command": "id"})
    assert error["code"] == "invalid_request"
    assert error["details"] == {"fields": "source.command"}


async def test_build_rejects_a_bad_commit_sha(mcp_farm: McpFarm) -> None:
    error = await mcp_farm.failed("alice", "app.build", source={**SOURCE, "commit_sha": "main"})
    assert error["code"] == "invalid_request"
    assert "main" not in error["message"]


async def test_another_callers_build_looks_like_a_missing_one(mcp_farm: McpFarm) -> None:
    accepted = await mcp_farm.ok("alice", "app.build", source=SOURCE)
    foreign = await mcp_farm.failed("bob", "app.get_build", build_id=accepted["build_id"])
    missing = await mcp_farm.failed("bob", "app.get_build", build_id="build-999")
    assert foreign["code"] == missing["code"] == "build_not_found"
    assert foreign["details"].keys() == missing["details"].keys() == {"build_id"}
    assert foreign["message"].replace(accepted["build_id"], "X") == missing["message"].replace(
        "build-999", "X"
    )


async def test_install_puts_the_built_package_on_the_phone(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    build_id = await mcp_farm.install_build("alice", session_id)
    assert SAMPLE_PACKAGE in mcp_farm.adb.phones[PIXEL].installed_packages
    assert mcp_farm.services.records.installed[PIXEL].build_id == build_id


async def test_install_refuses_another_callers_build(mcp_farm: McpFarm) -> None:
    accepted = await mcp_farm.ok("alice", "app.build", source=SOURCE)
    await mcp_farm.runner.join()
    session_id = await mcp_farm.reserve("bob")
    error = await mcp_farm.failed(
        "bob", "app.install", session_id=session_id, build_id=accepted["build_id"]
    )
    assert error["code"] == "build_not_found"
    assert mcp_farm.adb.phones[PIXEL].installed_packages == set()


async def test_install_refuses_a_build_that_has_not_finished(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.runner.join()
    # Armed before the submit: the worker may otherwise finish the build before install runs.
    mcp_farm.held.hold()
    accepted = await mcp_farm.ok(
        "alice",
        "app.build",
        source={
            "framework": "android-native",
            "commit_sha": SHA,
            "worktree": "/srv/worktrees/app",
            "timeout_seconds": 60,
        },
    )
    await mcp_farm.held.started.wait()
    error = await mcp_farm.failed(
        "alice", "app.install", session_id=session_id, build_id=accepted["build_id"]
    )
    assert error["code"] == "build_not_found"
    assert "poll app.get_build" in error["message"]
    mcp_farm.held.release.set()


@pytest.mark.parametrize("tool", ["app.launch", "app.stop"])
async def test_launch_and_stop_need_an_installed_app(mcp_farm: McpFarm, tool: str) -> None:
    session_id = await mcp_farm.reserve("alice")
    error = await mcp_farm.failed("alice", tool, session_id=session_id)
    assert error["code"] == "no_app_installed"


async def test_launch_then_stop_changes_the_running_app(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.install_build("alice", session_id)
    await mcp_farm.ok("alice", "app.launch", session_id=session_id)
    assert mcp_farm.adb.phones[PIXEL].running_packages == {SAMPLE_PACKAGE}
    await mcp_farm.ok("alice", "app.stop", session_id=session_id)
    assert mcp_farm.adb.phones[PIXEL].running_packages == set()


async def test_reset_clear_data_is_allowed_by_policy(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.install_build("alice", session_id)
    await mcp_farm.ok("alice", "app.reset", session_id=session_id, mode="clear_data")
    assert mcp_farm.adb.phones[PIXEL].cleared_packages == [SAMPLE_PACKAGE]


async def test_reset_uninstall_is_refused_by_policy(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.install_build("alice", session_id)
    error = await mcp_farm.failed("alice", "app.reset", session_id=session_id, mode="uninstall")
    assert error["code"] == "reset_not_allowed"
    assert error["details"] == {"mode": "uninstall"}
    assert SAMPLE_PACKAGE in mcp_farm.adb.phones[PIXEL].installed_packages


async def test_reset_with_an_unknown_mode_is_an_invalid_request(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    error = await mcp_farm.failed("alice", "app.reset", session_id=session_id, mode="rm -rf /")
    assert error["code"] == "invalid_request"
    assert "rm -rf" not in str(error)


async def test_release_clears_the_installed_apps_data(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.install_build("alice", session_id)
    await mcp_farm.ok("alice", "device.release", session_id=session_id)
    assert mcp_farm.adb.phones[PIXEL].cleared_packages == [SAMPLE_PACKAGE]
    assert PIXEL not in mcp_farm.services.records.installed


async def test_a_failed_clear_on_release_sends_the_phone_to_maintenance(
    mcp_farm: McpFarm,
) -> None:
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.install_build("alice", session_id)
    mcp_farm.adb.phones[PIXEL].installed_packages.clear()
    released = await mcp_farm.ok("alice", "device.release", session_id=session_id)
    assert released == {"device_status": "maintenance"}
    assert mcp_farm.services.records.installed_packages[PIXEL] == {SAMPLE_PACKAGE}


async def test_every_package_installed_in_a_session_is_cleared_on_release(
    mcp_farm: McpFarm,
) -> None:
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.install_build("alice", session_id)
    await mcp_farm.install_build("alice", session_id, framework="android-native")
    await mcp_farm.ok("alice", "device.release", session_id=session_id)
    assert sorted(mcp_farm.adb.phones[PIXEL].cleared_packages) == [SAMPLE_PACKAGE, SECOND_PACKAGE]
    assert mcp_farm.services.records.installed_packages == {}


async def test_an_expiry_sweep_clears_app_data_too(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.install_build("alice", session_id)
    mcp_farm.clock.advance(timedelta(minutes=16))
    assert await mcp_farm.services.leases.sweep_expired() == [session_id]
    assert mcp_farm.adb.phones[PIXEL].cleared_packages == [SAMPLE_PACKAGE]


async def test_a_release_cancelled_during_the_clear_still_ends_in_maintenance(
    mcp_farm: McpFarm,
) -> None:
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.install_build("alice", session_id)
    started = asyncio.Event()

    async def hang(serial: object, package_id: object) -> None:
        started.set()
        await asyncio.Event().wait()

    mcp_farm.adb.clear_data = hang  # type: ignore[method-assign]
    release = asyncio.create_task(mcp_farm.services.leases.release(SessionId(session_id)))
    await started.wait()
    release.cancel()
    with pytest.raises(asyncio.CancelledError):
        await release
    devices = await mcp_farm.services.registry.list_devices()
    assert {d.id: d.status.value for d in devices}["dev-pixel_7"] == "maintenance"


async def test_uninstall_reset_forgets_the_package_when_the_policy_allows_it(
    mcp_farm: McpFarm,
) -> None:
    object.__setattr__(mcp_farm.services, "reset_modes", frozenset(ResetMode))
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.install_build("alice", session_id)
    await mcp_farm.ok("alice", "app.reset", session_id=session_id, mode="uninstall")
    assert SAMPLE_PACKAGE not in mcp_farm.adb.phones[PIXEL].installed_packages
    assert mcp_farm.services.records.installed_packages[PIXEL] == set()
    assert PIXEL not in mcp_farm.services.records.installed


async def test_install_audit_row_names_the_build(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    build_id = await mcp_farm.install_build("alice", session_id)
    rows = await _audit_rows(mcp_farm, "app.install")
    assert rows == [("alice", "app.install", session_id, build_id)]


async def test_a_build_that_cannot_be_audited_is_cancelled(mcp_farm: McpFarm) -> None:
    await mcp_farm.break_audit_log()
    error = await mcp_farm.failed("alice", "app.build", source=SOURCE)
    assert error["code"] == "audit_unavailable"
    job = await mcp_farm.services.jobs.get_job(JobId("job-1"), "alice")
    assert job.state.value == "cancelled"


async def _audit_rows(farm: McpFarm, action: str) -> list[tuple[object, ...]]:
    async with (
        aiosqlite.connect(farm.db_path) as conn,
        conn.execute(
            "SELECT actor, action, session_id, build_id FROM audit_events WHERE action = ?",
            (action,),
        ) as cursor,
    ):
        return [tuple(row) for row in await cursor.fetchall()]
