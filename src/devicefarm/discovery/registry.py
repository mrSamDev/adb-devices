"""Device registry keyed on `ro.serialno`, stored in the `devices` table.

The adb serial is only the current transport address: a wireless phone gets a new
ip:port after reconnecting, and the same record must follow it.
"""

from __future__ import annotations

from datetime import UTC, datetime

import aiosqlite

from devicefarm.adb.parsers import DeviceIdentity
from devicefarm.contracts.ids import AdbSerial, DeviceId, SessionId
from devicefarm.contracts.models import Device, Lease
from devicefarm.contracts.protocols import Clock
from devicefarm.contracts.states import AdbConnectionState, DeviceHealth, DeviceStatus

# Column order is what `_device_from_row` indexes.
_SELECT_ALL = (
    "SELECT id, hardware_serial, adb_serial, model, manufacturer, api_level, abi, status, "
    "health, last_seen_at, lease_id, lease_expires_at FROM devices "
)


def _device_from_row(row: aiosqlite.Row) -> Device:
    lease = (
        Lease(
            device_id=DeviceId(row[0]),
            lease_id=SessionId(row[10]),
            expires_at=datetime.fromisoformat(row[11]),
        )
        if row[10] is not None
        else None
    )
    return Device(
        id=DeviceId(row[0]),
        hardware_serial=row[1],
        adb_serial=AdbSerial(row[2]),
        model=row[3],
        manufacturer=row[4],
        api_level=row[5],
        abi=row[6],
        status=DeviceStatus(row[7]),
        health=DeviceHealth(row[8]),
        last_seen_at=datetime.fromisoformat(row[9]),
        lease=lease,
    )


class DeviceRegistry:
    """Reads and writes device records; every method commits before returning.

    Args:
        conn: Open connection with migrations applied.
        clock: Source of `last_seen_at`.
    """

    def __init__(self, conn: aiosqlite.Connection, clock: Clock) -> None:
        self._conn = conn
        self._clock = clock

    async def list_devices(self) -> list[Device]:
        """Return every record, ordered by hardware serial."""
        async with self._conn.execute(_SELECT_ALL + "ORDER BY hardware_serial") as cursor:
            return [_device_from_row(row) async for row in cursor]

    async def record_online(
        self,
        identity: DeviceIdentity,
        adb_serial: AdbSerial,
        health: DeviceHealth,
        battery_level: int | None,
    ) -> Device:
        """Insert or update the phone with this hardware serial.

        A changed `adb_serial` updates the existing record instead of adding one.
        """
        # A phone that comes back keeps its lease (status leased); maintenance is an operator
        # decision, so only an operator clears it.
        now = self._now()
        await self._conn.execute(
            "INSERT INTO devices (id, hardware_serial, adb_serial, model, manufacturer, "
            "api_level, abi, status, health, last_seen_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, 'available', ?, ?) "
            "ON CONFLICT (hardware_serial) DO UPDATE SET adb_serial = excluded.adb_serial, "
            "model = excluded.model, manufacturer = excluded.manufacturer, "
            "api_level = excluded.api_level, abi = excluded.abi, health = excluded.health, "
            "last_seen_at = excluded.last_seen_at, status = CASE "
            "WHEN devices.status = 'maintenance' THEN 'maintenance' "
            "WHEN devices.lease_id IS NOT NULL THEN 'leased' ELSE 'available' END",
            (
                identity.hardware_serial,
                identity.hardware_serial,
                adb_serial,
                identity.model,
                identity.manufacturer,
                identity.api_level,
                identity.abi,
                health,
                now,
            ),
        )
        device = await self._get_by_hardware_serial(identity.hardware_serial)
        await self._observe(device, AdbConnectionState.DEVICE, battery_level)
        await self._conn.commit()
        return device

    async def record_unreachable(
        self, adb_serial: AdbSerial, state: AdbConnectionState
    ) -> Device | None:
        """Mark the known phone at `adb_serial` offline or unauthorized.

        `state` must be OFFLINE or UNAUTHORIZED. Returns None when no record has that
        serial: an unauthorized phone cannot be read, so its hardware serial is unknown
        and it cannot be registered yet.
        """
        cursor = await self._conn.execute(
            "UPDATE devices SET status = ?, last_seen_at = ? "
            "WHERE adb_serial = ? AND status != 'maintenance'",
            (DeviceStatus(state.value), self._now(), adb_serial),
        )
        return await self._after_update(cursor.rowcount, adb_serial, state)

    async def record_unhealthy(self, adb_serial: AdbSerial) -> Device | None:
        """Mark the known phone at `adb_serial` unhealthy; None when it is unknown."""
        cursor = await self._conn.execute(
            "UPDATE devices SET health = 'unhealthy', last_seen_at = ? WHERE adb_serial = ?",
            (self._now(), adb_serial),
        )
        return await self._after_update(cursor.rowcount, adb_serial, AdbConnectionState.DEVICE)

    async def mark_absent(self, listed: set[AdbSerial]) -> list[Device]:
        """Mark every record whose adb serial is not in `listed` offline."""
        gone = [d for d in await self.list_devices() if d.adb_serial not in listed]
        marked: list[Device] = []
        for device in gone:
            if device.status in (DeviceStatus.OFFLINE, DeviceStatus.MAINTENANCE):
                continue
            await self._conn.execute(
                "UPDATE devices SET status = 'offline' WHERE id = ?", (device.id,)
            )
            marked.append(device)
        await self._conn.commit()
        return marked

    async def _after_update(
        self, rowcount: int, adb_serial: AdbSerial, state: AdbConnectionState
    ) -> Device | None:
        if rowcount == 0:
            await self._conn.commit()
            return None
        async with self._conn.execute(
            _SELECT_ALL + "WHERE adb_serial = ?", (adb_serial,)
        ) as cursor:
            row = await cursor.fetchone()
        device = _device_from_row(row) if row is not None else None
        if device is not None:
            await self._observe(device, state, None)
        await self._conn.commit()
        return device

    async def _get_by_hardware_serial(self, hardware_serial: str) -> Device:
        async with self._conn.execute(
            _SELECT_ALL + "WHERE hardware_serial = ?", (hardware_serial,)
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            raise LookupError(hardware_serial)
        return _device_from_row(row)

    async def _observe(
        self, device: Device, state: AdbConnectionState, battery_level: int | None
    ) -> None:
        await self._conn.execute(
            "INSERT INTO device_observations "
            "(device_id, observed_at, adb_serial, adb_state, health, battery_level) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (device.id, self._now(), device.adb_serial, state, device.health, battery_level),
        )

    def _now(self) -> str:
        return self._clock.now().astimezone(UTC).isoformat()
