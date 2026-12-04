"""Device registry keyed on `ro.serialno`, stored in the `devices` table.

The adb serial is only the current transport address: a wireless phone gets a new
ip:port after reconnecting, and the same record must follow it.
"""

from __future__ import annotations

from datetime import UTC, datetime

import aiosqlite
import structlog

from devicefarm.adb.parsers import DeviceIdentity, sanitize_text
from devicefarm.contracts.errors import DeviceUnavailable
from devicefarm.contracts.ids import AdbSerial, DeviceId, SessionId
from devicefarm.contracts.models import Device, Lease
from devicefarm.contracts.protocols import Clock
from devicefarm.contracts.states import AdbConnectionState, DeviceHealth, DeviceStatus

_log = structlog.get_logger()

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
        listed: frozenset[AdbSerial],
    ) -> Device:
        """Insert or update the phone with this hardware serial.

        A changed `adb_serial` updates the existing record instead of adding one, but only
        when the record has no lease and its old transport is absent from `listed`. If the
        old transport is still listed, or the record is leased, the record stays where it is,
        goes to maintenance for an operator, and the newcomer is not registered: two phones
        claim one `ro.serialno` (a clone or spoof), or one phone is on USB and wireless.
        """
        existing = await self._find_by_hardware_serial(identity.hardware_serial)
        if (
            existing is not None
            and existing.adb_serial != adb_serial
            and (existing.adb_serial in listed or existing.lease is not None)
        ):
            return await self._quarantine(existing, adb_serial)
        holder = await self._find_by_adb_serial(adb_serial)
        other_holder = holder is not None and holder.hardware_serial != identity.hardware_serial
        if holder is not None and other_holder and holder.lease is not None:
            # A leased record must keep its address; the newcomer is not registered.
            return await self._quarantine(holder, adb_serial)
        # A phone that comes back keeps its lease (status leased); maintenance is an operator
        # decision, so only an operator clears it.
        now = self._now()
        # devices.adb_serial has no UNIQUE constraint, so another record that still holds
        # this address (its phone left) is moved off it here, in the same transaction. The `~`
        # prefix is outside the adb serial alphabet, so no listed device can collide with it.
        await self._conn.execute(
            "UPDATE devices SET adb_serial = '~lost:' || hardware_serial, "
            "status = CASE WHEN status = 'maintenance' THEN 'maintenance' ELSE 'offline' END "
            "WHERE adb_serial = ? AND hardware_serial != ?",
            (adb_serial, identity.hardware_serial),
        )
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

        Raises:
            DeviceUnavailable: More than one record holds `adb_serial`.
        """
        device = await self._find_by_adb_serial(adb_serial)
        if device is None:
            return None
        await self._conn.execute(
            "UPDATE devices SET status = CASE WHEN status = 'maintenance' THEN status "
            "ELSE ? END, last_seen_at = ? WHERE id = ?",
            (DeviceStatus(state.value), self._now(), device.id),
        )
        return await self._finish_update(device, state)

    async def record_unhealthy(self, adb_serial: AdbSerial) -> Device | None:
        """Mark the known phone at `adb_serial` unhealthy; None when it is unknown.

        Raises:
            DeviceUnavailable: More than one record holds `adb_serial`.
        """
        device = await self._find_by_adb_serial(adb_serial)
        if device is None:
            return None
        await self._conn.execute(
            "UPDATE devices SET health = 'unhealthy', last_seen_at = ? WHERE id = ?",
            (self._now(), device.id),
        )
        return await self._finish_update(device, AdbConnectionState.DEVICE)

    async def quarantine_adb_serial(self, adb_serial: AdbSerial) -> None:
        """Put every record holding `adb_serial` into maintenance for an operator."""
        _log.warning("ambiguous_adb_serial", adb_serial=sanitize_text(adb_serial, 64))
        await self._conn.execute(
            "UPDATE devices SET status = 'maintenance' WHERE adb_serial = ?", (adb_serial,)
        )
        await self._conn.commit()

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

    async def _find_by_adb_serial(self, adb_serial: AdbSerial) -> Device | None:
        async with self._conn.execute(
            _SELECT_ALL + "WHERE adb_serial = ?", (adb_serial,)
        ) as cursor:
            rows = list(await cursor.fetchall())
        if len(rows) > 1:
            raise DeviceUnavailable(
                f"{len(rows)} device records hold adb serial {adb_serial}; "
                "an operator must resolve the duplicate before this phone can be tracked",
                {"adb_serial": adb_serial},
            )
        return _device_from_row(rows[0]) if rows else None

    async def _finish_update(self, device: Device, state: AdbConnectionState) -> Device:
        updated = await self._get_by_hardware_serial(device.hardware_serial)
        await self._observe(updated, state, None)
        await self._conn.commit()
        return updated

    async def _quarantine(self, existing: Device, claimant: AdbSerial) -> Device:
        _log.warning(
            "duplicate_hardware_serial",
            device_id=existing.id,
            registered_adb_serial=sanitize_text(existing.adb_serial, 64),
            claimant_adb_serial=sanitize_text(claimant, 64),
        )
        await self._conn.execute(
            "UPDATE devices SET status = 'maintenance', last_seen_at = ? WHERE id = ?",
            (self._now(), existing.id),
        )
        device = await self._get_by_hardware_serial(existing.hardware_serial)
        await self._observe(device, AdbConnectionState.DEVICE, None)
        await self._conn.commit()
        return device

    async def _find_by_hardware_serial(self, hardware_serial: str) -> Device | None:
        async with self._conn.execute(
            _SELECT_ALL + "WHERE hardware_serial = ?", (hardware_serial,)
        ) as cursor:
            row = await cursor.fetchone()
        return _device_from_row(row) if row is not None else None

    async def _get_by_hardware_serial(self, hardware_serial: str) -> Device:
        device = await self._find_by_hardware_serial(hardware_serial)
        if device is None:
            raise DeviceUnavailable(
                f"device record {hardware_serial} vanished during an update; retry the pass",
                {"hardware_serial": hardware_serial},
            )
        return device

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
