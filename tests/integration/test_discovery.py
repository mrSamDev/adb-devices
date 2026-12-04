from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import aiosqlite
import pytest

from devicefarm.contracts.errors import AdbCommandFailed, DeviceUnavailable
from devicefarm.contracts.ids import AdbSerial, DeviceId, SessionId
from devicefarm.contracts.models import AdbAddress, BatteryStatus
from devicefarm.contracts.states import AdbConnectionState, DeviceHealth, DeviceStatus
from devicefarm.db.connection import migrate, open_database
from devicefarm.db.leases import acquire_lease
from devicefarm.discovery.registry import DeviceRegistry
from devicefarm.discovery.service import DiscoveryService, wireless_address
from devicefarm.testing.fakes import FakeAdbClient, FakeClock
from tests.conftest import ADB_FIXTURES, PHONE_MODELS, SERIALS, load_phone

pytestmark = pytest.mark.integration

PIXEL = SERIALS["pixel_7"]
GALAXY = SERIALS["galaxy_a35"]
REDMI = SERIALS["redmi_note_12"]
HEADER = "List of devices attached\n"


class ScriptedAdb(FakeAdbClient):
    """FakeAdbClient whose device listing the test can change between passes."""

    def __init__(self) -> None:
        super().__init__(
            devices_l=(ADB_FIXTURES / "devices_l.txt").read_text(),
            phones={SERIALS[m]: load_phone(m) for m in PHONE_MODELS},
            apk_packages={},
        )
        self.listing = (ADB_FIXTURES / "devices_l.txt").read_text()
        self.connects: list[AdbAddress] = []

    async def devices_l(self) -> str:
        return self.listing

    async def connect(self, address: AdbAddress) -> None:
        self.connects.append(address)
        await super().connect(address)


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    conn = await open_database(tmp_path / "farm.db")
    await migrate(conn)
    yield conn
    await conn.close()


@pytest.fixture
def adb() -> ScriptedAdb:
    return ScriptedAdb()


@pytest.fixture
def registry(db: aiosqlite.Connection, clock: FakeClock) -> DeviceRegistry:
    return DeviceRegistry(db, clock)


@pytest.fixture
def discovery(adb: ScriptedAdb, registry: DeviceRegistry) -> DiscoveryService:
    return DiscoveryService(adb, registry)


def listing(*lines: str) -> str:
    return HEADER + "".join(f"{line}\n" for line in lines)


async def test_first_pass_registers_authorized_phones_with_identity(
    discovery: DiscoveryService, registry: DeviceRegistry
) -> None:
    report = await discovery.reconcile()

    by_serial = {d.hardware_serial: d for d in report.devices}
    assert set(by_serial) == {"SYNTHPIXEL0001", "SYNTHGALAXY0001"}
    pixel = by_serial["SYNTHPIXEL0001"]
    assert (pixel.model, pixel.manufacturer, pixel.api_level, pixel.abi) == (
        "Pixel 7",
        "Google",
        34,
        "arm64-v8a",
    )
    assert pixel.adb_serial == PIXEL
    assert pixel.status is DeviceStatus.AVAILABLE
    assert pixel.health is DeviceHealth.HEALTHY
    assert len(await registry.list_devices()) == 2


async def test_unreadable_phones_are_reported_not_registered(
    discovery: DiscoveryService, registry: DeviceRegistry
) -> None:
    report = await discovery.reconcile()

    assert [(i.serial, i.state.value) for i in report.unidentified] == [
        (REDMI, "unauthorized"),
        ("192.168.50.22:40311", "offline"),
    ]
    assert {d.adb_serial for d in await registry.list_devices()} == {PIXEL, GALAXY}


async def test_unauthorized_and_offline_are_distinguished_for_known_phones(
    adb: ScriptedAdb, discovery: DiscoveryService, registry: DeviceRegistry
) -> None:
    adb.listing = listing(
        f"{PIXEL} device transport_id:1", f"{REDMI} device transport_id:3", f"{GALAXY} device"
    )
    await discovery.reconcile()
    adb.listing = listing(
        f"{PIXEL} unauthorized transport_id:1",
        f"{REDMI} device transport_id:3",
        f"{GALAXY} offline transport_id:2",
    )

    await discovery.reconcile()

    status = {d.hardware_serial: d.status for d in await registry.list_devices()}
    assert status == {
        "SYNTHPIXEL0001": DeviceStatus.UNAUTHORIZED,
        "SYNTHREDMI0001": DeviceStatus.AVAILABLE,
        "SYNTHGALAXY0001": DeviceStatus.OFFLINE,
    }


