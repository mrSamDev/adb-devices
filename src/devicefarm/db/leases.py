"""The atomic lease statement. Scheduling policy around it belongs to WP04."""

from __future__ import annotations

from datetime import UTC, datetime

import aiosqlite

from devicefarm.contracts.errors import DeviceUnavailable
from devicefarm.contracts.ids import DeviceId, SessionId
from devicefarm.contracts.models import Lease


async def acquire_lease(
    conn: aiosqlite.Connection, device_id: DeviceId, lease_id: SessionId, expires_at: datetime
) -> Lease:
    """Lease `device_id` under `lease_id` if, and only if, it is available and unleased.

    The lease ID is the ID of the session that holds the lease, so `devices.lease_id`
    joins to `sessions.id`.

    A single conditional UPDATE is the whole mutual exclusion: two callers can never
    both see rowcount 1 for the same device.

    Raises:
        DeviceUnavailable: The device does not exist, is leased, or is not `available`.
    """
    # Validated before the UPDATE so a naive `expires_at` cannot commit a lease;
    # stored as UTC so expiry sweeps can compare the text lexically.
    lease = Lease(device_id=device_id, lease_id=lease_id, expires_at=expires_at)
    cursor = await conn.execute(
        "UPDATE devices SET lease_id = ?, status = 'leased', lease_expires_at = ? "
        "WHERE id = ? AND lease_id IS NULL AND status = 'available'",
        (lease_id, lease.expires_at.astimezone(UTC).isoformat(), device_id),
    )
    # Commits here so the lease is visible to other connections before returning;
    # WP04 must not call this inside a wider transaction it expects to roll back.
    await conn.commit()
    if cursor.rowcount != 1:
        raise DeviceUnavailable(
            f"device {device_id} is not available for lease; choose another or retry later",
            {"device_id": device_id, "lease_id": lease_id},
        )
    return lease
