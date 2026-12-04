from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from devicefarm.contracts.errors import AdbCommandFailed
from devicefarm.contracts.ids import AdbSerial
from devicefarm.contracts.models import AdbAddress, DisplaySize, MdnsService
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


GALAXY_ADDRESS = AdbAddress(host="192.168.50.21", port=37145)
PAIRING_ADDRESS = AdbAddress(host="192.168.50.21", port=41001)


async def test_connect_and_disconnect_toggle_a_known_address(fake_adb: FakeAdbClient) -> None:
    galaxy = SERIALS["galaxy_a35"]
    await fake_adb.disconnect(GALAXY_ADDRESS)
    assert fake_adb.phones[galaxy].online is False
    with pytest.raises(AdbCommandFailed):
        await fake_adb.getprop(galaxy)
    await fake_adb.connect(GALAXY_ADDRESS)
    assert fake_adb.phones[galaxy].online is True
    with pytest.raises(AdbCommandFailed, match="cannot connect"):
        await fake_adb.connect(AdbAddress(host="10.0.0.9", port=5555))


async def test_pair_accepts_only_the_right_code_and_never_echoes_it() -> None:
    client = FakeAdbClient("", {}, {}, pairing_codes={PAIRING_ADDRESS: "123456"})
    with pytest.raises(AdbCommandFailed) as caught:
        await client.pair(PAIRING_ADDRESS, SecretStr("654321"))
    assert "654321" not in str(caught.value) + str(caught.value.details)
    assert client.paired == set()
    await client.pair(PAIRING_ADDRESS, SecretStr("123456"))
    assert client.paired == {PAIRING_ADDRESS}


async def test_mdns_services_returns_a_copy_of_configured_services() -> None:
    service = MdnsService(
        name="adb-SYNTHGALAXY0001",
        service_type="_adb-tls-connect._tcp",
        host="192.168.50.21",
        port=37145,
    )
    client = FakeAdbClient("", {}, {}, mdns_services=[service])
    listed = await client.mdns_services()
    listed.clear()
    assert await client.mdns_services() == [service]
    assert await FakeAdbClient("", {}, {}).mdns_services() == []


async def test_battery_status_is_per_phone(fake_adb: FakeAdbClient) -> None:
    status = await fake_adb.battery_status(PIXEL)
    assert (status.level_percent, status.charging) == (80, True)
    fake_adb.phones[PIXEL].online = False
    with pytest.raises(AdbCommandFailed):
        await fake_adb.battery_status(PIXEL)


@pytest.mark.parametrize("package_id", ["x; reboot", "-k", "$(id)", "a'b"])
async def test_fake_rejects_invalid_package_ids_like_a_real_client(
    fake_adb: FakeAdbClient, package_id: str
) -> None:
    with pytest.raises(ValidationError):
        await fake_adb.clear_data(PIXEL, package_id)
    with pytest.raises(ValidationError):
        await fake_adb.force_stop(PIXEL, package_id)


@pytest.mark.parametrize("uri", ["dfsample://x; reboot", "file:///sdcard/x", "a\nb"])
async def test_fake_rejects_unsafe_uris(fake_adb: FakeAdbClient, uri: str) -> None:
    await fake_adb.install(PIXEL, SAMPLE_APK)
    with pytest.raises(ValidationError):
        await fake_adb.open_uri(PIXEL, uri, SAMPLE_PACKAGE)
    assert fake_adb.phones[PIXEL].opened_uris == []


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


async def test_display_overrides_keep_physical_values_for_restore(
    fake_adb: FakeAdbClient,
) -> None:
    original = await fake_adb.display_settings(PIXEL)
    await fake_adb.set_display_size(PIXEL, DisplaySize(width=720, height=1600))
    await fake_adb.set_density(PIXEL, 480)
    await fake_adb.set_font_scale(PIXEL, 1.3)
    changed = await fake_adb.display_settings(PIXEL)
    assert changed.physical_size == original.physical_size == DisplaySize(width=1080, height=2400)
    assert (changed.override_size, changed.override_density, changed.font_scale) == (
        DisplaySize(width=720, height=1600),
        480,
        1.3,
    )

    await fake_adb.set_display_size(PIXEL, None)
    await fake_adb.set_density(PIXEL, None)
    await fake_adb.set_font_scale(PIXEL, original.font_scale)
    assert await fake_adb.display_settings(PIXEL) == original
    assert (await fake_adb.display_settings(SERIALS["galaxy_a35"])).physical_density == 450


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
