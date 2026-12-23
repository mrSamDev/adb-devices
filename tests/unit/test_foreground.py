from __future__ import annotations

from pathlib import Path

import pytest

from devicefarm.automation.foreground import UiAutomatorForeground, foreground_package_of
from devicefarm.automation.hierarchy import UiParseError
from devicefarm.testing.fakes import FakeAdbClient
from tests.conftest import SERIALS, load_phone

pytestmark = pytest.mark.unit

AUTOMATION = Path(__file__).parents[1] / "fixtures" / "automation"


def test_app_window_reports_the_app_package() -> None:
    dump = (AUTOMATION / "sample_app_login.xml").read_text()
    assert foreground_package_of(dump) == "org.example.dfsample"


def test_lock_screen_reports_systemui_not_the_app_underneath() -> None:
    # Recorded from an SM-M325F showing its lock screen; text and descriptions blanked.
    dump = (AUTOMATION / "lock_screen_systemui.xml").read_text()
    assert foreground_package_of(dump) == "com.android.systemui"


def test_window_without_a_package_reports_none() -> None:
    assert foreground_package_of('<hierarchy rotation="0"><node package="" /></hierarchy>') is None


@pytest.mark.parametrize(
    "dump",
    [
        "",
        "not xml",
        '<hierarchy rotation="0"></hierarchy>',
        '<!DOCTYPE hierarchy [<!ENTITY a "b">]><hierarchy><node package="x"/></hierarchy>',
        "<hierarchy>" + "<node package='x'/>" * 1 + " " * 2_000_000 + "</hierarchy>",
    ],
)
def test_unacceptable_dumps_raise_a_typed_error(dump: str) -> None:
    with pytest.raises(UiParseError):
        foreground_package_of(dump)


async def test_probe_reads_the_dump_the_adb_client_returns() -> None:
    serial = SERIALS["pixel_7"]
    phone = load_phone("pixel_7")
    phone.ui_dump = (AUTOMATION / "lock_screen_systemui.xml").read_text()
    adb = FakeAdbClient(devices_l="", phones={serial: phone}, apk_packages={})

    assert await UiAutomatorForeground(adb).foreground_package(serial) == "com.android.systemui"
