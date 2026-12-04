from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from devicefarm.contracts.ids import AdbSerial
from devicefarm.testing.fakes import FakeAdbClient, FakeClock, FakePhone

ADB_FIXTURES = Path(__file__).parent / "fixtures" / "adb"
PHONE_MODELS = ("pixel_7", "galaxy_a35", "redmi_note_12")
# Serials as they appear in fixtures/adb/devices_l.txt; all three are synthetic.
SERIALS = {
    "pixel_7": AdbSerial("SYNTHPIXEL0001"),
    "galaxy_a35": AdbSerial("192.168.50.21:37145"),
    "redmi_note_12": AdbSerial("SYNTHREDMI0001"),
}
SAMPLE_PACKAGE = "org.example.dfsample"
SAMPLE_APK = Path("/srv/devicefarm/builds/b-1/app.apk")


def load_phone(model: str) -> FakePhone:
    model_dir = ADB_FIXTURES / model
    return FakePhone(
        getprop=(model_dir / "getprop.txt").read_text(),
        wm_size=(model_dir / "wm_size.txt").read_text(),
        wm_density=(model_dir / "wm_density.txt").read_text(),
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
