"""Replay a saved path on one phone, recording a trace of what each step did.

Every step goes through `UiAutomation`, which checks coordinates against the screen and the
text against what `input text` can type, so a saved path cannot reach adb with an argument
the `ui.*` tools would refuse. The trace is the evidence a scenario run reports: step
index, kind, whether it matched, and how many screen reads a wait needed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar, Final

from pydantic import TypeAdapter, ValidationError

from devicefarm.automation.selectors import Selector, find_nodes
from devicefarm.automation.service import UiAutomation
from devicefarm.contracts.errors import DeviceFarmError, ErrorDetail
from devicefarm.contracts.ids import AdbSerial
from devicefarm.contracts.models import AppUri, PackageId
from devicefarm.contracts.protocols import AdbClient, AppAdapter, Clock, Inspector
from devicefarm.navigation.paths import (
    BackStep,
    EnterTextStep,
    RouteStep,
    SavedPath,
    SavedStep,
    SwipeStep,
    TapStep,
    WaitStep,
)

# Same ceiling `ui.wait_for` accepts, so a saved wait cannot poll harder than a live one.
MAX_WAIT_ATTEMPTS: Final = 10
# Same ceiling `ui.open_route` accepts, so a saved route step cannot send more than a live one.
MAX_ROUTE_CHARS: Final = 200
_APP_URI: Final[TypeAdapter[str]] = TypeAdapter(AppUri)


class RouteOpenError(DeviceFarmError):
    """The adapter's URI for a route is not a safe deep link, or opening it failed."""

    code: ClassVar[str] = "route_open_failed"


class WaitTimedOutError(DeviceFarmError):
    """No screen read within `max_attempts` showed the awaited element."""

    code: ClassVar[str] = "wait_timed_out"


class StepFailedError(DeviceFarmError):
    """A step failed; `code` is the failing step's own error code.

    Copies the step's code so a result names why the step failed rather than a generic replay
    error. The original error stays as `__cause__`, so a handler can reach the
    `SelectorNotFound` or `AdbCommandFailed` behind it.
    """

    def __init__(self, message: str, details: dict[str, ErrorDetail], *, code: str) -> None:
        super().__init__(message, details)
        self.code = code  # type: ignore[misc]  # per-instance override of the class default


@dataclass(frozen=True, slots=True)
class StepTraceEntry:
    """What one step did."""

    index: int
    kind: str
    succeeded: bool
    attempts: int = 1


@dataclass(frozen=True, slots=True)
class StepTrace:
    """The steps of one replay, in order, including the step that failed."""

    steps: tuple[StepTraceEntry, ...] = ()


async def open_route(
    adb: AdbClient, adapter: AppAdapter, serial: AdbSerial, package_id: PackageId, route: str
) -> None:
    """Open `route` through the adapter's URI template, restricted to `package_id`.

    The adapter builds the URI, so it is validated here as a deep link before it reaches
    adb: a template or route that yields a blocked scheme must never reach the phone.

    Raises:
        RouteOpenError: The route is over `MAX_ROUTE_CHARS`, the URI is not a safe app URI, or
            adb refused to open it.
    """
    if not 1 <= len(route) <= MAX_ROUTE_CHARS:
        raise RouteOpenError(
            f"a route must be 1-{MAX_ROUTE_CHARS} characters, got {len(route)}; "
            "check the route the saved path names",
            {"package_id": package_id, "route_length": len(route)},
        )
    try:
        uri = _APP_URI.validate_python(adapter.route_uri(route))
    except ValidationError as err:
        raise RouteOpenError(
            "that route does not produce a deep link the farm can open; check the route "
            "name and the app's route template",
            {"package_id": package_id, "route_length": len(route)},
        ) from err
    try:
        await adb.open_uri(serial, uri, package_id)
    except (DeviceFarmError, ValidationError) as err:
        # `AdbClient.open_uri` validates the same URI again and may raise a bare pydantic
        # error; without it here a bad template would reach the caller untyped.
        raise RouteOpenError(
            f"opening route {route!r} failed: {err}",
            {"package_id": package_id, "route_length": len(route)},
        ) from err


@dataclass(slots=True)
class _Run:
    """Mutable state of one replay; separate from the session so the trace survives a raise."""

    steps: tuple[SavedStep, ...]
    entries: list[StepTraceEntry] = field(default_factory=list)


