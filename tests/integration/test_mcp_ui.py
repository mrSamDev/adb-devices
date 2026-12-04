from __future__ import annotations

import base64
import json
from io import BytesIO

import pytest
from PIL import Image

from devicefarm.contracts.errors import AdbCommandFailed, AdbTimeout
from devicefarm.mcp import ui
from tests.conftest import SERIALS
from tests.integration.mcp_farm import SHA, McpFarm, image_blocks, screen_png

pytestmark = pytest.mark.integration

PIXEL = SERIALS["pixel_7"]
LOGIN_BUTTON_CENTRE = (540, 1872)


async def _session_with_app(farm: McpFarm, caller: str = "alice") -> str:
    session_id = await farm.reserve(caller)
    await farm.install_build(caller, session_id)
    return session_id


async def test_open_route_fires_the_adapters_uri_for_the_installed_app(mcp_farm: McpFarm) -> None:
    session_id = await _session_with_app(mcp_farm)
    await mcp_farm.ok("alice", "ui.open_route", session_id=session_id, route="profile")
    assert mcp_farm.adb.phones[PIXEL].opened_uris == ["dfsample://profile"]


@pytest.mark.parametrize("route", ["a b", "x$(id)", "r" * 201, ""])
async def test_open_route_rejects_a_route_that_would_not_be_a_plain_uri(
    mcp_farm: McpFarm, route: str
) -> None:
    session_id = await _session_with_app(mcp_farm)
    error = await mcp_farm.failed("alice", "ui.open_route", session_id=session_id, route=route)
    assert error["code"] == "invalid_request"
    assert mcp_farm.adb.phones[PIXEL].opened_uris == []


