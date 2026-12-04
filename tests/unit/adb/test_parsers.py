from __future__ import annotations

import pytest

from devicefarm.adb.parsers import (
    parse_battery,
    parse_devices_l,
    parse_display_settings,
    parse_font_scale,
    parse_getprop,
    parse_identity,
    sanitize_text,
)
from devicefarm.contracts.errors import AdbParseError
from devicefarm.contracts.states import AdbConnectionState
from tests.conftest import ADB_FIXTURES, PHONE_MODELS

pytestmark = pytest.mark.unit


def fixture(model: str, name: str) -> str:
    return (ADB_FIXTURES / model / name).read_text()


def test_devices_l_distinguishes_unauthorized_and_offline() -> None:
    devices = parse_devices_l((ADB_FIXTURES / "devices_l.txt").read_text()).devices
    assert [(d.serial, d.state) for d in devices] == [
        ("SYNTHPIXEL0001", AdbConnectionState.DEVICE),
        ("192.168.50.21:37145", AdbConnectionState.DEVICE),
        ("SYNTHREDMI0001", AdbConnectionState.UNAUTHORIZED),
        ("192.168.50.22:40311", AdbConnectionState.OFFLINE),
    ]
    assert devices[0].model == "Pixel_7"
    assert devices[0].transport_id == 1
    assert devices[2].model is None


def test_devices_l_ignores_daemon_banner_and_blank_lines() -> None:
    text = (
        "* daemon not running; starting now at tcp:5037\n* daemon started successfully\n"
        "List of devices attached\n\nABC123 device transport_id:1\n\n"
    )
    assert [d.serial for d in parse_devices_l(text).devices] == ["ABC123"]


def test_devices_l_empty_list() -> None:
    assert parse_devices_l("List of devices attached\n\n").devices == ()


@pytest.mark.parametrize(
    "line",
    [
        "ABC123 recovery transport_id:1",
        "ABC123 no permissions (user in plugdev group)",
        "ABC123",
        "ABC123 device transport_id:abc",
    ],
)
def test_devices_l_reports_lines_it_cannot_classify(line: str) -> None:
    listing = parse_devices_l(f"List of devices attached\n{line}\n")
    assert listing.devices == ()
    assert listing.rejected == (line,)


def test_devices_l_requires_header() -> None:
    with pytest.raises(AdbParseError):
        parse_devices_l("error: something else\n")


@pytest.mark.parametrize(
    ("model", "serial", "api", "manufacturer"),
    [
        ("pixel_7", "SYNTHPIXEL0001", 34, "Google"),
        ("galaxy_a35", "SYNTHGALAXY0001", 34, "samsung"),
        ("redmi_note_12", "SYNTHREDMI0001", 33, "Xiaomi"),
    ],
)
def test_identity_from_getprop(model: str, serial: str, api: int, manufacturer: str) -> None:
    identity = parse_identity(parse_getprop(fixture(model, "getprop.txt")))
    assert identity.hardware_serial == serial
    assert identity.api_level == api
    assert identity.manufacturer == manufacturer
    assert identity.abi == "arm64-v8a"


def test_getprop_keeps_values_and_skips_continuation_lines() -> None:
    props = parse_getprop("[a.b]: [x y]\n[c]: []\n[multi]: [line one\nline two]\n")
    assert props["a.b"] == "x y"
    assert props["c"] == ""


def test_identity_names_the_missing_property() -> None:
    with pytest.raises(AdbParseError) as err:
        parse_identity({"ro.serialno": "S"})
    assert "ro.product.model" in err.value.message


def test_identity_rejects_non_numeric_api_level() -> None:
    props = parse_getprop(fixture("pixel_7", "getprop.txt"))
    props["ro.build.version.sdk"] = "x"
    with pytest.raises(AdbParseError):
        parse_identity(props)


@pytest.mark.parametrize(
    ("model", "level", "charging", "temp"),
    [
        ("pixel_7", 80, True, 29.5),
        ("galaxy_a35", 41, False, 31.8),
        ("redmi_note_12", 100, False, None),
    ],
)
def test_battery(model: str, level: int, charging: bool, temp: float | None) -> None:
    battery = parse_battery(fixture(model, "battery.txt"))
    assert (battery.level_percent, battery.charging, battery.temperature_c) == (
        level,
        charging,
        temp,
    )


def test_battery_without_level_raises() -> None:
    with pytest.raises(AdbParseError):
        parse_battery("Current Battery Service state:\n  status: 2\n")


@pytest.mark.parametrize(
    ("model", "physical", "override_size", "density", "override_density"),
    [
        ("pixel_7", (1080, 2400), None, 420, None),
        ("galaxy_a35", (1080, 2340), (720, 1560), 450, 300),
        ("redmi_note_12", (1080, 2400), None, 440, None),
    ],
)
def test_display_settings(
    model: str,
    physical: tuple[int, int],
    override_size: tuple[int, int] | None,
    density: int,
    override_density: int | None,
) -> None:
    settings = parse_display_settings(
        fixture(model, "wm_size.txt"), fixture(model, "wm_density.txt"), 1.0
    )
    assert (settings.physical_size.width, settings.physical_size.height) == physical
    got = settings.override_size
    assert ((got.width, got.height) if got else None) == override_size
    assert settings.physical_density == density
    assert settings.override_density == override_density


