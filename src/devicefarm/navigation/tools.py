"""Tool backends for `ui.save_path`, `ui.run_path` and `ui.check_text_layout`.

WP11 owns `navigation/` and `scenarios/`, not `mcp/`, so these functions take the caller and
session as arguments instead of an `McpServices` or an `OwnedSession`; `mcp/` passes its
services in through `create_mcp_server`'s `extra_registrar` hook. The protocols below are what
`mcp/` must satisfy, written from WP11's side so `navigation/` imports nothing from `mcp/`.

Saved-path documents and screen text are untrusted; their limits live in `paths.py` and
`layout.py` and these functions only route work to them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated, Final, Literal, Protocol, runtime_checkable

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
MAX_TOOL_STEPS: Final = 50
# The document's own name rule, checked here before a session is admitted for the call.
type NameArg = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]
_NAME: Final[TypeAdapter[str]] = TypeAdapter(NameArg)


class CallerSession(Protocol):
    """Admits a tool call to the caller's own live session and returns its phone session.

    Implemented in `mcp/` over `SessionGate`: it resolves the session, checks the caller owns
    it and that its lease is live, checks the app is installed, and audits the attempt. WP11
    never sees a serial or a device id, so it cannot act on a phone the caller does not hold.
    """

    async def navigation_session(
        self, caller: str, session_id: SessionId, action: str
    ) -> NavigationSession:
        """Return the session's navigation bound to its installed package and adapter.

        `action` is the tool name, so the audit row it writes names which tool acted; without
        it the trail cannot tell `ui.save_path` from `ui.run_path`.
        """
        ...


@runtime_checkable
class SavedPathRepository(Protocol):
    """Stores and loads saved paths for the caller, per package."""

    async def save_path(self, caller: str, path: SavedPath) -> None:
        """Store `path`; raises `NavPathAlreadyExistsError` if the name is taken."""
        ...

    async def load_path(self, caller: str, package_id: PackageId, name: str) -> SavedPath:
        """Return the caller's saved path; raises `NavPathNotFoundError`."""
        ...


class ScreenBounds(Protocol):
    """The visible rectangle of a phone's screen, in physical pixels."""

    async def screen_bounds(self, session: NavigationSession) -> Bounds:
        """Return the rectangle for this session's phone, display override included.

        Async because the size lives on the phone (`wm size`), which a display override can
        change mid-session; the real implementation cannot answer from memory.
        """
        ...


@dataclass(frozen=True, slots=True)
class NavigationServices:
    """What the navigation tools need, built by the caller like `McpServices`.

    `caller` is the name the server was started for: the tools are built with it already
    bound, so a tool takes no caller argument and cannot be asked to act for anyone else.
    """

    caller: str
    paths: SavedPathRepository
    sessions: CallerSession
    screens: ScreenBounds
    ellipsis: EllipsisHook | None = None


class SavedPathSpec(BaseModel):
    """The caller's request to save an exploration; the package comes from the session."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    version: Literal[1] = 1
    steps: tuple[SavedStep, ...] = Field(min_length=1, max_length=MAX_TOOL_STEPS)


class SavePathResult(BaseModel):
    """Outcome of saving a path."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    package_id: PackageId
    steps: int


class StepTraceEntryResult(BaseModel):
    """One step of a replayed path, as the caller sees it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    index: int
    kind: str
    succeeded: bool
    attempts: int


class RunPathResult(BaseModel):
    """Outcome of replaying a saved path: the step trace, never the screen text."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    name: str
    package_id: PackageId
    steps: int
    trace: tuple[StepTraceEntryResult, ...]


class LayoutFindingResult(BaseModel):
    """One node the check flagged; `message` names the node index, not its text."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    node_index: int
    kind: str
    message: str


class LayoutCheckResult(BaseModel):
    """The findings of `check_text_layout`, plus how much of the screen was checked."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    captured_at: AwareDatetime
    text_nodes: int
    findings: tuple[LayoutFindingResult, ...]


async def save_path_tool(
    services: NavigationServices,
    session_id: SessionId,
    name: NameArg,
    spec: SavedPathSpec,
) -> SavePathResult:
    """Store `spec` under `name` for the session's package.

    Raises:
        pydantic.ValidationError: `spec.steps` break the document rules.
        NavPathAlreadyExistsError: The name is taken for this package.
    """
    # A malformed name is a bad argument and must cost nothing on the phone, so it is refused
    # before the session is admitted.
    validated_name = _NAME.validate_python(name)
    session = await services.sessions.navigation_session(
        services.caller, session_id, "ui.save_path"
    )
    path = SavedPath(name=validated_name, package_id=session.package_id, steps=spec.steps)
    await services.paths.save_path(services.caller, path)
    return SavePathResult(name=path.name, package_id=path.package_id, steps=len(path.steps))


async def run_path_tool(
    services: NavigationServices, session_id: SessionId, name: NameArg
) -> RunPathResult:
    """Replay the saved path `name` on the caller's session.

    Raises:
        NavPathNotFoundError: No such path for the session's package.
        StepFailedError: The path belongs to another package, or a step failed.
    """
    validated_name = _NAME.validate_python(name)
    session = await services.sessions.navigation_session(services.caller, session_id, "ui.run_path")
    path = await services.paths.load_path(services.caller, session.package_id, validated_name)
    trace = await session.run_path(path)
    return RunPathResult(
        name=path.name,
        package_id=path.package_id,
        steps=len(path.steps),
        trace=_trace(trace),
    )


async def check_text_layout_tool(
    services: NavigationServices, session_id: SessionId
) -> LayoutCheckResult:
    """Report the text nodes of the caller's screen that cannot show their text."""
    session = await services.sessions.navigation_session(
        services.caller, session_id, "ui.check_text_layout"
    )
    screen = await session.inspector.inspect(session.serial)
    findings = await check_text_layout(
        screen, await services.screens.screen_bounds(session), session.serial, services.ellipsis
    )
    return LayoutCheckResult(
        captured_at=screen.captured_at,
        text_nodes=len(text_nodes(screen.root)),
        findings=tuple(_finding(finding) for finding in findings),
    )


def _trace(trace: StepTrace) -> tuple[StepTraceEntryResult, ...]:
    return tuple(
        StepTraceEntryResult(
            index=step.index, kind=step.kind, succeeded=step.succeeded, attempts=step.attempts
        )
        for step in trace.steps
    )


def _finding(finding: LayoutFinding) -> LayoutFindingResult:
    return LayoutFindingResult(
        node_index=finding.node_index, kind=finding.kind.value, message=finding.message
    )
