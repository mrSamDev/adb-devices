from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from devicefarm.automation.hierarchy import UiParseError
from devicefarm.automation.inspector import UiAutomatorInspector
from devicefarm.automation.selectors import AmbiguousSelectorError, Selector
from devicefarm.automation.service import (
    InvalidSwipeError,
    InvalidTextError,
    Point,
    PointOutsideScreenError,
    UiAutomation,
)
from devicefarm.contracts.errors import AdbCommandFailed
from devicefarm.contracts.models import Bounds, DisplaySize
from devicefarm.testing.fakes import FakeAdbClient, FakeAppAdapter, FakeClock
from tests.conftest import SAMPLE_PACKAGE, SERIALS

pytestmark = pytest.mark.integration

FIXTURES = Path(__file__).parents[1] / "fixtures" / "automation"
PIXEL = SERIALS["pixel_7"]
LOGIN_BUTTON_CENTRE = (540, 1872)


def _png(width: int, height: int) -> bytes:
    image = Image.new("RGB", (width, height), (0, 0, 255))
    image.paste((255, 0, 0), (96, 1800, 984, 1944))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def ui(fake_adb: FakeAdbClient, clock: FakeClock) -> UiAutomation:
    phone = fake_adb.phones[PIXEL]
    phone.ui_dump = (FIXTURES / "sample_app_login.xml").read_text()
    phone.screencap = _png(1080, 2400)
    adapter = FakeAppAdapter(SAMPLE_PACKAGE, "dfsample://{route}")
    return UiAutomation(fake_adb, UiAutomatorInspector(fake_adb, clock), adapter)


async def test_inspector_stamps_the_capture_with_the_injected_clock(
    fake_adb: FakeAdbClient, clock: FakeClock, ui: UiAutomation
) -> None:
    hierarchy = await UiAutomatorInspector(fake_adb, clock).inspect(PIXEL)
    assert hierarchy.captured_at == clock.now()
    assert hierarchy.root.bounds == Bounds(left=0, top=0, right=1080, bottom=2400)


async def test_hierarchy_json_lists_the_login_button(ui: UiAutomation) -> None:
    decoded = json.loads(await ui.hierarchy_json(PIXEL, max_nodes=100))
    texts = {n.get("test_id") for n in _flatten(decoded["nodes"])}
    assert "login_button" in texts


def _flatten(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    flat: list[dict[str, Any]] = []
    for node in nodes:
        flat.append(node)
        flat.extend(_flatten(node.get("children", [])))
    return flat


async def test_tap_by_test_id_taps_the_element_centre(
    ui: UiAutomation, fake_adb: FakeAdbClient
) -> None:
    await ui.tap(PIXEL, Selector(test_id="login_button"))
    assert fake_adb.phones[PIXEL].taps == [LOGIN_BUTTON_CENTRE]


async def test_tap_with_an_ambiguous_selector_taps_nothing(
    ui: UiAutomation, fake_adb: FakeAdbClient
) -> None:
    with pytest.raises(AmbiguousSelectorError):
        await ui.tap(PIXEL, Selector(text="Sign in"))
    assert fake_adb.phones[PIXEL].taps == []


async def test_tap_at_a_point_inside_the_screen(ui: UiAutomation, fake_adb: FakeAdbClient) -> None:
    await ui.tap(PIXEL, Point(x=1079, y=2399))
    assert fake_adb.phones[PIXEL].taps == [(1079, 2399)]


@pytest.mark.parametrize(("x", "y"), [(1080, 10), (10, 2400), (-1, 10), (10, -1), (5000, 5000)])
async def test_tap_outside_the_screen_is_rejected_and_nothing_is_sent(
    ui: UiAutomation, fake_adb: FakeAdbClient, x: int, y: int
) -> None:
    with pytest.raises(PointOutsideScreenError) as raised:
        await ui.tap(PIXEL, Point(x=x, y=y))
    assert raised.value.details["width"] == 1080
    assert fake_adb.phones[PIXEL].taps == []


async def test_bounds_follow_the_display_override(
    ui: UiAutomation, fake_adb: FakeAdbClient
) -> None:
    await fake_adb.set_display_size(PIXEL, DisplaySize(width=720, height=1600))
    with pytest.raises(PointOutsideScreenError):
        await ui.tap(PIXEL, Point(x=800, y=100))
    await ui.tap(PIXEL, Point(x=700, y=1500))
    assert fake_adb.phones[PIXEL].taps == [(700, 1500)]


async def test_tap_on_an_element_whose_centre_is_off_screen_is_rejected(
    ui: UiAutomation, fake_adb: FakeAdbClient
) -> None:
    await fake_adb.set_display_size(PIXEL, DisplaySize(width=1080, height=1800))
    with pytest.raises(PointOutsideScreenError):
        await ui.tap(PIXEL, Selector(test_id="login_button"))
    assert fake_adb.phones[PIXEL].taps == []


async def test_swipe_inside_the_screen(ui: UiAutomation, fake_adb: FakeAdbClient) -> None:
    await ui.swipe(PIXEL, Point(x=540, y=1800), Point(x=540, y=600), 300)
    assert fake_adb.phones[PIXEL].swipes == [((540, 1800), (540, 600), 300)]


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (Point(x=540, y=1800), Point(x=540, y=2400)),
        (Point(x=-5, y=1800), Point(x=540, y=600)),
    ],
)
async def test_swipe_leaving_the_screen_is_rejected_and_nothing_is_sent(
    ui: UiAutomation, fake_adb: FakeAdbClient, start: Point, end: Point
) -> None:
    with pytest.raises(PointOutsideScreenError):
        await ui.swipe(PIXEL, start, end, 300)
    assert fake_adb.phones[PIXEL].swipes == []