async def test_changed_ip_and_port_update_the_same_record(
    adb: ScriptedAdb, discovery: DiscoveryService, registry: DeviceRegistry
) -> None:
    await discovery.reconcile()
    before = next(d for d in await registry.list_devices() if d.adb_serial == GALAXY)
    new_serial = AdbSerial("192.168.50.77:41999")
    adb.phones[new_serial] = adb.phones[GALAXY]
    adb.listing = listing(f"{PIXEL} device", f"{new_serial} device transport_id:9")

    await discovery.reconcile()

    devices = await registry.list_devices()
    after = next(d for d in devices if d.hardware_serial == "SYNTHGALAXY0001")
    assert len(devices) == 2
    assert after.id == before.id
    assert after.adb_serial == new_serial


async def test_phone_missing_from_the_listing_goes_offline_and_returns(
    adb: ScriptedAdb, discovery: DiscoveryService, registry: DeviceRegistry
) -> None:
    adb.listing = listing(f"{PIXEL} device", f"{GALAXY} device")
    await discovery.reconcile()
    adb.listing = listing(f"{PIXEL} device")
    await discovery.reconcile()
    states = {d.adb_serial: d.status for d in await registry.list_devices()}
    assert states == {PIXEL: DeviceStatus.AVAILABLE, GALAXY: DeviceStatus.OFFLINE}

    adb.listing = listing(f"{PIXEL} device", f"{GALAXY} device")
    await discovery.reconcile()
    assert {d.status for d in await registry.list_devices()} == {DeviceStatus.AVAILABLE}


async def test_a_leased_phone_keeps_its_lease_through_an_outage(
    adb: ScriptedAdb,
    discovery: DiscoveryService,
    registry: DeviceRegistry,
    db: aiosqlite.Connection,
    clock: FakeClock,
) -> None:
    adb.listing = listing(f"{PIXEL} device")
    await discovery.reconcile()
    pixel_id = DeviceId("SYNTHPIXEL0001")
    await acquire_lease(db, pixel_id, SessionId("s-1"), clock.now() + timedelta(minutes=15))

    adb.listing = listing()
    await discovery.reconcile()
    [down] = await registry.list_devices()
    assert down.status is DeviceStatus.OFFLINE
    assert down.lease is not None
    assert down.lease.lease_id == "s-1"

    adb.listing = listing(f"{PIXEL} device")
    await discovery.reconcile()
    [back] = await registry.list_devices()
    assert back.status is DeviceStatus.LEASED
    assert back.lease == down.lease


async def test_maintenance_survives_rediscovery(
    adb: ScriptedAdb,
    discovery: DiscoveryService,
    registry: DeviceRegistry,
    db: aiosqlite.Connection,
) -> None:
    adb.listing = listing(f"{PIXEL} device")
    await discovery.reconcile()
    await db.execute("UPDATE devices SET status = 'maintenance'")
    await db.commit()

    await discovery.reconcile()
    adb.listing = listing()
    await discovery.reconcile()

    [device] = await registry.list_devices()
    assert device.status is DeviceStatus.MAINTENANCE


@pytest.mark.parametrize(
    ("battery", "health"),
    [
        (BatteryStatus(level_percent=14, charging=False), DeviceHealth.DEGRADED),
        (BatteryStatus(level_percent=14, charging=True), DeviceHealth.HEALTHY),
        (BatteryStatus(level_percent=15, charging=False), DeviceHealth.HEALTHY),
        (BatteryStatus(level_percent=80, charging=True, temperature_c=45.0), DeviceHealth.DEGRADED),
        (BatteryStatus(level_percent=80, charging=True, temperature_c=44.9), DeviceHealth.HEALTHY),
    ],
)
async def test_health_probe_grades_battery_and_temperature(
    adb: ScriptedAdb, discovery: DiscoveryService, battery: BatteryStatus, health: DeviceHealth
) -> None:
    adb.listing = listing(f"{PIXEL} device")
    adb.phones[PIXEL].battery = battery

    report = await discovery.reconcile()

    assert report.devices[0].health is health


