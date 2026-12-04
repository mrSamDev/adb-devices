"""Read access to session rows, for ownership checks."""

from __future__ import annotations

from typing import ClassVar

import aiosqlite
from pydantic import AwareDatetime, BaseModel, ConfigDict

from devicefarm.contracts.errors import DeviceFarmError
from devicefarm.contracts.ids import DeviceId, SessionId
from devicefarm.contracts.states import SessionState


class SessionNotFoundError(DeviceFarmError):
    """No session with the given ID."""

    code: ClassVar[str] = "session_not_found"


class SessionForbiddenError(DeviceFarmError):
    """The session belongs to another caller."""

    code: ClassVar[str] = "session_forbidden"


class SessionRecord(BaseModel):
    """A row of `sessions`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: SessionId
    device_id: DeviceId
    owner: str
    state: SessionState
    created_at: AwareDatetime
    expires_at: AwareDatetime


async def owned_session(
    conn: aiosqlite.Connection, session_id: SessionId, caller: str
) -> SessionRecord:
    """Return the session if `caller` owns it.

    Raises:
        SessionNotFoundError: No such session.
        SessionForbiddenError: Another caller owns it. The owner is not named.
    """
    async with conn.execute(
        "SELECT id, device_id, owner, state, created_at, expires_at FROM sessions WHERE id = ?",
        (session_id,),
    ) as cursor:
        row = await cursor.fetchone()
    if row is None:
        raise SessionNotFoundError(f"no session {session_id}", {"session_id": session_id})
    if row[2] != caller:
        raise SessionForbiddenError(
            f"session {session_id} belongs to another caller; reserve your own device",
            {"session_id": session_id},
        )
    return SessionRecord.model_validate(
        {
            "id": row[0],
            "device_id": row[1],
            "owner": row[2],
            "state": row[3],
            "created_at": row[4],
            "expires_at": row[5],
        }
    )
