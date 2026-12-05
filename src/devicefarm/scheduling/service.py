"""Lease lifecycle: select, lease, heartbeat, release and expiry sweep.

Mutual exclusion is `db.leases.acquire_lease`; this module adds selection policy and
the session row. Every state change is a conditional UPDATE checked by `rowcount`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Final

import aiosqlite

from devicefarm.contracts.errors import (
    AdbCommandFailed,
    AdbTimeout,
    DeviceFarmError,
    DeviceUnavailable,
    ErrorDetail,
    LeaseExpired,
)
from devicefarm.contracts.ids import AdbSerial, DeviceId, SessionId
from devicefarm.contracts.models import Device, DisplaySize, Lease
from devicefarm.contracts.protocols import AdbClient, Clock
from devicefarm.contracts.states import DeviceStatus, SessionState
from devicefarm.db.leases import acquire_lease
from devicefarm.scheduling.selection import IDLE_CAP, DeviceCriteria, matches, score

logger = logging.getLogger(__name__)

# Runs after a session ends and before the device becomes available again, e.g. to
# restore display settings. A DeviceFarmError sends the device to `maintenance`.
type CleanupHook = Callable[[DeviceId, AdbSerial], Awaitable[None]]

_DEVICE_FIELDS: Final = (
    "id",
    "hardware_serial",
    "adb_serial",
    "model",
    "manufacturer",
    "api_level",
    "abi",
    "status",
    "health",
    "last_seen_at",
)


@dataclass(frozen=True, slots=True)
class SchedulerSettings:
    """`lease_ttl` is both the initial lease length and each heartbeat's extension."""

    lease_ttl: timedelta
    cleanup_hooks: Sequence[CleanupHook] = ()


@dataclass(frozen=True, slots=True)
class LeaseRequest:
    """Either `device_id` (explicit) or `criteria` (automatic) picks the phone."""

    owner: str
    device_id: DeviceId | None = None
    criteria: DeviceCriteria = field(default_factory=DeviceCriteria)


def _utc_text(moment: datetime) -> str:
    # Same encoding as db.leases, so expiry comparisons are lexical on UTC text.
    return moment.astimezone(UTC).isoformat()


@asynccontextmanager
async def _database_errors(
    operation: str, details: Mapping[str, ErrorDetail]
) -> AsyncIterator[None]:
    try:
        yield
    except sqlite3.Error as err:
        raise DeviceFarmError(
            f"database failure during {operation}; retry later, an expiry sweep repairs "
            "any lease left behind",
            {**details, "sqlite_error": type(err).__name__},
        ) from err


