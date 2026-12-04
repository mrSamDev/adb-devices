"""Release-time cleanup the scheduler runs for every ended session."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from devicefarm.automation.display import DisplayGuard
    from devicefarm.contracts.ids import AdbSerial, DeviceId
    from devicefarm.scheduling.service import CleanupHook


def restore_display_hook(display: DisplayGuard) -> CleanupHook:
    """Return a hook for `SchedulerSettings.cleanup_hooks` that undoes display overrides.

    It runs for release and for expiry sweeps alike, which a call inside `device.release`
    would miss. A failed restore raises `DisplayRestoreError`, so the scheduler sends the
    phone to maintenance.
    """

    async def restore(_: DeviceId, serial: AdbSerial) -> None:
        await display.restore(serial)

    return restore
