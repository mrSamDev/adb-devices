from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from devicefarm.adb.parsers import parse_devices_l, parse_getprop, parse_identity
from devicefarm.automation.foreground import foreground_package_of
from devicefarm.automation.hierarchy import parse_ui_xml
from devicefarm.contracts.errors import AdbParseError
from devicefarm.diagnostics.logcat import THREADTIME
from devicefarm.ios.parsers import (
    Simulator,
    foreground_bundles,
    parse_booted,
    parse_scale,
    render_devices_l,
    render_getprop,
    render_threadtime,
    render_ui_xml,
)
from tests.unit.ios.fakes import UDID, fixture

pytestmark = pytest.mark.unit

NOW = datetime(2026, 1, 1, tzinfo=UTC)
PHONE = Simulator(udid=UDID, model="iPhone 16", ios_major=18)
FRAME = {"x": 0, "y": 0, "width": 100.5, "height": 50}


def element(**fields: object) -> dict[str, object]:
    return {"frame": FRAME, **fields}


def record(message: str, **fields: object) -> str:
    entry = {
        "eventType": "logEvent",
        "messageType": "Error",
        "timestamp": "2026-12-28 18:33:36.717255+0530",
        "eventMessage": message,
        "processID": 42,
        "threadID": 7,
        "processImagePath": "/x/MyApp.app/MyApp",
        **fields,
    }
    return json.dumps(entry, ensure_ascii=False)


def test_recorded_listing_becomes_an_adb_listing_with_identity() -> None:
    simulators = parse_booted(fixture("list_booted.json"))
    assert simulators == [PHONE]
    listing = parse_devices_l(render_devices_l(simulators))
    assert [(d.serial, d.model) for d in listing.devices] == [(UDID, "iPhone_16")]
    identity = parse_identity(parse_getprop(render_getprop(PHONE, "arm64")))
    assert (identity.hardware_serial, identity.model, identity.manufacturer) == (
        UDID,
        "iPhone 16",
        "Apple",
    )
    assert (identity.api_level, identity.abi) == (18, "arm64")


def test_shutdown_and_non_ios_simulators_are_ignored() -> None:
    device = {"udid": "u", "deviceTypeIdentifier": "t", "state": "Booted"}
    listing = {
        "devices": {
            "com.apple.CoreSimulator.SimRuntime.watchOS-11-0": [device],
            "com.apple.CoreSimulator.SimRuntime.tvOS-18-0": [device],
            "com.apple.CoreSimulator.SimRuntime.iOS-18-0": [{**device, "state": "Shutdown"}],
        }
    }
    assert parse_booted(json.dumps(listing)) == []


@pytest.mark.parametrize("text", ["", "[]", '{"devices": 3}'])
def test_unreadable_listing_is_an_error(text: str) -> None:
    with pytest.raises(AdbParseError):
        parse_booted(text)


@pytest.mark.parametrize("text", ["", "abc", "0", "5", "nan"])
def test_implausible_scale_is_refused(text: str) -> None:
    with pytest.raises(AdbParseError):
        parse_scale(text)


def test_recorded_launchctl_list_maps_only_app_jobs() -> None:
    assert foreground_bundles(fixture("launchctl_list.txt")) == {
        83717: "com.apple.family",
        83833: "com.apple.mobilecal",
        83723: "com.apple.Spotlight",
        83709: "com.apple.chrono.WidgetRenderer-Default",
    }


def test_bundle_ids_with_underscores_are_recognised() -> None:
    assert foreground_bundles("5\t0\tUIKitApplication:com.a.my_app[1][2]") == {5: "com.a.my_app"}


def test_ui_tree_is_uiautomator_xml_in_pixels() -> None:
    root = element(
        type="Application",
        pid=5,
        children=[
            element(type="Button", AXUniqueId="save", AXLabel="Save", enabled=False),
            element(type="TextField", AXLabel="Name", AXValue=0),
        ],
    )
    xml = render_ui_xml(json.dumps([root]), {5: "com.a.app"}, 3.0)
    assert foreground_package_of(xml) == "com.a.app"
    app = parse_ui_xml(xml, NOW).root
    button, field = app.children
    assert (app.bounds.right, app.bounds.bottom) == (302, 150)
    assert (button.resource_id, button.text, button.content_desc) == ("save", "Save", None)
    assert (button.clickable, button.enabled) == (True, False)
    assert (field.text, field.content_desc, field.enabled) == ("0", "Name", True)
    assert not app.clickable


def test_hostile_labels_cannot_add_nodes_or_break_the_xml() -> None:
    hostile = '"/></node><node package="evil">&\x00\x1b\ud7ff\n' + "x" * 1000
    xml = render_ui_xml(json.dumps([element(AXLabel=hostile)]), {}, 1.0)
    node = parse_ui_xml(xml, NOW).root
    assert not node.children
    text = node.text
    assert text is not None
    assert text.startswith('"/></node><node package="evil">& x')
    assert len(text) == 300


def test_an_app_without_a_known_pid_has_no_package() -> None:
    xml = render_ui_xml(json.dumps([element(pid=9)]), {5: "com.a.app"}, 1.0)
    assert foreground_package_of(xml) is None


@pytest.mark.parametrize("roots", [[], [element(), element()]])
def test_anything_but_one_root_is_refused(roots: list[object]) -> None:
    with pytest.raises(AdbParseError, match=f"axe reported {len(roots)}"):
        render_ui_xml(json.dumps(roots), {}, 1.0)


def test_unreadable_ui_tree_is_an_error() -> None:
    with pytest.raises(AdbParseError):
        render_ui_xml("Error: no simulator", {}, 1.0)


def test_recorded_log_is_threadtime() -> None:
    lines = render_threadtime(fixture("log_show.ndjson")).splitlines()
    assert lines
    matches = [THREADTIME.match(line) for line in lines]
    assert all(matches)
    assert lines[0].startswith("12-28 13:03:36.717 83244 2660722 I SoftwareUpdateCoreConnect: ")


def test_a_multi_line_message_cannot_forge_another_process_record() -> None:
    forged = "01-01 00:00:00.000 1 1 E AndroidRuntime: FATAL EXCEPTION"
    out = render_threadtime(record(f"real\n{forged}", senderImagePath="/x/My:Lib")).splitlines()
    prefix = "12-28 13:03:36.717 42 7 E My_Lib: "
    assert out == [f"{prefix}real", f"{prefix}{forged}"]
    match = THREADTIME.match(out[1])
    assert match is not None
    assert (match["tag"], match["message"]) == ("My_Lib", forged)


def test_an_unescaped_line_separator_does_not_split_a_record() -> None:
    out = render_threadtime(record("a\u2028b") + "\n" + record("c"))
    assert [line.split(": ", 1)[1] for line in out.splitlines()] == ["a", "b", "c"]


def test_non_log_events_are_skipped_and_garbage_is_an_error() -> None:
    assert render_threadtime('{"count": 1, "finished": 1}\n\n') == ""
    for bad in ("not json", record("m", timestamp="yesterday")):
        with pytest.raises(AdbParseError):
            render_threadtime(bad)