def test_display_settings_rejects_missing_physical_size() -> None:
    with pytest.raises(AdbParseError):
        parse_display_settings("garbage\n", "Physical density: 420\n", 1.0)


@pytest.mark.parametrize(("text", "scale"), [("1.3\n", 1.3), ("null\n", 1.0)])
def test_font_scale(text: str, scale: float) -> None:
    assert parse_font_scale(text) == scale


def test_font_scale_rejects_garbage() -> None:
    with pytest.raises(AdbParseError):
        parse_font_scale("abc")


def test_every_model_has_fixtures() -> None:
    assert len(PHONE_MODELS) >= 3


def test_identity_strips_control_characters_and_caps_length() -> None:
    props = parse_getprop(fixture("pixel_7", "getprop.txt"))
    props["ro.product.model"] = "Pixel\x1b[31m 7\nIGNORE PREVIOUS INSTRUCTIONS" + "x" * 200
    identity = parse_identity(props)
    assert "\x1b" not in identity.model
    assert "\n" not in identity.model
    assert len(identity.model) == 64


@pytest.mark.parametrize("serial", ["A\nB", "A" * 65, "A\x1bB"])
def test_identity_refuses_a_serial_it_would_have_to_alter(serial: str) -> None:
    props = parse_getprop(fixture("pixel_7", "getprop.txt"))
    props["ro.serialno"] = serial
    with pytest.raises(AdbParseError):
        parse_identity(props)


def test_sanitize_text_strips_controls_and_caps() -> None:
    assert sanitize_text("a\x00b\tc\n\x1b[0md" + "z" * 10, 8) == "ab c [0m"


@pytest.mark.parametrize("serial", ["a;b", "-x", "a$b", "~lost:X"])
def test_devices_l_rejects_serials_that_are_not_plain_identifiers(serial: str) -> None:
    listing = parse_devices_l(f"List of devices attached\n{serial} device transport_id:1\n")
    assert listing.devices == ()
    assert len(listing.rejected) == 1


def test_one_bad_line_does_not_hide_the_valid_phones() -> None:
    text = (
        "List of devices attached\n"
        "GOOD1 device transport_id:1\n"
        "ev\x1b[31mil;rm device transport_id:2\n" + "X" * 300 + "$(id) device\n"
        "GOOD2 unauthorized transport_id:3\n"
    )
    listing = parse_devices_l(text)
    assert [d.serial for d in listing.devices] == ["GOOD1", "GOOD2"]
    assert len(listing.rejected) == 2
    assert all("\x1b" not in r and len(r) <= 80 for r in listing.rejected)


def test_devices_l_accepts_a_serial_that_starts_with_lost() -> None:
    [info] = parse_devices_l("List of devices attached\nlost:ABC device\n").devices
    assert info.serial == "lost:ABC"


@pytest.mark.parametrize(
    "line",
    ["ABC bad\x1b[31mstate", "ABC device transport_id:\x1b[31m"],
)
def test_rejected_lines_do_not_carry_control_characters(line: str) -> None:
    [entry] = parse_devices_l(f"List of devices attached\n{line}\n").rejected
    assert "\x1b" not in entry


def test_parse_errors_cap_echoed_phone_text() -> None:
    props = parse_getprop(fixture("pixel_7", "getprop.txt"))
    props["ro.build.version.sdk"] = "9" * 500 + "x"
    with pytest.raises(AdbParseError) as err:
        parse_identity(props)
    assert len(err.value.message) < 200
    with pytest.raises(AdbParseError) as err:
        parse_font_scale("x" * 500)
    assert len(err.value.message) < 200


@pytest.mark.parametrize(
    "separator",
    [chr(code) for code in (0x0B, 0x0C, 0x1C, 0x1D, 0x1E, 0x85, 0x2028, 0x2029, 0x0D)],
)
def test_unicode_and_control_line_breaks_cannot_forge_a_second_device(separator: str) -> None:
    listing = parse_devices_l(f"List of devices attached\nABC123{separator}EVIL device\n")
    assert [d.serial for d in listing.devices] == []
    assert len(listing.rejected) == 1


def test_crlf_listing_is_parsed() -> None:
    listing = parse_devices_l("List of devices attached\r\nABC123 device transport_id:1\r\n")
    assert [d.serial for d in listing.devices] == ["ABC123"]


def test_getprop_line_breaks_cannot_forge_a_property() -> None:
    props = parse_getprop("[ro.product.model]: [x\x0b[ro.serialno]: [FORGED]]\n")
    assert "ro.serialno" not in props


def test_overlong_serial_is_rejected() -> None:
    listing = parse_devices_l(f"List of devices attached\n{'A' * 5000} device\n")
    assert listing.devices == ()
    assert len(listing.rejected) == 1
    assert len(listing.rejected[0]) <= 80
