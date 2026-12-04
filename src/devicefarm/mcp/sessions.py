"""Session ownership for tool calls: a foreign session looks exactly like a missing one."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime

from devicefarm.api.sessions import (
    SessionForbiddenError,
    SessionNotFoundError,
    SessionRecord,
    owned_session,
)
from devicefarm.contracts.errors import DeviceUnavailable, LeaseExpired
from devicefarm.contracts.ids import AdbSerial, BuildId, DeviceId, SessionId
from devicefarm.contracts.states import SessionState
from devicefarm.mcp.errors import SESSION_IN_CALL, ForegroundMismatchError, NoAppInstalledError
from devicefarm.mcp.services import InstalledApp, McpServices


@dataclass(frozen=True, slots=True)
class OwnedSession:
    """A live session the caller owns, with the phone behind it."""

    session_id: SessionId
    device_id: DeviceId
    serial: AdbSerial
    created_at: datetime


_HELD_LOCKS: ContextVar[AsyncExitStack | None] = ContextVar("held_device_locks", default=None)


@asynccontextmanager
async def holding_device_locks() -> AsyncIterator[None]:
    """Scope of one tool call: device locks taken by `SessionGate.open` are released at exit."""
    async with AsyncExitStack() as stack:
        token = _HELD_LOCKS.set(stack)
        session_token = SESSION_IN_CALL.set(None)
        try:
            yield
        finally:
            SESSION_IN_CALL.reset(session_token)
            _HELD_LOCKS.reset(token)


class SessionGate:
    """Resolves and audits the session a tool call names.

    Args:
        services: Backends; the session table, registry and audit log are read from here.
        caller: Name from the validated auth configuration; the only owner it may act for.
    """

    def __init__(self, services: McpServices, caller: str) -> None:
        self._services = services
        self._caller = caller

    async def open(
        self, session_id: SessionId, action: str, build_id: BuildId | None = None
    ) -> OwnedSession:
        """Admit a call to the caller's live session and hold its device until the call ends.

        The device lock is released when `holding_device_locks` exits (the server wraps every
        tool call in it), so the cleanup hooks of a release or expiry wait for the call and a
        call that starts after cleanup is refused. Everything is checked again under the lock.

        Raises:
            RuntimeError: Called outside `holding_device_locks`.
            SessionNotFoundError: See `check`.
            LeaseExpired: See `check`.
            DeviceUnavailable: See `check`.
        """
        held = _HELD_LOCKS.get()
        if held is None:
            raise RuntimeError("SessionGate.open must run inside holding_device_locks")
        record = await self._record(session_id, action)
        await held.enter_async_context(self._services.locks.of(record.device_id))
        return await self._admit(await self._record(session_id, action), action, build_id)

    async def check(
        self, session_id: SessionId, action: str, build_id: BuildId | None = None
    ) -> OwnedSession:
        """Return the caller's live session without holding its device, auditing the attempt.

        For `device.release` and `device.heartbeat`, which must not wait for (or deadlock
        with) the cleanup that takes the device lock.

        Raises:
            SessionNotFoundError: No such session, or it belongs to another caller. The two
                cases carry the same message and details and are both audited as denied.
            LeaseExpired: The session ended or its lease ran out (audited as denied).
            DeviceUnavailable: The session's device is no longer registered (audited as denied).
        """
        return await self._admit(await self._record(session_id, action), action, build_id)

    async def _record(self, session_id: SessionId, action: str) -> SessionRecord:
        try:
            return await owned_session(self._services.sessions_conn, session_id, self._caller)
        except (SessionNotFoundError, SessionForbiddenError):
            await self._deny(action, session_id, SessionNotFoundError.code)
            raise SessionNotFoundError(
                f"no session {session_id}", {"session_id": session_id}
            ) from None

    async def _admit(
        self, record: SessionRecord, action: str, build_id: BuildId | None
    ) -> OwnedSession:
        services = self._services
        session_id = record.id
        if record.state is not SessionState.ACTIVE or record.expires_at <= services.clock.now():
            await self._deny(action, session_id, LeaseExpired.code, record.device_id)
            raise LeaseExpired(
                f"session {session_id} is no longer active; reserve a new device",
                {"session_id": session_id},
            )
        devices = await services.registry.list_devices()
        device = next((d for d in devices if d.id == record.device_id), None)
        if device is None:
            await self._deny(action, session_id, DeviceUnavailable.code, record.device_id)
            raise DeviceUnavailable(
                f"the device of session {session_id} is no longer registered",
                {"session_id": session_id, "device_id": record.device_id},
            )
        await services.audit.record(
            self._caller,
            action,
            session_id=session_id,
            device_id=record.device_id,
            build_id=build_id,
        )
        SESSION_IN_CALL.set(session_id)
        return OwnedSession(session_id, record.device_id, device.adb_serial, record.created_at)

    def installed(self, session: OwnedSession) -> InstalledApp:
        """The build this session installed.

        Raises:
            NoAppInstalledError: `app.install` has not run in this session.
        """
        app = self._services.records.installed.get(session.serial)
        if app is None:
            raise NoAppInstalledError(
                f"session {session.session_id} has no installed app; call app.install first",
                {"session_id": session.session_id},
            )
        return app

    async def require_foreground(self, session: OwnedSession) -> InstalledApp:
        """Return the installed app after checking it is the one on screen.

        Taps and keys go to whatever is in front, so without this check a notification,
        the launcher or another app could receive an agent's input.

        Raises:
            NoAppInstalledError: Nothing was installed in this session.
            ForegroundMismatchError: Another package, or none, is in front.
        """
        app = self.installed(session)
        shown = await self._services.foreground.foreground_package(session.serial)
        if shown != app.package_id:
            raise ForegroundMismatchError(
                f"session {session.session_id} is not showing its app; "
                "call app.launch or ui.open_route first",
                {"session_id": session.session_id},
            )
        return app

    async def _deny(
        self, action: str, session_id: SessionId, code: str, device_id: DeviceId | None = None
    ) -> None:
        await self._services.audit.record(
            self._caller,
            f"{action}.denied",
            session_id=session_id,
            device_id=device_id,
            details={"code": code},
        )
