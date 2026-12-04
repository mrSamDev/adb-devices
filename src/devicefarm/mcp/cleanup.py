"""Release-time cleanup the scheduler runs for every ended session."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from devicefarm.automation.display import DisplayGuard
    from devicefarm.contracts.ids import AdbSerial, DeviceId
    from devicefarm.contracts.protocols import AdbClient
    from devicefarm.mcp.services import DeviceLocks, PhoneRecords
    from devicefarm.scheduling.service import CleanupHook


def restore_display_hook(display: DisplayGuard, locks: DeviceLocks) -> CleanupHook:
    """Return a hook for `SchedulerSettings.cleanup_hooks` that undoes display overrides.

    It runs for release and for expiry sweeps alike, after any tool call still acting on the
    device has finished. A failed restore raises `DisplayRestoreError`, so the scheduler
    sends the phone to maintenance.
    """

    async def restore(device_id: DeviceId, serial: AdbSerial) -> None:
        async with locks.of(device_id):
            await display.restore(serial)

    return restore


def clear_app_state_hook(adb: AdbClient, records: PhoneRecords, locks: DeviceLocks) -> CleanupHook:
    """Return a hook that clears the data of every package installed on the phone this lease.

    `records` and `locks` must be the objects handed to `McpServices`. The hook waits for
    tool calls still acting on the device, forgets the phone's build and screenshot usage,
    then clears each package. A package leaves the record only once its data was cleared;
    an `AdbCommandFailed` or `AdbTimeout` propagates, so the scheduler sends the phone to
    maintenance instead of lending it to the next agent with the previous tenant's data on
    it. The record is in memory, so after a farm restart it is gone (needs a table; see the
    WP-08 report).
    """

    async def clear(device_id: DeviceId, serial: AdbSerial) -> None:
        async with locks.of(device_id):
            records.installed.pop(serial, None)
            records.screenshot_usage.pop(serial, None)
            packages = records.installed_packages.get(serial, set())
            for package_id in sorted(packages):
                await adb.clear_data(serial, package_id)
                packages.discard(package_id)
            records.installed_packages.pop(serial, None)

    return clear
