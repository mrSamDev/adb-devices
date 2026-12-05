"""WP11's navigation backends, built over the farm's own session gate.

WP11 owns `navigation/` and `scenarios/` but must not own `mcp/`. Its three tools reach a
phone only through this module, which is the single place the authorisation duty is
implemented: ownership, lease liveness, install state, audit and the device lock all come
from `SessionGate` rather than from a declaration a future adapter could satisfy while doing
none of it.

Registration is unconditional on purpose. The security review that prompted this module
(`docs/contract-requests/2026-12-caller-session.md`) found the seam had no implementation
because wiring it was optional; making it optional again would recreate that.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Final

from devicefarm.contracts.models import Bounds
from devicefarm.navigation.paths import SavedPath
from devicefarm.navigation.replay import NavigationSession
from devicefarm.navigation.store import SavedPathStore
from devicefarm.navigation.tools import NavigationServices

if TYPE_CHECKING:
    from devicefarm.contracts.ids import SessionId
    from devicefarm.contracts.models import PackageId
    from devicefarm.mcp.services import McpServices
    from devicefarm.mcp.sessions import SessionGate

# Tools whose steps can tap or type. A replay may do either, so it counts as input.
INPUT_ACTIONS: Final = frozenset({"ui.run_path"})


@dataclass(frozen=True, slots=True)
class GateSessions:
    """`CallerSession` over `SessionGate`: the only implementation of the authorisation duty.

    One `navigation_session` call is one tool call, so the device lock taken here is held for
    the whole replay, exactly as `ui.wait_for` holds it for its attempt loop. Calling this
    twice inside one tool call would re-acquire the same lock and deadlock, so each tool calls
    it once.
    """

    caller: str
    gate: SessionGate
    services: McpServices

    async def navigation_session(
        self, caller: str, session_id: SessionId, action: str
    ) -> NavigationSession:
        """Admit the caller's own live session and bind it to its installed app.

        Raises:
            SessionNotFoundError: No such session, or it belongs to another caller.
            LeaseExpired: The session ended or its lease ran out.
            DeviceUnavailable: The session's device is no longer registered.
            NoAppInstalledError: `app.install` has not run in this session.
            ForegroundMismatchError: An input tool ran while another app was in front.
        """
        session = await self.gate.open(session_id, action)
        app = self.gate.installed(session)
        if action in INPUT_ACTIONS:
            # Taps and keys go to whatever is in front, so a replay must not type a saved
            # password into a notification. The window between this probe and the first input
            # is the same one `ui.tap` has.
            await self.gate.require_foreground(session)
        return NavigationSession(
            session.serial,
            app.package_id,
            self.services.adb,
            self.services.automation,
            self.services.inspector,
            self.services.adapter,
            self.services.clock,
        )


@dataclass(frozen=True, slots=True)
class PhoneScreenBounds:
    """`ScreenBounds` read from the phone, so a display override is honoured.

    Read per call rather than cached: `device.set_display` can change the size mid-session and
    the check that follows must use the current one.
    """

    services: McpServices

    async def screen_bounds(self, session: NavigationSession) -> Bounds:
        """Return the visible rectangle of the session's screen."""
        settings = await self.services.adb.display_settings(session.serial)
        size = settings.override_size or settings.physical_size
        return Bounds(left=0, top=0, right=size.width, bottom=size.height)


@dataclass(frozen=True, slots=True)
class CallerPaths:
    """`SavedPathRepository` over the store, which scopes by package rather than caller.

    Every caller shares one `nav_paths` table: a saved path is reusable knowledge about an
    app, not one caller's private data, and `store.save` refuses a duplicate name per package.
    """

    store: SavedPathStore

    async def save_path(self, caller: str, path: SavedPath) -> None:
        """Store `path`; raises `NavPathAlreadyExistsError` if the name is taken."""
        await self.store.save(path)

    async def load_path(self, caller: str, package_id: PackageId, name: str) -> SavedPath:
        """Return the saved path; raises `NavPathNotFoundError`."""
        return await self.store.load(package_id, name)


def navigation_services(
    services: McpServices, gate: SessionGate, caller: str
) -> NavigationServices:
    """Build WP11's services over this farm's gate, saved-path store and screen bounds."""
    return NavigationServices(
        caller=caller,
        paths=CallerPaths(SavedPathStore(services.sessions_conn, services.clock)),
        sessions=GateSessions(caller, gate, services),
        screens=PhoneScreenBounds(services),
    )