async def test_failed_battery_probe_is_unhealthy_but_the_phone_is_still_registered(
    adb: ScriptedAdb, discovery: DiscoveryService
) -> None:
    adb.listing = listing(f"{PIXEL} device")

    async def broken(serial: AdbSerial) -> BatteryStatus:
        raise AdbCommandFailed("dumpsys failed", {"serial": serial})

    adb.battery_status = broken  # type: ignore[method-assign]  # inject a probe failure
    report = await discovery.reconcile()

    [device] = report.devices
    assert device.health is DeviceHealth.UNHEALTHY
    assert device.status is DeviceStatus.AVAILABLE


async def test_failed_identification_of_a_known_phone_marks_it_unhealthy(
    adb: ScriptedAdb, discovery: DiscoveryService, registry: DeviceRegistry
) -> None:
    adb.listing = listing(f"{PIXEL} device")
    await discovery.reconcile()
    adb.phones[PIXEL].getprop = "garbage\n"

    report = await discovery.reconcile()

    assert report.unidentified == ()
    [device] = await registry.list_devices()
    assert device.health is DeviceHealth.UNHEALTHY


async def test_failed_identification_of_an_unknown_phone_is_reported(
    adb: ScriptedAdb, discovery: DiscoveryService, registry: DeviceRegistry
) -> None:
    adb.listing = listing(f"{PIXEL} device")
    adb.phones[PIXEL].getprop = "garbage\n"

    report = await discovery.reconcile()

    assert [i.serial for i in report.unidentified] == [PIXEL]
    assert await registry.list_devices() == []


async def test_offline_wireless_phones_are_reconnected_and_usb_phones_are_not(
    adb: ScriptedAdb, discovery: DiscoveryService
) -> None:
    adb.listing = listing(f"{PIXEL} device", f"{GALAXY} device")
    await discovery.reconcile()
    adb.listing = listing(f"{PIXEL} offline", f"{GALAXY} offline")
    await discovery.reconcile()
    adb.phones[GALAXY].online = False

    await discovery.reconcile()

    assert adb.connects == [AdbAddress(host="192.168.50.21", port=37145)]
    assert adb.phones[GALAXY].online is True


async def test_failed_reconnect_does_not_stop_the_pass(
    adb: ScriptedAdb, discovery: DiscoveryService, registry: DeviceRegistry
) -> None:
    adb.listing = listing(f"{GALAXY} device")
    await discovery.reconcile()
    adb.listing = listing(f"{GALAXY} offline", f"{PIXEL} device")
    del adb.phones[GALAXY]
    await discovery.reconcile()

    await discovery.reconcile()

    assert adb.connects == [AdbAddress(host="192.168.50.21", port=37145)]
    assert len(await registry.list_devices()) == 2


async def test_run_survives_a_failed_pass_and_stops_on_the_event(
    adb: ScriptedAdb, discovery: DiscoveryService, registry: DeviceRegistry
) -> None:
    stop = asyncio.Event()
    calls = 0

    async def flaky_listing() -> str:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise AdbCommandFailed("adb server not running")
        stop.set()
        return listing(f"{PIXEL} device")

    adb.devices_l = flaky_listing  # type: ignore[method-assign]  # script the listing
    await asyncio.wait_for(discovery.run(stop, interval_seconds=0.01), timeout=5)

    assert calls == 2
    assert [d.adb_serial for d in await registry.list_devices()] == [PIXEL]


async def test_observations_record_state_and_battery(
    adb: ScriptedAdb, discovery: DiscoveryService, db: aiosqlite.Connection
) -> None:
    adb.listing = listing(f"{PIXEL} device")
    await discovery.reconcile()
    adb.listing = listing(f"{PIXEL} unauthorized")
    await discovery.reconcile()

    async with db.execute(
        "SELECT adb_state, battery_level FROM device_observations ORDER BY id"
    ) as cursor:
        rows = [tuple(row) async for row in cursor]
    assert rows == [("device", 80), ("unauthorized", None)]


@pytest.mark.parametrize(
    ("serial", "address"),
    [
        ("192.168.50.21:37145", AdbAddress(host="192.168.50.21", port=37145)),
        ("SYNTHPIXEL0001", None),
        ("adb-XYZ-abc._adb-tls-connect._tcp", None),
        ("host:notaport", None),
        ("host:0", None),
    ],
)
def test_wireless_address(serial: str, address: AdbAddress | None) -> None:
    assert wireless_address(AdbSerial(serial)) == address


