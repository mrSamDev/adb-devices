from __future__ import annotations

from pathlib import Path

import pytest

from devicefarm.contracts.errors import AdbCommandFailed
from devicefarm.contracts.ids import AdbSerial
from devicefarm.testing.fakes import FakeAdbClient
from tests.conftest import ADB_FIXTURES, PHONE_MODELS, SAMPLE_APK, SAMPLE_PACKAGE, SERIALS

pytestmark = pytest.mark.integration

PIXEL = SERIALS["pixel_7"]


async def test_devices_l_is_the_recorded_output(fake_adb: FakeAdbClient) -> None:
    text = await fake_adb.devices_l()
    assert text == (ADB_FIXTURES / "devices_l.txt").read_text()
    assert text.startswith("List of devices attached\n")


@pytest.mark.parametrize("model", PHONE_MODELS)
async def test_each_phone_replays_its_own_getprop(fake_adb: FakeAdbClient, model: str) -> None:
    text = await fake_adb.getprop(SERIALS[model])
    assert text == (ADB_FIXTURES / model / "getprop.txt").read_text()
    assert text.count("[ro.serialno]: [SYNTH") == 1


async def test_offline_phone_fails_every_command(fake_adb: FakeAdbClient) -> None:
    fake_adb.phones[PIXEL].online = False
    with pytest.raises(AdbCommandFailed) as caught:
        await fake_adb.screencap(PIXEL)
    assert caught.value.details == {"serial": PIXEL, "operation": "screencap"}


async def test_unknown_serial_is_rejected(fake_adb: FakeAdbClient) -> None:
    with pytest.raises(AdbCommandFailed, match="not found"):
        await fake_adb.dump_ui(AdbSerial("10.0.0.9:5555"))


async def test_connect_brings_a_known_address_back_online(fake_adb: FakeAdbClient) -> None:
    galaxy = SERIALS["galaxy_a35"]
    fake_adb.phones[galaxy].online = False
    await fake_adb.connect(galaxy)
    assert fake_adb.phones[galaxy].online is True
    with pytest.raises(AdbCommandFailed, match="cannot connect"):
        await fake_adb.connect("10.0.0.9:5555")


async def test_install_launch_clear_uninstall_lifecycle(fake_adb: FakeAdbClient) -> None:
    phone = fake_adb.phones[PIXEL]
    with pytest.raises(AdbCommandFailed, match="not installed"):
        await fake_adb.launch(PIXEL, SAMPLE_PACKAGE)

    await fake_adb.install(PIXEL, SAMPLE_APK)
    await fake_adb.open_uri(PIXEL, "dfsample://route/profile", SAMPLE_PACKAGE)
    assert phone.running_packages == {SAMPLE_PACKAGE}
    assert phone.opened_uris == ["dfsample://route/profile"]

    await fake_adb.clear_data(PIXEL, SAMPLE_PACKAGE)
    assert phone.cleared_packages == [SAMPLE_PACKAGE]
    assert phone.running_packages == set()

    await fake_adb.uninstall(PIXEL, SAMPLE_PACKAGE)
    assert phone.installed_packages == set()
    with pytest.raises(AdbCommandFailed, match="not installed"):
        await fake_adb.uninstall(PIXEL, SAMPLE_PACKAGE)


async def test_installing_an_unknown_apk_fails(fake_adb: FakeAdbClient) -> None:
    with pytest.raises(AdbCommandFailed) as caught:
        await fake_adb.install(PIXEL, Path("/tmp/other.apk"))  # noqa: S108
    assert caught.value.details["apk"] == "/tmp/other.apk"  # noqa: S108
    assert fake_adb.phones[PIXEL].installed_packages == set()


async def test_display_overrides_show_up_and_reset(fake_adb: FakeAdbClient) -> None:
    await fake_adb.set_density(PIXEL, 480)
    await fake_adb.set_font_scale(PIXEL, 1.3)
    assert await fake_adb.wm_density(PIXEL) == ("Physical density: 420\nOverride density: 480\n")
    assert await fake_adb.font_scale(PIXEL) == "1.3"

    await fake_adb.set_density(PIXEL, None)
    assert await fake_adb.wm_density(PIXEL) == "Physical density: 420\n"


async def test_input_operations_are_recorded_per_phone(fake_adb: FakeAdbClient) -> None:
    await fake_adb.tap(PIXEL, 540, 1872)
    await fake_adb.swipe(PIXEL, (540, 2000), (540, 600), 300)
    await fake_adb.input_text(PIXEL, "hello world")
    await fake_adb.press_back(PIXEL)
    phone = fake_adb.phones[PIXEL]
    assert phone.taps == [(540, 1872)]
    assert phone.swipes == [((540, 2000), (540, 600), 300)]
    assert phone.typed_text == ["hello world"]
    assert phone.back_presses == 1
    assert fake_adb.phones[SERIALS["redmi_note_12"]].taps == []


async def test_screencap_and_logcat_replay_fixtures(fake_adb: FakeAdbClient) -> None:
    png = await fake_adb.screencap(PIXEL)
    assert png.startswith(b"\x89PNG\r\n\x1a\n")
    assert "FATAL EXCEPTION" in await fake_adb.logcat(PIXEL, None)
    assert (await fake_adb.wm_size(PIXEL)) == "Physical size: 1080x2400\n"
