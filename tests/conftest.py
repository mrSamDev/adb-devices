from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from devicefarm.contracts.ids import AdbSerial
from devicefarm.contracts.models import BatteryStatus, DisplaySettings, DisplaySize
from devicefarm.testing.fakes import FakeAdbClient, FakeClock, FakePhone

ADB_FIXTURES = Path(__file__).parent / "fixtures" / "adb"
PHONE_MODELS = ("pixel_7", "galaxy_a35", "redmi_note_12")
# Serials as they appear in fixtures/adb/devices_l.txt; all three are synthetic.
SERIALS = {
    "pixel_7": AdbSerial("SYNTHPIXEL0001"),
    "galaxy_a35": AdbSerial("192.168.50.21:37145"),
    "redmi_note_12": AdbSerial("SYNTHREDMI0001"),
}
# Synthetic display/battery values per model (not recorded).
DISPLAYS = {
    "pixel_7": (1080, 2400, 420),
    "galaxy_a35": (1080, 2340, 450),
    "redmi_note_12": (1080, 2400, 440),
}
SAMPLE_PACKAGE = "org.example.dfsample"
SAMPLE_APK = Path("/srv/devicefarm/builds/b-1/app.apk")


def load_phone(model: str) -> FakePhone:
    width, height, density = DISPLAYS[model]
    return FakePhone(
        getprop=(ADB_FIXTURES / model / "getprop.txt").read_text(),
        display=DisplaySettings(
            physical_size=DisplaySize(width=width, height=height),
            physical_density=density,
            font_scale=1.0,
        ),
        battery=BatteryStatus(level_percent=80, charging=True, temperature_c=29.5),
        ui_dump=(ADB_FIXTURES / "ui_dump.xml").read_text(),
        screencap=(ADB_FIXTURES / "screencap.png").read_bytes(),
        logcat=(ADB_FIXTURES / "logcat.txt").read_text(),
    )


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(datetime(2026, 12, 4, 9, 0, tzinfo=UTC))


@pytest.fixture
def fake_adb() -> FakeAdbClient:
    return FakeAdbClient(
        devices_l=(ADB_FIXTURES / "devices_l.txt").read_text(),
        phones={SERIALS[m]: load_phone(m) for m in PHONE_MODELS},
        apk_packages={SAMPLE_APK: SAMPLE_PACKAGE},
    )
