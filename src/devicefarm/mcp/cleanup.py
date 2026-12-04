"""Release-time cleanup the scheduler runs for every ended session."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from devicefarm.automation.display import DisplayGuard
    from devicefarm.contracts.ids import AdbSerial, DeviceId
    from devicefarm.contracts.models import PackageId
    from devicefarm.contracts.protocols import AdbClient
    from devicefarm.scheduling.service import CleanupHook


def restore_display_hook(display: DisplayGuard) -> CleanupHook:
    """Return a hook for `SchedulerSettings.cleanup_hooks` that undoes display overrides.

    It runs for release and for expiry sweeps alike. A failed restore raises
    `DisplayRestoreError`, so the scheduler sends the phone to maintenance.
    """

    async def restore(_: DeviceId, serial: AdbSerial) -> None:
        await display.restore(serial)

    return restore


def clear_app_state_hook(
    adb: AdbClient, installed_packages: dict[AdbSerial, set[PackageId]]
) -> CleanupHook:
    """Return a hook that clears the data of every package installed on the phone this lease.

    `installed_packages` must be the dict handed to `McpServices`. A package leaves the set
    only once its data was cleared; an `AdbCommandFailed` or `AdbTimeout` propagates, so the
    scheduler sends the phone to maintenance instead of lending it to the next agent with
    the previous tenant's data on it. The set lives in memory, so after a farm restart the
    record is gone (needs a table; see the WP-08 report).
    """

    async def clear(_: DeviceId, serial: AdbSerial) -> None:
        for package_id in sorted(installed_packages.get(serial, ())):
            await adb.clear_data(serial, package_id)
            installed_packages[serial].discard(package_id)
        installed_packages.pop(serial, None)

    return clear
