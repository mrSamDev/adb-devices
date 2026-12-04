"""Session ownership for tool calls: a foreign session looks exactly like a missing one."""

from __future__ import annotations

from dataclasses import dataclass

from devicefarm.api.sessions import SessionForbiddenError, SessionNotFoundError, owned_session
from devicefarm.contracts.errors import DeviceUnavailable, LeaseExpired
from devicefarm.contracts.ids import AdbSerial, DeviceId, SessionId
from devicefarm.contracts.states import SessionState
from devicefarm.mcp.errors import NoAppInstalledError
from devicefarm.mcp.services import InstalledApp, McpServices


@dataclass(frozen=True, slots=True)
class OwnedSession:
    """A live session the caller owns, with the phone behind it."""

    session_id: SessionId
    device_id: DeviceId
    serial: AdbSerial


class SessionGate:
    """Resolves and audits the session a tool call names.

    Args:
        services: Backends; the session table, registry and audit log are read from here.
        caller: Name from the validated auth configuration; the only owner it may act for.
    """

    def __init__(self, services: McpServices, caller: str) -> None:
        self._services = services
        self._caller = caller

    async def open(self, session_id: SessionId, action: str) -> OwnedSession:
        """Return the caller's live session, auditing the attempt first.

        Raises:
            SessionNotFoundError: No such session, or it belongs to another caller. The two
                cases carry the same message and details and are both audited as denied.
            LeaseExpired: The session ended or its lease ran out.
        """
        services = self._services
        try:
            record = await owned_session(services.sessions_conn, session_id, self._caller)
        except (SessionNotFoundError, SessionForbiddenError):
            await services.audit.record(
                self._caller,
                f"{action}.denied",
                session_id=session_id,
                details={"code": SessionNotFoundError.code},
            )
            raise SessionNotFoundError(
                f"no session {session_id}", {"session_id": session_id}
            ) from None
        if record.state is not SessionState.ACTIVE or record.expires_at <= services.clock.now():
            raise LeaseExpired(
                f"session {session_id} is no longer active; reserve a new device",
                {"session_id": session_id},
            )
        devices = await services.registry.list_devices()
        device = next((d for d in devices if d.id == record.device_id), None)
        if device is None:
            raise DeviceUnavailable(
                f"the device of session {session_id} is no longer registered",
                {"session_id": session_id, "device_id": record.device_id},
            )
        await services.audit.record(
            self._caller, action, session_id=session_id, device_id=record.device_id
        )
        return OwnedSession(session_id, record.device_id, device.adb_serial)

    def installed(self, session: OwnedSession) -> InstalledApp:
        """The build this session installed.

        Raises:
            NoAppInstalledError: `app.install` has not run in this session.
        """
        app = self._services.installed.get(session.session_id)
        if app is None:
            raise NoAppInstalledError(
                f"session {session.session_id} has no installed app; call app.install first",
                {"session_id": session.session_id},
            )
        return app
