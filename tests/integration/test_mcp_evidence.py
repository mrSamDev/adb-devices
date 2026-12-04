from __future__ import annotations

import json

import pytest

from devicefarm.contracts.models import ArtifactMeta
from devicefarm.contracts.states import ArtifactKind
from tests.conftest import SERIALS
from tests.integration.mcp_farm import McpFarm, screen_png, screen_png_with_dot

pytestmark = pytest.mark.integration

PIXEL = SERIALS["pixel_7"]
LOG = (
    "12-04 10:15:02.114  4120  4120 I ActivityManager: Start proc 4120:org.example.dfsample\n"
    "12-04 10:15:03.871  4120  4120 E AndroidRuntime: FATAL EXCEPTION: main\n"
    "12-04 10:15:04.001  4120  4120 D Auth: login for user@example.com\n"
)


async def _session_with_app(farm: McpFarm, caller: str = "alice") -> str:
    session_id = await farm.reserve(caller)
    await farm.install_build(caller, session_id)
    return session_id


async def _log_text(farm: McpFarm, session_id: str, **arguments: object) -> dict[str, object]:
    return await farm.ok("alice", "diag.logs", session_id=session_id, **arguments)


async def test_logs_are_redacted_and_marked_untrusted(mcp_farm: McpFarm) -> None:
    mcp_farm.adb.phones[PIXEL].logcat = LOG
    session_id = await mcp_farm.reserve("alice")
    logs = await _log_text(mcp_farm, session_id)
    assert "user@example.com" not in str(logs["text"])
    assert "FATAL EXCEPTION" in str(logs["text"])
    assert logs["untrusted_text"] is True
    assert logs["truncated"] is False


async def test_logs_filter_by_tag(mcp_farm: McpFarm) -> None:
    mcp_farm.adb.phones[PIXEL].logcat = LOG
    session_id = await mcp_farm.reserve("alice")
    logs = await _log_text(mcp_farm, session_id, tags=["ActivityManager"])
    assert str(logs["text"]).count("\n") == 1
    assert "Start proc" in str(logs["text"])


async def test_logs_are_capped_in_size(mcp_farm: McpFarm) -> None:
    mcp_farm.adb.phones[PIXEL].logcat = LOG
    session_id = await mcp_farm.reserve("alice")
    logs = await _log_text(mcp_farm, session_id, max_bytes=100)
    assert len(str(logs["text"]).encode()) <= 100
    assert logs["truncated"] is True


@pytest.mark.parametrize(
    "arguments",
    [
        {"max_bytes": 0},
        {"max_bytes": 10**9},
        {"since": "2026-12-04T09:00:00"},
        {"tags": ["a"] * 50},
    ],
)
async def test_logs_reject_unbounded_or_ambiguous_arguments(
    mcp_farm: McpFarm, arguments: dict[str, object]
) -> None:
    session_id = await mcp_farm.reserve("alice")
    error = await mcp_farm.failed("alice", "diag.logs", session_id=session_id, **arguments)
    assert error["code"] == "invalid_request"


async def test_crash_info_lists_markers_from_the_log(mcp_farm: McpFarm) -> None:
    mcp_farm.adb.phones[PIXEL].logcat = LOG
    session_id = await _session_with_app(mcp_farm)
    info = await mcp_farm.ok("alice", "diag.crash_info", session_id=session_id)
    assert [(e["kind"], e["line_number"]) for e in info["events"]] == [("crash", 2)]
    assert info["untrusted_text"] is True


async def test_crash_info_needs_the_installed_app_for_its_framework(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    error = await mcp_farm.failed("alice", "diag.crash_info", session_id=session_id)
    assert error["code"] == "no_app_installed"


async def _screenshot(farm: McpFarm, session_id: str) -> str:
    result = await farm.call("alice", "ui.screenshot", session_id=session_id)
    return str(json.loads(result.content[-1].text)["artifact_id"])  # type: ignore[union-attr]


async def test_compare_reports_changed_pixels_outside_the_mask(mcp_farm: McpFarm) -> None:
    session_id = await _session_with_app(mcp_farm)
    before = await _screenshot(mcp_farm, session_id)
    same = await _screenshot(mcp_farm, session_id)
    unchanged = await mcp_farm.ok("alice", "evidence.compare", before_id=before, after_id=same)
    assert unchanged["changed_pixels"] == 0
    assert unchanged["changed_area"] is None

    mcp_farm.adb.phones[PIXEL].screencap = screen_png_with_dot()
    after = await _screenshot(mcp_farm, session_id)
    diff = await mcp_farm.ok("alice", "evidence.compare", before_id=before, after_id=after)
    assert diff["changed_pixels"] == 100
    assert diff["changed_area"] == {"left": 10, "top": 100, "right": 20, "bottom": 110}
    masked = await mcp_farm.ok(
        "alice", "evidence.compare", before_id=before, after_id=after, status_bar_px=200
    )
    assert masked["changed_pixels"] == 0


async def test_compare_refuses_screenshots_of_different_sizes(mcp_farm: McpFarm) -> None:
    session_id = await _session_with_app(mcp_farm)
    first = await _screenshot(mcp_farm, session_id)
    mcp_farm.adb.phones[PIXEL].screencap = screen_png(540, 1200)
    second = await _screenshot(mcp_farm, session_id)
    error = await mcp_farm.failed("alice", "evidence.compare", before_id=first, after_id=second)
    assert error["code"] == "screenshot_size_mismatch"


async def test_compare_refuses_another_callers_artifact_like_a_missing_one(
    mcp_farm: McpFarm,
) -> None:
    session_id = await _session_with_app(mcp_farm)
    mine = await _screenshot(mcp_farm, session_id)
    foreign = await mcp_farm.failed("bob", "evidence.compare", before_id=mine, after_id=mine)
    missing = await mcp_farm.failed("bob", "evidence.compare", before_id="art-9999", after_id=mine)
    assert foreign["code"] == missing["code"] == "artifact_not_found"
    assert foreign["details"].keys() == missing["details"].keys() == {"artifact_id"}
    assert foreign["message"].replace(mine, "X") == missing["message"].replace("art-9999", "X")


async def test_compare_refuses_an_artifact_that_is_not_a_screenshot(mcp_farm: McpFarm) -> None:
    session_id = await _session_with_app(mcp_farm)
    shot = await _screenshot(mcp_farm, session_id)
    log = await mcp_farm.artifacts.put(
        b"text",
        ArtifactMeta(
            kind=ArtifactKind.LOGCAT,
            media_type="text/plain",
            build_id="build-1",
            commit_sha="d" * 40,
        ),
    )
    error = await mcp_farm.failed("alice", "evidence.compare", before_id=shot, after_id=log.id)
    assert error["code"] == "invalid_request"