class LeaseService:
    """Leases devices to sessions. One instance per SQLite connection."""

    def __init__(
        self,
        conn: aiosqlite.Connection,
        adb: AdbClient,
        clock: Clock,
        new_session_id: Callable[[], SessionId],
        settings: SchedulerSettings,
    ) -> None:
        self._conn = conn
        self._adb = adb
        self._clock = clock
        self._new_session_id = new_session_id
        self._settings = settings

    async def reserve(self, request: LeaseRequest) -> tuple[SessionId, Lease]:
        """Lease one device for `request.owner` and open its session.

        Raises:
            DeviceUnavailable: The explicit device is not available, or no available
                device matches the criteria.
            DeviceFarmError: The database failed; nothing stays leased.
        """
        session_id = self._new_session_id()
        if request.device_id is not None:
            lease = await self._lease(request.device_id, session_id)
        else:
            lease = await self._lease_best(request.criteria, session_id)
        try:
            await self._open_session(session_id, lease, request.owner)
        except BaseException:
            # The original failure (or cancellation) must reach the caller, not a
            # secondary one from freeing the device.
            try:
                await self._free_device(lease.device_id, session_id, DeviceStatus.AVAILABLE)
            except DeviceFarmError:
                # TODO(WP-14): reconcile devices left leased without an active session.
                logger.exception(
                    "could not free device after failed reservation",
                    extra={"session_id": session_id, "device_id": lease.device_id},
                )
            raise
        return session_id, lease

    async def heartbeat(self, session_id: SessionId) -> Lease:
        """Push the session's expiry to now + ttl.

        Raises:
            LeaseExpired: The session ended or its lease already ran out.
        """
        now = self._clock.now()
        expires_at = now + self._settings.lease_ttl
        async with _database_errors("heartbeat", {"session_id": session_id}):
            session = await self._conn.execute(
                "UPDATE sessions SET heartbeat_at = ?, expires_at = ? "
                "WHERE id = ? AND state = 'active' AND expires_at > ?",
                (_utc_text(now), _utc_text(expires_at), session_id, _utc_text(now)),
            )
            if session.rowcount != 1:
                await self._conn.rollback()
                raise LeaseExpired(
                    f"session {session_id} is not active or its lease expired; reserve again",
                    {"session_id": session_id},
                )
            device = await self._conn.execute(
                "UPDATE devices SET lease_expires_at = ? WHERE lease_id = ? RETURNING id",
                (_utc_text(expires_at), session_id),
            )
            row = await device.fetchone()
            if row is None:
                await self._conn.rollback()
                raise DeviceFarmError(
                    f"session {session_id} is active but holds no device lease",
                    {"session_id": session_id},
                )
            await self._conn.commit()
        return Lease(device_id=DeviceId(row[0]), lease_id=session_id, expires_at=expires_at)

    async def release(self, session_id: SessionId) -> DeviceStatus:
        """End the session, run cleanup hooks and free the device.

        Returns:
            `available`, or `maintenance` if a cleanup hook failed.

        Raises:
            LeaseExpired: The session is unknown or already ended.
        """
        return await self._end(session_id, SessionState.RELEASED)

    async def sweep_until_stopped(self, stop: asyncio.Event, interval_seconds: float) -> None:
        """Sweep every `interval_seconds` until `stop` is set.

        Without this loop nothing reclaims a lease whose owner died: no process renews the
        heartbeat, the row stays `active`, and the phone stays out of the pool until a
        human sweeps it. A failed sweep is logged and retried on the next tick, the same
        way discovery treats a failed pass; cancellation propagates.

        Args:
            stop: Set to end the loop.
            interval_seconds: Delay between sweeps. Must be shorter than the lease TTL, or
                a phone sits dead for a whole interval before anyone notices.
        """
        while not stop.is_set():
            try:
                swept = await self.sweep_expired()
            except DeviceFarmError as err:
                logger.warning(
                    "expiry_sweep_failed", extra={"code": err.code, "error_message": err.message}
                )
            else:
                for session_id in swept:
                    logger.info("lease_expired", extra={"session_id": session_id})
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(stop.wait(), interval_seconds)

    async def sweep_expired(self) -> list[SessionId]:
        """End every active session whose lease ran out; return the ones swept."""
        async with (
            _database_errors("expiry sweep", {}),
            self._conn.execute(
                "SELECT id FROM sessions WHERE state = 'active' AND expires_at <= ? ORDER BY id",
                (_utc_text(self._clock.now()),),
            ) as cursor,
        ):
            expired = [SessionId(row[0]) for row in await cursor.fetchall()]
        swept: list[SessionId] = []
        for session_id in expired:
            try:
                await self._end(session_id, SessionState.EXPIRED)
            except LeaseExpired:
                continue  # released concurrently between the SELECT and the claim
            swept.append(session_id)
        return swept

    async def _end(self, session_id: SessionId, final: SessionState) -> DeviceStatus:
        device_id, adb_serial = await self._session_device(session_id)
        async with _database_errors("session end", {"session_id": session_id}):
            claim = await self._conn.execute(
                "UPDATE sessions SET state = ?, ended_at = ? WHERE id = ? AND state = 'active'",
                (final.value, _utc_text(self._clock.now()), session_id),
            )
            await self._conn.commit()
        if claim.rowcount != 1:
            raise LeaseExpired(
                f"session {session_id} already ended; nothing to release",
                {"session_id": session_id},
            )
        # TODO(WP-14): a crash here leaves the device leased to an ended session.
        # Maintenance until every hook succeeded, so a crash or cancellation mid-cleanup
        # never returns a half-restored phone to the pool.
        status = DeviceStatus.MAINTENANCE
        try:
            if await self._run_cleanup(device_id, adb_serial, session_id):
                status = DeviceStatus.AVAILABLE
        finally:
            await self._free_device(device_id, session_id, status)
        return status

    async def _run_cleanup(
        self, device_id: DeviceId, adb_serial: AdbSerial, session_id: SessionId
    ) -> bool:
        succeeded = True
        for hook in self._settings.cleanup_hooks:
            try:
                await hook(device_id, adb_serial)
            except DeviceFarmError:
                logger.warning(
                    "cleanup hook failed; device goes to maintenance",
                    extra={"session_id": session_id, "device_id": device_id},
                    exc_info=True,
                )
                succeeded = False
        return succeeded

    async def _session_device(self, session_id: SessionId) -> tuple[DeviceId, AdbSerial]:
        async with (
            _database_errors("session lookup", {"session_id": session_id}),
            (
                self._conn.execute(
                    "SELECT d.id, d.adb_serial FROM sessions s "
                    "JOIN devices d ON d.id = s.device_id "
                    "WHERE s.id = ?",
                    (session_id,),
                )
            ) as cursor,
        ):
            row = await cursor.fetchone()
        if row is None:
            raise LeaseExpired(f"session {session_id} does not exist", {"session_id": session_id})
        return DeviceId(row[0]), AdbSerial(row[1])

    async def _lease(self, device_id: DeviceId, session_id: SessionId) -> Lease:
        expires_at = self._clock.now() + self._settings.lease_ttl
        async with _database_errors("lease", {"device_id": device_id}):
            return await acquire_lease(self._conn, device_id, session_id, expires_at)

    async def _lease_best(self, criteria: DeviceCriteria, session_id: SessionId) -> Lease:
        for device in await self._ranked_candidates(criteria):
            try:
                return await self._lease(device.id, session_id)
            except DeviceUnavailable:
                continue  # another reservation took it after we listed candidates
        raise DeviceUnavailable(
            "no available device matches the criteria; relax them or retry later",
            {"criteria": criteria.model_dump_json()},
        )

    async def _open_session(self, session_id: SessionId, lease: Lease, owner: str) -> None:
        now = _utc_text(self._clock.now())
        async with _database_errors("session open", {"session_id": session_id}):
            await self._conn.execute(
                "INSERT INTO sessions "
                "(id, device_id, owner, state, created_at, heartbeat_at, expires_at) "
                "VALUES (?, ?, ?, 'active', ?, ?, ?)",
                (session_id, lease.device_id, owner, now, now, _utc_text(lease.expires_at)),
            )
            await self._conn.commit()

    async def _free_device(
        self, device_id: DeviceId, session_id: SessionId, status: DeviceStatus
    ) -> None:
        async with _database_errors("device release", {"device_id": device_id}):
            cursor = await self._conn.execute(
                "UPDATE devices SET status = ?, lease_id = NULL, lease_expires_at = NULL "
                "WHERE id = ? AND lease_id = ?",
                (status.value, device_id, session_id),
            )
            await self._conn.commit()
        if cursor.rowcount != 1:
            raise DeviceFarmError(
                f"device {device_id} is not leased by session {session_id}; cannot free it",
                {"device_id": device_id, "session_id": session_id},
            )

    async def _ranked_candidates(self, criteria: DeviceCriteria) -> list[Device]:
        now = self._clock.now()
        async with (
            _database_errors("candidate listing", {}),
            self._conn.execute(
                "SELECT id, hardware_serial, adb_serial, model, manufacturer, api_level, abi, "
                "status, health, last_seen_at, "
                "(SELECT MAX(ended_at) FROM sessions WHERE device_id = devices.id) "
                "FROM devices WHERE status = 'available' AND lease_id IS NULL"
            ) as cursor,
        ):
            rows = await cursor.fetchall()
        ranked: list[tuple[float, DeviceId, Device]] = []
        for *columns, last_ended in rows:
            device = Device.model_validate(dict(zip(_DEVICE_FIELDS, columns, strict=True)))
            try:
                display = await self._display_if_needed(criteria, device)
                if not matches(criteria, device, display):
                    continue
                battery = await self._adb.battery_status(device.adb_serial)
            except (AdbCommandFailed, AdbTimeout):
                logger.warning(
                    "probe failed; skipping candidate",
                    extra={"device_id": device.id},
                    exc_info=True,
                )
                continue
            # Never-used devices count as fully idle.
            idle = IDLE_CAP if last_ended is None else now - datetime.fromisoformat(last_ended)
            ranked.append((score(device.health, battery, idle), device.id, device))
        ranked.sort(key=lambda entry: (-entry[0], entry[1]))
        return [device for _, _, device in ranked]

    async def _display_if_needed(
        self, criteria: DeviceCriteria, device: Device
    ) -> DisplaySize | None:
        if not criteria.needs_display:
            return None
        return (await self._adb.display_settings(device.adb_serial)).physical_size
