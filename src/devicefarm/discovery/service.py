"""Discovery loop: list, identify, probe, reconcile with the registry, reconnect."""

from __future__ import annotations

import asyncio
import contextlib
from dataclasses import dataclass
from typing import Final

import structlog
from pydantic import ValidationError

from devicefarm.adb.parsers import (
    DeviceIdentity,
    parse_devices_l,
    parse_getprop,
    parse_identity,
    sanitize_text,
)
from devicefarm.contracts.errors import DeviceFarmError, DeviceUnavailable
from devicefarm.contracts.ids import AdbSerial
from devicefarm.contracts.models import AdbAddress, BatteryStatus, Device, DeviceInfo
from devicefarm.contracts.protocols import AdbClient
from devicefarm.contracts.states import AdbConnectionState, DeviceHealth, DeviceStatus
from devicefarm.discovery.registry import DeviceRegistry

_log = structlog.get_logger()

# Below this a phone can die mid-session; above the temperature it throttles and flakes.
LOW_BATTERY_PERCENT: Final = 15
HOT_CELSIUS: Final = 45.0
# Keeps a device that floods the listing from flooding the log.
MAX_LOGGED_REJECTED: Final = 10


@dataclass(frozen=True, slots=True)
class ReconcileReport:
    """Outcome of one pass.

    `unidentified` lists phones adb sees but whose hardware serial could not be read
    (unauthorized, offline, or a failed getprop) and that have no registry record yet.
    `rejected` is the sanitized text of listing lines that could not be parsed.
    """

    devices: tuple[Device, ...]
    unidentified: tuple[DeviceInfo, ...]
    rejected: tuple[str, ...]


def _shown(serial: str) -> str:
    return sanitize_text(serial, 64)


def health_of(battery: BatteryStatus) -> DeviceHealth:
    """Degrade a phone that is nearly flat (and not charging) or hot."""
    low = battery.level_percent < LOW_BATTERY_PERCENT and not battery.charging
    hot = battery.temperature_c is not None and battery.temperature_c >= HOT_CELSIUS
    return DeviceHealth.DEGRADED if low or hot else DeviceHealth.HEALTHY


def wireless_address(serial: AdbSerial) -> AdbAddress | None:
    """Return the endpoint for an `ip:port` serial, or None for USB and mDNS serials."""
    host, _, port = serial.rpartition(":")
    try:
        return AdbAddress(host=host, port=int(port))
    except (ValueError, ValidationError):
        return None


class DiscoveryService:
    """Keeps the registry in step with what adb reports.

    Args:
        adb: Injected client.
        registry: Where records live.
    """

    def __init__(self, adb: AdbClient, registry: DeviceRegistry) -> None:
        self._adb = adb
        self._registry = registry

    async def reconcile(self) -> ReconcileReport:
        """Run one pass.

        Reconnects wireless phones the registry holds as offline, lists phones, probes the
        reachable ones, and marks registry phones adb no longer lists as offline.

        Raises:
            AdbCommandFailed: The device listing failed; nothing was changed.
            AdbTimeout: The device listing timed out; nothing was changed.
            AdbParseError: The listing is malformed or has an unsupported state.
        """
        await self._reconnect_offline()
        listing = parse_devices_l(await self._adb.devices_l())
        for entry in listing.rejected[:MAX_LOGGED_REJECTED]:
            _log.warning("adb_listing_entry_rejected", entry=entry)
        if len(listing.rejected) > MAX_LOGGED_REJECTED:
            _log.warning(
                "adb_listing_entries_rejected_unlogged",
                count=len(listing.rejected) - MAX_LOGGED_REJECTED,
            )
        listed = listing.devices
        serials = frozenset(info.serial for info in listed)
        devices: list[Device] = []
        unidentified: list[DeviceInfo] = []
        for info in listed:
            device = await self._observe(info, serials)
            if device is None:
                unidentified.append(info)
            else:
                devices.append(device)
        await self._registry.mark_absent(set(serials))
        return ReconcileReport(tuple(devices), tuple(unidentified), listing.rejected)

    async def run(self, stop: asyncio.Event, interval_seconds: float) -> None:
        """Reconcile every `interval_seconds` until `stop` is set.

        A failed pass is logged and retried on the next tick; cancellation propagates.
        """
        while not stop.is_set():
            try:
                await self.reconcile()
            except DeviceFarmError as err:
                _log.warning("discovery_pass_failed", code=err.code, message=err.message)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), interval_seconds)

    async def _observe(self, info: DeviceInfo, listed: frozenset[AdbSerial]) -> Device | None:
        try:
            return await self._observe_unguarded(info, listed)
        except DeviceUnavailable as err:
            await self._registry.quarantine_adb_serial(info.serial)
            _log.warning("device_quarantined", code=err.code, serial=_shown(info.serial))
            return None

    async def _observe_unguarded(
        self, info: DeviceInfo, listed: frozenset[AdbSerial]
    ) -> Device | None:
        if info.state is not AdbConnectionState.DEVICE:
            return await self._registry.record_unreachable(info.serial, info.state)
        try:
            identity = parse_identity(parse_getprop(await self._adb.getprop(info.serial)))
        except DeviceFarmError as err:
            _log.warning("identify_failed", serial=_shown(info.serial), code=err.code)
            return await self._registry.record_unhealthy(info.serial)
        return await self._probe(info.serial, identity, listed)

    async def _probe(
        self, serial: AdbSerial, identity: DeviceIdentity, listed: frozenset[AdbSerial]
    ) -> Device:
        try:
            battery = await self._adb.battery_status(serial)
        except DeviceFarmError as err:
            _log.warning("health_probe_failed", serial=_shown(serial), code=err.code)
            return await self._registry.record_online(
                identity, serial, DeviceHealth.UNHEALTHY, None, listed
            )
        return await self._registry.record_online(
            identity, serial, health_of(battery), battery.level_percent, listed
        )

    async def _reconnect_offline(self) -> None:
        for device in await self._registry.list_devices():
            address = wireless_address(device.adb_serial)
            if device.status is not DeviceStatus.OFFLINE or address is None:
                continue
            try:
                await self._adb.connect(address)
            except DeviceFarmError as err:
                _log.info("reconnect_failed", device_id=device.id, code=err.code)
