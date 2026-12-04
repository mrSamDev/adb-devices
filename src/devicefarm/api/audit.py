"""Audit trail: who called what, on which session, device and build."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC
from typing import TYPE_CHECKING, ClassVar

from devicefarm.contracts.errors import DeviceFarmError, ErrorDetail

if TYPE_CHECKING:
    from collections.abc import Mapping

    import aiosqlite

    from devicefarm.contracts.protocols import Clock


class AuditUnavailableError(DeviceFarmError):
    """An audit row could not be written; the audited action is not performed or is undone."""

    code: ClassVar[str] = "audit_unavailable"


class AuditLog:
    """Appends rows to `audit_events`.

    Args:
        conn: Connection used by nothing else, because each record commits and would
            otherwise commit another component's half-finished transaction.
        clock: Source of the event time.
    """

    def __init__(self, conn: aiosqlite.Connection, clock: Clock) -> None:
        self._conn = conn
        self._clock = clock

    async def record(
        self,
        actor: str,
        action: str,
        *,
        session_id: str | None = None,
        device_id: str | None = None,
        build_id: str | None = None,
        details: Mapping[str, ErrorDetail] | None = None,
    ) -> None:
        """Store one event; `details` must already be free of secrets and untrusted text.

        Raises:
            AuditUnavailableError: The row could not be written.
        """
        try:
            await self._conn.execute(
                "INSERT INTO audit_events (at, actor, action, session_id, device_id, build_id, "
                "details_json) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (
                    self._clock.now().astimezone(UTC).isoformat(),
                    actor,
                    action,
                    session_id,
                    device_id,
                    build_id,
                    json.dumps(dict(details or {}), sort_keys=True),
                ),
            )
            await self._conn.commit()
        except sqlite3.Error as err:
            await self._conn.rollback()
            raise AuditUnavailableError(
                f"audit log is unavailable, so {action} was not accepted; retry later",
                {"action": action},
            ) from err