async def test_a_phone_claiming_anothers_serial_does_not_take_over_its_record(
    adb: ScriptedAdb,
    discovery: DiscoveryService,
    registry: DeviceRegistry,
    db: aiosqlite.Connection,
    clock: FakeClock,
) -> None:
    adb.listing = listing(f"{PIXEL} device")
    await discovery.reconcile()
    await acquire_lease(
        db, DeviceId("SYNTHPIXEL0001"), SessionId("s-1"), clock.now() + timedelta(minutes=15)
    )
    spoof = AdbSerial("192.168.50.99:40000")
    adb.phones[spoof] = load_phone("pixel_7")
    adb.listing = listing(f"{PIXEL} device", f"{spoof} device")

    await discovery.reconcile()

    [device] = await registry.list_devices()
    assert device.adb_serial == PIXEL
    assert device.status is DeviceStatus.MAINTENANCE
    assert device.lease is not None
    assert device.lease.lease_id == "s-1"


async def test_a_phone_moves_its_record_only_when_the_old_transport_is_gone(
    adb: ScriptedAdb, discovery: DiscoveryService, registry: DeviceRegistry
) -> None:
    adb.listing = listing(f"{GALAXY} device")
    await discovery.reconcile()
    moved = AdbSerial("192.168.50.77:41999")
    adb.phones[moved] = adb.phones[GALAXY]
    adb.listing = listing(f"{moved} device")

    await discovery.reconcile()

    [device] = await registry.list_devices()
    assert (device.adb_serial, device.status) == (moved, DeviceStatus.AVAILABLE)


async def test_a_phone_taking_an_address_another_phone_held_does_not_leave_it_available(
    adb: ScriptedAdb, discovery: DiscoveryService, registry: DeviceRegistry
) -> None:
    adb.listing = listing(f"{GALAXY} device")
    await discovery.reconcile()
    adb.phones[GALAXY] = load_phone("redmi_note_12")
    adb.listing = listing(f"{GALAXY} device")

    await discovery.reconcile()

    devices = {d.hardware_serial: d for d in await registry.list_devices()}
    assert devices["SYNTHREDMI0001"].adb_serial == GALAXY
    assert devices["SYNTHGALAXY0001"].status is DeviceStatus.OFFLINE
    assert devices["SYNTHGALAXY0001"].adb_serial != GALAXY

    adb.phones[GALAXY].getprop = "garbage\n"
    await discovery.reconcile()
    devices = {d.hardware_serial: d for d in await registry.list_devices()}
    assert devices["SYNTHREDMI0001"].health is DeviceHealth.UNHEALTHY
    assert devices["SYNTHGALAXY0001"].health is DeviceHealth.HEALTHY


async def test_two_records_on_one_adb_serial_is_an_error_not_a_coin_flip(
    registry: DeviceRegistry, db: aiosqlite.Connection
) -> None:
    for serial in ("A", "B"):
        await db.execute(
            "INSERT INTO devices (id, hardware_serial, adb_serial, model, manufacturer, "
            "api_level, abi, status, health, last_seen_at) "
            "VALUES (?, ?, 'DUP', 'm', 'x', 34, 'arm64-v8a', 'available', 'healthy', "
            "'2026-12-04T09:00:00+00:00')",
            (serial, serial),
        )
    await db.commit()

    with pytest.raises(DeviceUnavailable) as err:
        await registry.record_unhealthy(AdbSerial("DUP"))
    assert err.value.details["adb_serial"] == "DUP"
    with pytest.raises(DeviceUnavailable):
        await registry.record_unreachable(AdbSerial("DUP"), AdbConnectionState.OFFLINE)
    assert {d.health for d in await registry.list_devices()} == {DeviceHealth.HEALTHY}


async def test_hostile_serial_cannot_collide_with_the_marker_of_a_displaced_record(
    adb: ScriptedAdb, discovery: DiscoveryService, registry: DeviceRegistry
) -> None:
    adb.listing = listing(f"{GALAXY} device")
    await discovery.reconcile()
    adb.phones[GALAXY] = load_phone("redmi_note_12")
    await discovery.reconcile()
    adb.listing = listing(f"{GALAXY} device", "lost:SYNTHGALAXY0001 offline", f"{PIXEL} device")

    report = await discovery.reconcile()

    assert {d.hardware_serial for d in report.devices} == {"SYNTHREDMI0001", "SYNTHPIXEL0001"}
    assert [i.serial for i in report.unidentified] == ["lost:SYNTHGALAXY0001"]