async def test_open_route_needs_an_installed_app(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    error = await mcp_farm.failed("alice", "ui.open_route", session_id=session_id, route="home")
    assert error["code"] == "no_app_installed"


async def test_screenshot_returns_image_content_and_an_artifact_tied_to_the_build(
    mcp_farm: McpFarm,
) -> None:
    session_id = await _session_with_app(mcp_farm)
    result = await mcp_farm.call(
        "alice", "ui.screenshot", session_id=session_id, label="login screen"
    )
    assert not result.is_error
    (image,) = image_blocks(result)
    assert image.mime_type == "image/png"
    assert base64.b64decode(image.data) == screen_png()
    body = json.loads(result.content[-1].text)  # type: ignore[union-attr]
    record = await mcp_farm.artifacts.record(body["artifact_id"])
    assert (record.meta.build_id, record.meta.commit_sha) == ("build-1", SHA)
    assert (record.meta.session_id, record.meta.label) == (session_id, "login screen")
    assert await mcp_farm.artifacts.get(body["artifact_id"]) == screen_png()


async def test_screenshot_can_be_cropped_to_an_element(mcp_farm: McpFarm) -> None:
    session_id = await _session_with_app(mcp_farm)
    result = await mcp_farm.call(
        "alice", "ui.screenshot", session_id=session_id, crop_to={"test_id": "login_button"}
    )
    (image,) = image_blocks(result)
    assert Image.open(BytesIO(base64.b64decode(image.data))).size == (888, 144)


async def test_screenshot_needs_an_installed_app_because_artifacts_carry_a_build(
    mcp_farm: McpFarm,
) -> None:
    session_id = await mcp_farm.reserve("alice")
    error = await mcp_farm.failed("alice", "ui.screenshot", session_id=session_id)
    assert error["code"] == "no_app_installed"


@pytest.mark.parametrize("label", ["", "two\nlines", "x" * 101])
async def test_screenshot_rejects_a_label_that_is_not_one_short_printable_line(
    mcp_farm: McpFarm, label: str
) -> None:
    session_id = await _session_with_app(mcp_farm)
    error = await mcp_farm.failed("alice", "ui.screenshot", session_id=session_id, label=label)
    assert error["code"] == "invalid_request"


async def test_inspect_returns_compact_json_marked_untrusted(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    result = await mcp_farm.call("alice", "ui.inspect", session_id=session_id)
    body = json.loads(result.content[0].text)  # type: ignore[union-attr]
    assert body["untrusted_text"] is True
    assert "login_button" in json.dumps(body)


async def test_inspect_respects_the_node_limit(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    result = await mcp_farm.call("alice", "ui.inspect", session_id=session_id, max_nodes=1)
    assert json.loads(result.content[0].text)["truncated"] is True  # type: ignore[union-attr]


@pytest.mark.parametrize("max_nodes", [0, ui.MAX_INSPECT_NODES + 1])
async def test_inspect_rejects_a_node_limit_outside_the_bounds(
    mcp_farm: McpFarm, max_nodes: int
) -> None:
    session_id = await mcp_farm.reserve("alice")
    error = await mcp_farm.failed("alice", "ui.inspect", session_id=session_id, max_nodes=max_nodes)
    assert error["code"] == "invalid_request"


async def test_inspect_refuses_output_over_the_size_cap(
    mcp_farm: McpFarm, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ui, "MAX_INSPECT_CHARS", 100)
    session_id = await mcp_farm.reserve("alice")
    error = await mcp_farm.failed("alice", "ui.inspect", session_id=session_id)
    assert error["code"] == "hierarchy_too_large"
    assert "max_nodes" in error["message"]


async def test_tap_by_test_id_taps_the_element_centre(mcp_farm: McpFarm) -> None:
    session_id = await _session_with_app(mcp_farm)
    await mcp_farm.ok("alice", "ui.tap", session_id=session_id, target={"test_id": "login_button"})
    assert mcp_farm.adb.phones[PIXEL].taps == [LOGIN_BUTTON_CENTRE]


async def test_tap_by_point_taps_that_point(mcp_farm: McpFarm) -> None:
    session_id = await _session_with_app(mcp_farm)
    await mcp_farm.ok("alice", "ui.tap", session_id=session_id, target={"x": 10, "y": 20})
    assert mcp_farm.adb.phones[PIXEL].taps == [(10, 20)]


async def test_tap_outside_the_screen_is_refused_and_sends_nothing(mcp_farm: McpFarm) -> None:
    session_id = await _session_with_app(mcp_farm)
    error = await mcp_farm.failed(
        "alice", "ui.tap", session_id=session_id, target={"x": 5000, "y": 5}
    )
    assert error["code"] == "point_outside_screen"
    assert mcp_farm.adb.phones[PIXEL].taps == []


async def test_tap_on_an_ambiguous_selector_sends_nothing(mcp_farm: McpFarm) -> None:
    session_id = await _session_with_app(mcp_farm)
    error = await mcp_farm.failed(
        "alice", "ui.tap", session_id=session_id, target={"text": "Sign in"}
    )
    assert error["code"] == "ambiguous_selector"
    assert mcp_farm.adb.phones[PIXEL].taps == []


@pytest.mark.parametrize("target", [{}, {"x": 1, "y": 2, "test_id": "a"}, {"command": "id"}])
async def test_tap_rejects_a_target_that_is_neither_selector_nor_point(
    mcp_farm: McpFarm, target: dict[str, object]
) -> None:
    session_id = await _session_with_app(mcp_farm)
    error = await mcp_farm.failed("alice", "ui.tap", session_id=session_id, target=target)
    assert error["code"] == "invalid_request"
    assert mcp_farm.adb.phones[PIXEL].taps == []


async def test_swipe_sends_the_validated_points_and_duration(mcp_farm: McpFarm) -> None:
    session_id = await _session_with_app(mcp_farm)
    await mcp_farm.ok(
        "alice",
        "ui.swipe",
        session_id=session_id,
        start={"x": 100, "y": 1500},
        end={"x": 100, "y": 500},
        duration_ms=250,
    )
    assert mcp_farm.adb.phones[PIXEL].swipes == [((100, 1500), (100, 500), 250)]


async def test_swipe_with_a_zero_duration_is_refused(mcp_farm: McpFarm) -> None:
    session_id = await _session_with_app(mcp_farm)
    error = await mcp_farm.failed(
        "alice",
        "ui.swipe",
        session_id=session_id,
        start={"x": 1, "y": 1},
        end={"x": 2, "y": 2},
        duration_ms=0,
    )
    assert error["code"] == "invalid_request"
    assert mcp_farm.adb.phones[PIXEL].swipes == []


async def test_enter_text_types_printable_ascii(mcp_farm: McpFarm) -> None:
    session_id = await _session_with_app(mcp_farm)
    await mcp_farm.ok("alice", "ui.enter_text", session_id=session_id, text="hello world")
    assert mcp_farm.adb.phones[PIXEL].typed_text == ["hello world"]


@pytest.mark.parametrize("text", ["50%", "-rf", "café", "x" * 5000])
async def test_enter_text_refuses_text_the_phone_cannot_type_safely(
    mcp_farm: McpFarm, text: str
) -> None:
    session_id = await _session_with_app(mcp_farm)
    error = await mcp_farm.failed("alice", "ui.enter_text", session_id=session_id, text=text)
    assert error["code"] in {"invalid_text", "invalid_request"}
    assert mcp_farm.adb.phones[PIXEL].typed_text == []


async def test_press_back_sends_the_back_key(mcp_farm: McpFarm) -> None:
    session_id = await _session_with_app(mcp_farm)
    await mcp_farm.ok("alice", "ui.press_back", session_id=session_id)
    assert mcp_farm.adb.phones[PIXEL].back_presses == 1


async def test_wait_for_reports_an_element_that_is_on_screen(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    found = await mcp_farm.ok(
        "alice", "ui.wait_for", session_id=session_id, target={"test_id": "login_button"}
    )
    assert found == {"attempts": 1, "matches": 1}


async def test_wait_for_gives_up_after_the_attempt_limit(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    error = await mcp_farm.failed(
        "alice",
        "ui.wait_for",
        session_id=session_id,
        target={"test_id": "never_there"},
        max_attempts=3,
    )
    assert error["code"] == "wait_timed_out"
    assert error["details"] == {"session_id": session_id, "attempts": 3}


@pytest.mark.parametrize("attempts", [0, ui.MAX_WAIT_ATTEMPTS + 1])
async def test_wait_for_rejects_an_attempt_limit_outside_the_bounds(
    mcp_farm: McpFarm, attempts: int
) -> None:
    session_id = await mcp_farm.reserve("alice")
    error = await mcp_farm.failed(
        "alice",
        "ui.wait_for",
        session_id=session_id,
        target={"test_id": "x"},
        max_attempts=attempts,
    )
    assert error["code"] == "invalid_request"


async def test_input_is_refused_when_another_app_is_in_front(mcp_farm: McpFarm) -> None:
    session_id = await _session_with_app(mcp_farm)
    mcp_farm.foreground.shown[PIXEL] = "com.android.launcher"
    phone = mcp_farm.adb.phones[PIXEL]
    calls = {
        "ui.tap": {"target": {"x": 1, "y": 1}},
        "ui.swipe": {"start": {"x": 1, "y": 1}, "end": {"x": 2, "y": 2}},
        "ui.enter_text": {"text": "hi"},
        "ui.press_back": {},
    }
    for tool, arguments in calls.items():
        error = await mcp_farm.failed("alice", tool, session_id=session_id, **arguments)
        assert error["code"] == "app_not_in_foreground", tool
        assert error["details"] == {"session_id": session_id}
        assert "launcher" not in str(error)
    assert (phone.taps, phone.swipes, phone.typed_text, phone.back_presses) == ([], [], [], 0)


async def test_input_is_refused_when_nothing_is_in_front(mcp_farm: McpFarm) -> None:
    session_id = await _session_with_app(mcp_farm)
    mcp_farm.foreground.shown[PIXEL] = None
    error = await mcp_farm.failed("alice", "ui.press_back", session_id=session_id)
    assert error["code"] == "app_not_in_foreground"


async def test_input_needs_an_installed_app(mcp_farm: McpFarm) -> None:
    session_id = await mcp_farm.reserve("alice")
    error = await mcp_farm.failed("alice", "ui.tap", session_id=session_id, target={"x": 1, "y": 1})
    assert error["code"] == "no_app_installed"


async def test_error_details_do_not_carry_adb_serials(mcp_farm: McpFarm) -> None:
    session_id = await _session_with_app(mcp_farm)
    error = await mcp_farm.failed(
        "alice", "ui.tap", session_id=session_id, target={"x": 5000, "y": 5}
    )
    assert error["code"] == "point_outside_screen"
    assert "serial" not in error["details"]
    assert PIXEL not in str(error)


async def test_an_oversized_screenshot_is_refused_with_advice_and_not_stored(
    mcp_farm: McpFarm, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ui, "MAX_INLINE_IMAGE_BYTES", 100)
    session_id = await _session_with_app(mcp_farm)
    error = await mcp_farm.failed("alice", "ui.screenshot", session_id=session_id)
    assert error["code"] == "screenshot_too_large"
    assert "crop_to" in error["message"]
    assert mcp_farm.artifacts._records == {}  # the fake has no listing


async def test_screenshots_are_limited_per_session(
    mcp_farm: McpFarm, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ui, "MAX_SCREENSHOTS_PER_SESSION", 2)
    session_id = await _session_with_app(mcp_farm)
    for _ in range(2):
        result = await mcp_farm.call("alice", "ui.screenshot", session_id=session_id)
        assert not result.is_error
    error = await mcp_farm.failed("alice", "ui.screenshot", session_id=session_id)
    assert error["code"] == "artifact_quota_exceeded"
    assert len(mcp_farm.artifacts._records) == 2  # the fake has no listing


async def test_screenshot_bytes_are_limited_per_session(
    mcp_farm: McpFarm, monkeypatch: pytest.MonkeyPatch
) -> None:
    size = len(screen_png())
    monkeypatch.setattr(ui, "MAX_SCREENSHOT_BYTES_PER_SESSION", size + 1)
    session_id = await _session_with_app(mcp_farm)
    assert not (await mcp_farm.call("alice", "ui.screenshot", session_id=session_id)).is_error
    error = await mcp_farm.failed("alice", "ui.screenshot", session_id=session_id)
    assert error["code"] == "artifact_quota_exceeded"


async def test_adb_failure_messages_name_neither_serials_nor_host_paths(
    mcp_farm: McpFarm, caplog: pytest.LogCaptureFixture
) -> None:
    session_id = await _session_with_app(mcp_farm)

    async def failing(*_: object) -> None:
        raise AdbCommandFailed(
            f"install of /srv/apk_root/b-1/app.apk failed on {PIXEL}: adb at /opt/adb exit 1",
            {"serial": PIXEL, "apk": "/srv/apk_root/b-1/app.apk"},
        )

    async def timing_out(*_: object) -> None:
        raise AdbTimeout(
            f"adb on {PIXEL} timed out; stderr: device {PIXEL} busy", {"serial": PIXEL}
        )

    mcp_farm.adb.press_back = failing  # type: ignore[method-assign]
    mcp_farm.adb.tap = timing_out  # type: ignore[method-assign]
    with caplog.at_level("WARNING", logger="devicefarm.mcp.errors"):
        failed = await mcp_farm.failed("alice", "ui.press_back", session_id=session_id)
        timed_out = await mcp_farm.failed(
            "alice", "ui.tap", session_id=session_id, target={"x": 1, "y": 1}
        )
    assert (failed["code"], timed_out["code"]) == ("adb_command_failed", "adb_timeout")
    for error in (failed, timed_out):
        assert PIXEL not in str(error)
        assert "/srv" not in str(error)
        assert "/opt" not in str(error)
    logged = [r for r in caplog.records if r.name == "devicefarm.mcp.errors"]
    assert [r.session_id for r in logged] == [session_id, session_id]  # type: ignore[attr-defined]
