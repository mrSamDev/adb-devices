"""Tool backends for the `ui.save_path`, `ui.run_path` and `ui.check_text_layout` tools.

WP11 owns `navigation/` and `scenarios/`, not `mcp/`, so these functions take the caller and
session as arguments instead of an `McpServices` or an `OwnedSession`: the `mcp/` package
wires them in through `create_mcp_server`'s `extra_registrar` hook. The two protocols below
are what `mcp/` must satisfy to pass its services through, written from WP11's side so
`navigation/` does not import the MCP layer.

Screen text and saved-path documents are untrusted; every limit they are held to lives in
`paths.py` and `layout.py`, and these functions only route work to them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Final, Protocol, runtime_checkable

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter

from devicefarm.contracts.ids import SessionId
from devicefarm.contracts.models import Bounds, PackageId
from devicefarm.navigation.layout import (
    EllipsisHook,
    LayoutFinding,
    check_text_layout,
    text_nodes,
)
from devicefarm.navigation.paths import SavedPath, SavedStep
from devicefarm.navigation.replay import NavigationSession, StepTrace

MAX_NAME_ARG_CHARS: Final = 64
# Same shape as `SavedPathName`; checked here first so an over-long name fails as an argument
# error before a session is admitted for it.
_NameArg = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]
_NAME: Final[TypeAdapter[str]] = TypeAdapter(_NameArg)

type NameArg = Annotated[str, Field(min_length=1, max_length=MAX_NAME_ARG_CHARS)]


class CallerSession(Protocol):
    """Admits a tool call to the caller's own live session and returns its phone session.

    Implemented in `mcp/` on top of `SessionGate`: it resolves the session, checks the caller
    owns it, checks its lease, checks the app is installed, and audits the attempt. WP11 never
    sees a serial or a device id, so it cannot act on a phone the caller does not hold.
    """

    async def navigation_session(self, caller: str, session_id: SessionId) -> NavigationSession:
        """Return the session's phone navigation bound to its installed package."""
        ...


@runtime_checkable
class SavedPathRepository(Protocol):
    """Stores and loads saved paths for the caller, scoped per package."""

    async def save_path(self, caller: str, path: SavedPath) -> None:
        """Store `path`; raises `NavPathAlreadyExistsError` if the name is taken."""
        ...

    async def load_path(self, caller: str, package_id: PackageId, name: str) -> SavedPath:
        """Return the caller's saved path; raises `NavPathNotFoundError`."""
        ...


class ScreenBounds(Protocol):
    """The visible rectangle of a phone's screen, in physical pixels."""

    def screen_bounds(self, session: NavigationSession) -> Bounds:
        """Return the rectangle for this session's phone, override included."""
        ...


@dataclass(frozen=True, slots=True)
class NavigationServices:
    """What the navigation tools need, built by the caller like `McpServices`."""

    paths: SavedPathRepository
    sessions: CallerSession
    screens: ScreenBounds
    ellipsis: EllipsisHook | None = None


class SavePathResult(BaseModel):
    """Outcome of saving a path."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    package_id: PackageId
    steps: int


class RunPathResult(BaseModel):
    """Outcome of replaying a saved path: the step trace, not the screen text."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    package_id: PackageId
    steps: int
    trace: StepTrace


class LayoutCheckResult(BaseModel):
    """The findings of `check_text_layout`, plus what the check looked at."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    captured_at: AwareDatetime
    text_nodes: int
    findings: tuple[LayoutFinding, ...]


async def save_path_tool(
    services: NavigationServices,
    caller: str,
    session_id: SessionId,
    name: NameArg,
    steps: tuple[SavedStep, ...],
) -> SavePathResult:
    """Store `steps` under `name` for the session's package.

    Raises:
        pydantic.ValidationError: `name` or `steps` break the document rules.
        NavPathAlreadyExistsError: The name is taken for this package.
    """
    # The name is checked before the session is admitted: a malformed argument must cost
    # nothing on the phone. Step limits are the document's own and are checked with it.
    submission_name = _NAME.validate_python(name)
    session = await services.sessions.navigation_session(caller, session_id)
    submission = SavedPath(name=submission_name, package_id=session.package_id, steps=steps)
    await services.paths.save_path(caller, submission)
    return SavePathResult(
        name=submission.name, package_id=submission.package_id, steps=len(submission.steps)
    )


async def run_path_tool(
    services: NavigationServices, caller: str, session_id: SessionId, name: NameArg
) -> RunPathResult:
    """Replay the saved path `name` on the caller's session.

    Raises:
        NavPathNotFoundError: No such path for the session's package.
        StepFailedError: The path belongs to another package, or a step failed.
    """
    loaded_name = _NAME.validate_python(name)
    session = await services.sessions.navigation_session(caller, session_id)
    path = await services.paths.load_path(caller, session.package_id, loaded_name)
    trace = await session.run_path(path)
    return RunPathResult(
        name=path.name, package_id=path.package_id, steps=len(path.steps), trace=trace
    )


async def check_text_layout_tool(
    services: NavigationServices, caller: str, session_id: SessionId
) -> LayoutCheckResult:
    """Report the text nodes of the caller's screen that cannot show their text."""
    session = await services.sessions.navigation_session(caller, session_id)
    screen = await session.inspector.inspect(session.serial)
    findings = await check_text_layout(
        screen, services.screens.screen_bounds(session), session.serial, services.ellipsis
    )
    return LayoutCheckResult(
        captured_at=screen.captured_at,
        text_nodes=len(text_nodes(screen.root)),
        findings=tuple(findings),
    )