@pytest.mark.parametrize("duration", [0, -1, 10_001])
async def test_swipe_duration_outside_the_allowed_range_is_rejected(
    ui: UiAutomation, fake_adb: FakeAdbClient, duration: int
) -> None:
    with pytest.raises(InvalidSwipeError):
        await ui.swipe(PIXEL, Point(x=540, y=1800), Point(x=540, y=600), duration)
    assert fake_adb.phones[PIXEL].swipes == []


async def test_text_is_passed_through_unchanged_for_the_client_to_escape(
    ui: UiAutomation, fake_adb: FakeAdbClient
) -> None:
    await ui.input_text(PIXEL, "hello world; $(id) 'x'")
    assert fake_adb.phones[PIXEL].typed_text == ["hello world; $(id) 'x'"]


@pytest.mark.parametrize(
    "text",
    ["", "-rf", "a\nb", "tab\there", "café", "100%s off", "x" * 201, "\x00"],
)
async def test_untypeable_text_is_rejected_with_a_reason(
    ui: UiAutomation, fake_adb: FakeAdbClient, text: str
) -> None:
    with pytest.raises(InvalidTextError):
        await ui.input_text(PIXEL, text)
    assert fake_adb.phones[PIXEL].typed_text == []


async def test_back_is_sent(ui: UiAutomation, fake_adb: FakeAdbClient) -> None:
    await ui.press_back(PIXEL)
    assert fake_adb.phones[PIXEL].back_presses == 1


async def test_full_screenshot_is_the_device_png(ui: UiAutomation) -> None:
    png = await ui.screenshot(PIXEL, None)
    assert Image.open(BytesIO(png)).size == (1080, 2400)


async def test_screenshot_of_an_element_is_cropped_to_its_bounds(ui: UiAutomation) -> None:
    png = await ui.screenshot(PIXEL, Selector(test_id="login_button"))
    cropped = Image.open(BytesIO(png)).convert("RGB")
    assert cropped.size == (888, 144)
    assert cropped.getcolors() == [(888 * 144, (255, 0, 0))]


async def test_dump_without_a_hierarchy_is_a_typed_error(
    ui: UiAutomation, fake_adb: FakeAdbClient
) -> None:
    fake_adb.phones[PIXEL].ui_dump = '<hierarchy rotation="0"></hierarchy>'
    with pytest.raises(UiParseError):
        await ui.hierarchy_json(PIXEL, max_nodes=10)


async def test_offline_phone_fails_with_the_adb_error(
    ui: UiAutomation, fake_adb: FakeAdbClient
) -> None:
    fake_adb.phones[PIXEL].online = False
    with pytest.raises(AdbCommandFailed):
        await ui.tap(PIXEL, Point(x=1, y=1))