class NavigationSession:
    """Runs saved paths and scenarios against one phone's installed package."""

    def __init__(  # noqa: PLR0917  # the parts of one phone session, all required
        self,
        serial: AdbSerial,
        package_id: PackageId,
        adb: AdbClient,
        automation: UiAutomation,
        inspector: Inspector,
        adapter: AppAdapter,
        clock: Clock,
    ) -> None:
        self.serial = serial
        self.package_id = package_id
        self.adb = adb
        self.automation = automation
        self.inspector = inspector
        self.adapter = adapter

    async def run_path(self, path: SavedPath) -> StepTrace:
        """Replay `path` against this session's phone.

        Raises:
            StepFailedError: The path belongs to another package, or a step failed.
        """
        if path.package_id != self.package_id:
            raise StepFailedError(
                f"saved path {path.name!r} was recorded for {path.package_id}, but this "
                f"session runs {self.package_id}; save a path for this app",
                {"name": path.name, "package_id": path.package_id},
                code="nav_path_package_mismatch",
            )
        return await self.run(path.steps)

    async def run(self, steps: tuple[SavedStep, ...]) -> StepTrace:
        """Run `steps` in order and return the trace.

        Raises:
            StepFailedError: A step failed; the trace is then on the `StepRun` handed out by
                `start`, so an interrupted run still reports what it did.
        """
        return await self.start(steps)()

    def start(self, steps: tuple[SavedStep, ...]) -> _StepRun:
        """Begin a replay; the trace is readable as it goes, so a failure keeps it."""
        return _StepRun(self, steps)

    async def run_indexed(self, indexed: tuple[int, SavedStep]) -> int:
        """Run the step as step number `indexed[0]` of a wider run and record it there.

        A scenario has its own step numbering and trace, so it runs saved steps through here
        instead of repeating the dispatch. The tuple keeps the index and step adjacent rather
        than relying on argument order for the same pair.

        Returns:
            How many screen reads the step needed, 1 for a single action.

        Raises:
            StepFailedError: The step failed; `details["step_index"]` is `indexed[0]`.
        """
        return await _StepRun(self, (indexed[1],)).run_numbered(indexed[0])

    async def wait_for(self, target: Selector, max_attempts: int, index: int) -> int:
        """Read the screen until `target` matches; return the attempt that matched.

        Args:
            target: What must appear on screen.
            max_attempts: Screen reads before giving up; the caller has bounded it.
            index: Step index, for the error's details.

        Raises:
            WaitTimedOutError: No attempt matched.
        """
        for attempt in range(1, max_attempts + 1):
            hierarchy = await self.inspector.inspect(self.serial)
            if find_nodes(hierarchy.root, target, self.adapter):
                return attempt
        raise WaitTimedOutError(
            f"no element matched after {max_attempts} reads of the screen; "
            "check the selector against ui.inspect",
            {"step_index": index, "attempts": max_attempts},
        )


class _StepRun:
    """One replay in progress; awaiting it runs the steps and keeps the trace on failure."""

    def __init__(self, session: NavigationSession, steps: tuple[SavedStep, ...]) -> None:
        self._session = session
        self._state = _Run(steps)

    @property
    def trace(self) -> StepTrace:
        return StepTrace(tuple(self._state.entries))

    async def __call__(self) -> StepTrace:
        for index, step in enumerate(self._state.steps):
            attempts = await self._run_step(index, step)
            self._state.entries.append(StepTraceEntry(index, step.kind, True, attempts))
        return self.trace

    async def run_numbered(self, index: int) -> int:
        """Run the single step as `index`, keeping failure details under that number."""
        step = self._state.steps[0]
        attempts = await self._run_step(index, step)
        self._state.entries.append(StepTraceEntry(index, step.kind, True, attempts))
        return attempts

    async def _run_step(self, index: int, step: SavedStep) -> int:
        """Run one step; return how many screen reads it took (1 for a single action)."""
        session = self._session
        try:
            match step:
                case RouteStep():
                    await open_route(
                        session.adb,
                        session.adapter,
                        session.serial,
                        session.package_id,
                        step.route,
                    )
                case TapStep():
                    await session.automation.tap(session.serial, step.target)
                case EnterTextStep():
                    await session.automation.input_text(session.serial, step.text)
                case SwipeStep():
                    await session.automation.swipe(
                        session.serial, step.start, step.end, step.duration_ms
                    )
                case BackStep():
                    await session.automation.press_back(session.serial)
                case WaitStep():
                    return await session.wait_for(step.target, step.max_attempts, index)
                case _:
                    # Unreachable through `SavedPath`, which refuses an unknown kind; a future
                    # step kind added to the union but not here lands in this branch.
                    raise StepFailedError(
                        f"step {index} has an unknown kind {step.kind!r}",
                        {"step_index": index, "kind": step.kind},
                        code="unknown_step_kind",
                    )
        except WaitTimedOutError as err:
            # Recorded before propagating, like every other failure: a scenario that dies in a
            # wait is the case whose trace matters most.
            self._state.entries.append(StepTraceEntry(index, step.kind, False))
            raise StepFailedError(
                f"step {index} ({step.kind}) failed: {err.message}",
                {"step_index": index, "kind": step.kind},
                code=err.code,
            ) from err
        except DeviceFarmError as err:
            self._state.entries.append(StepTraceEntry(index, step.kind, False))
            raise StepFailedError(
                f"step {index} ({step.kind}) failed: {err.message}",
                {"step_index": index, "kind": step.kind},
                code=err.code,
            ) from err
        return 1