async def test_one_ambiguous_record_does_not_abort_the_pass_for_other_phones(
    adb: ScriptedAdb,
    discovery: DiscoveryService,
    registry: DeviceRegistry,
    db: aiosqlite.Connection,
) -> None:
    for serial in ("A", "B"):
        await db.execute(
            "INSERT INTO devices (id, hardware_serial, adb_serial, model, manufacturer, "
            "api_level, abi, status, health, last_seen_at) "
            "VALUES (?, ?, 'DUP', 'm', 'x', 34, 'arm64-v8a', 'available', 'healthy', "
            "'2026-12-04T09:00:00+00:00')",
            (serial, serial),
        )
    await db.commit()
    adb.listing = listing("DUP offline", f"{PIXEL} device")

    report = await discovery.reconcile()

    status = {d.hardware_serial: d.status for d in await registry.list_devices()}
    assert status["A"] is DeviceStatus.MAINTENANCE
    assert status["B"] is DeviceStatus.MAINTENANCE
    assert status["SYNTHPIXEL0001"] is DeviceStatus.AVAILABLE
    assert [d.hardware_serial for d in report.devices] == ["SYNTHPIXEL0001"]


async def test_a_leased_record_never_moves_even_when_its_old_transport_is_gone(
    adb: ScriptedAdb,
    discovery: DiscoveryService,
    registry: DeviceRegistry,
    db: aiosqlite.Connection,
    clock: FakeClock,
) -> None:
    adb.listing = listing(f"{GALAXY} device")
    await discovery.reconcile()
    await acquire_lease(
        db, DeviceId("SYNTHGALAXY0001"), SessionId("s-9"), clock.now() + timedelta(minutes=15)
    )
    clone = AdbSerial("192.168.50.99:40000")
    adb.phones[clone] = load_phone("galaxy_a35")
    adb.listing = listing(f"{clone} device")

    await discovery.reconcile()

    [device] = await registry.list_devices()
    assert device.adb_serial == GALAXY
    assert device.status is DeviceStatus.MAINTENANCE
    assert device.lease is not None
    assert device.lease.lease_id == "s-9"


async def test_the_same_phone_on_usb_and_wireless_is_quarantined(
    adb: ScriptedAdb, discovery: DiscoveryService, registry: DeviceRegistry
) -> None:
    wireless = AdbSerial("192.168.50.55:40001")
    adb.phones[wireless] = adb.phones[PIXEL]
    adb.listing = listing(f"{PIXEL} device", f"{wireless} device")

    await discovery.reconcile()

    [device] = await registry.list_devices()
    assert device.adb_serial == PIXEL
    assert device.status is DeviceStatus.MAINTENANCE


async def test_one_malformed_listing_line_does_not_block_the_other_phones(
    adb: ScriptedAdb, discovery: DiscoveryService
) -> None:
    adb.listing = listing(f"{PIXEL} device", "bad;serial device", f"{GALAXY} device")

    report = await discovery.reconcile()

    assert {d.hardware_serial for d in report.devices} == {"SYNTHPIXEL0001", "SYNTHGALAXY0001"}


async def test_a_leased_address_holder_is_quarantined_not_displaced(
    adb: ScriptedAdb,
    discovery: DiscoveryService,
    registry: DeviceRegistry,
    db: aiosqlite.Connection,
    clock: FakeClock,
) -> None:
    adb.listing = listing(f"{GALAXY} device")
    await discovery.reconcile()
    await acquire_lease(
        db, DeviceId("SYNTHGALAXY0001"), SessionId("s-7"), clock.now() + timedelta(minutes=15)
    )
    adb.phones[GALAXY] = load_phone("redmi_note_12")

    await discovery.reconcile()

    [device] = await registry.list_devices()
    assert device.hardware_serial == "SYNTHGALAXY0001"
    assert device.adb_serial == GALAXY
    assert device.status is DeviceStatus.MAINTENANCE
    assert device.lease is not None
    assert device.lease.lease_id == "s-7"


async def test_rejected_entries_are_in_the_report_and_logging_is_bounded(
    adb: ScriptedAdb, discovery: DiscoveryService, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = [f"bad;{n} device" for n in range(25)]
    adb.listing = listing(f"{PIXEL} device", *bad)

    report = await discovery.reconcile()

    assert len(report.rejected) == 25
    out = capsys.readouterr().out
    assert out.count("adb_listing_entry_rejected") == 10
    assert "15" in out
