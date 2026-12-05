"""Scenarios: a saved path plus assertions, replayed on one session and traced per step.

A scenario is a job (`JobState`/kind `scenario`); this module is only what the job runs, so
it starts no task and keeps no state between calls. Assertions read the hierarchy through the
session's `Inspector`, the same source `ui.inspect` uses, so a scenario can only claim what a
caller could have seen.
"""

from __future__ import annotations

from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from devicefarm.automation.selectors import Selector, find_nodes, resolve_node
from devicefarm.contracts.errors import DeviceFarmError, ErrorDetail
from devicefarm.contracts.models import PackageId
from devicefarm.navigation.paths import (
    BackStep,
    EnterTextStep,
    RouteStep,
    SavedStep,
    SwipeStep,
    TapStep,
)
from devicefarm.navigation.replay import (
    NavigationSession,
    StepFailedError,
    StepTrace,
    StepTraceEntry,
)

MAX_SCENARIO_STEPS: Final = 50
MAX_ASSERT_ATTEMPTS: Final = 10
# A screen text is untrusted and long; a mismatch reports its length, not its content.
MAX_EXPECTED_TEXT_CHARS: Final = 200


class _Document(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class AssertVisibleStep(_Document):
    """Require that `target` matches on screen within `attempts` reads."""

    kind: Literal["assert_visible"]
    target: Selector
    attempts: int = Field(default=1, ge=1, le=MAX_ASSERT_ATTEMPTS)


class AssertTextStep(_Document):
    """Require that the single node `target` matches shows exactly `text`."""

    kind: Literal["assert_text"]
    target: Selector
    text: str = Field(max_length=MAX_EXPECTED_TEXT_CHARS)


type ScenarioStep = SavedStep | AssertVisibleStep | AssertTextStep


class Scenario(_Document):
    """A named run for one package.

    `package_id` is checked by `run_scenario` against the session, so a scenario recorded for
    another app cannot assert against this one's screen.
    """

    version: Literal[1] = 1
    name: Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")]
    package_id: PackageId
    steps: tuple[ScenarioStep, ...] = Field(min_length=1, max_length=MAX_SCENARIO_STEPS)


class ScenarioFailedError(DeviceFarmError):
    """A scenario step failed or its assertion did not hold.

    `code` is the failing step's own code when the step raised, `assertion_failed` when an
    assertion did not hold. The caller's `__cause__` is the original error, so a handler can
    reach the `SelectorNotFound` or `AdbCommandFailed` that actually stopped the run.
    """

    def __init__(self, message: str, details: dict[str, ErrorDetail], *, code: str) -> None:
        super().__init__(message, details)
        self.code = code  # type: ignore[misc]  # per-instance override of the class default


class ScenarioRun:
    """A scenario about to run; `trace` fills as steps complete, so a failure keeps them."""

    def __init__(self, scenario: Scenario, session: NavigationSession) -> None:
        self._scenario = scenario
        self._session = session
        self._entries: list[StepTraceEntry] = []
        if scenario.package_id != session.package_id:
            raise ValueError(
                f"scenario {scenario.name!r} is for {scenario.package_id}, not {session.package_id}"
            )

    @property
    def trace(self) -> StepTrace:
        """Steps finished so far, including the one that failed."""
        return StepTrace(tuple(self._entries))

    async def __call__(self) -> StepTrace:
        """Run the scenario and return its trace.

        Raises:
            ScenarioFailedError: A step failed or an assertion did not hold.
        """
        try:
            await self._run()
        except _StepFailedError as failure:
            self._entries.append(StepTraceEntry(failure.index, failure.kind, False))
            # `_StepFailedError` is how the trace is kept; the caller sees only the step's error,
            # chained to the `SelectorNotFound` or `AdbCommandFailed` that stopped the run.
            raise failure.error from failure.error.__cause__
        return self.trace

    async def _run(self) -> None:
        for index, step in enumerate(self._scenario.steps):
            self._entries.append(
                StepTraceEntry(index, step.kind, True, await self._run_step(index, step))
            )

    async def _run_step(self, index: int, step: ScenarioStep) -> int:
        match step:
            case AssertVisibleStep():
                return await self._assert_visible(index, step)
            case AssertTextStep():
                return await self._assert_text(index, step)
            case RouteStep() | TapStep() | EnterTextStep() | SwipeStep() | BackStep():
                await self._run_saved_step(index, step)
                return 1
            case _:
                raise _StepFailedError(
                    index,
                    step.kind,
                    ScenarioFailedError(
                        f"scenario step {index} has an unknown kind {step.kind!r}",
                        {"step_index": index, "kind": step.kind},
                        code="unknown_step_kind",
                    ),
                )

    async def _run_saved_step(self, index: int, step: SavedStep) -> None:
        """Run one saved-path step through the session, at its position in this scenario."""
        try:
            await self._session.run_indexed((index, step))
        except StepFailedError as failure:
            # The session already numbered the step and copied its code. Setting `__cause__` by
            # hand keeps the chain `ScenarioFailedError -> SelectorNotFound...`: a raise here
            # would link the wrapper to the session's error instead.
            error = ScenarioFailedError(
                f"scenario step {index} ({step.kind}) failed: {failure.message}",
                {"step_index": index, "kind": step.kind},
                code=failure.code,
            )
            error.__cause__ = failure.__cause__
            raise _StepFailedError(index, step.kind, error) from None

    async def _assert_visible(self, index: int, step: AssertVisibleStep) -> int:
        hierarchy = self._session
        for attempt in range(1, step.attempts + 1):
            root = (await hierarchy.inspector.inspect(hierarchy.serial)).root
            if find_nodes(root, step.target, hierarchy.adapter):
                return attempt
        raise _StepFailedError(
            index,
            step.kind,
            ScenarioFailedError(
                f"assert_visible at step {index}: no element matched after {step.attempts} "
                "reads of the screen; check the selector against ui.inspect",
                {"step_index": index, "kind": step.kind, "attempts": step.attempts},
                code="assertion_failed",
            ),
        )

    async def _assert_text(self, index: int, step: AssertTextStep) -> int:
        session = self._session
        root = (await session.inspector.inspect(session.serial)).root
        try:
            node = resolve_node(root, step.target, session.adapter)
        except DeviceFarmError as err:
            raise _StepFailedError(
                index,
                step.kind,
                ScenarioFailedError(
                    f"assert_text at step {index}: {err.message}",
                    {"step_index": index, "kind": step.kind},
                    code=err.code,
                ),
            ) from err
        if node.text != step.text:
            raise _StepFailedError(
                index,
                step.kind,
                ScenarioFailedError(
                    f"assert_text at step {index}: the element's text differs from the expected "
                    f"{len(step.text)} characters",
                    {
                        "step_index": index,
                        "kind": step.kind,
                        "expected_length": len(step.text),
                        "actual_length": len(node.text or ""),
                    },
                    code="assertion_failed",
                ),
            )
        return 1


class _StepFailedError(Exception):  # control flow, never raised to a caller
    """Carries the index and kind out of the step loop so the trace records the failure."""

    def __init__(
        self,
        index: int,
        kind: str,
        error: ScenarioFailedError,
        cause: DeviceFarmError | None = None,
    ) -> None:
        super().__init__(error.message)
        self.index = index
        self.kind = kind
        self.error = error
        self.cause = cause


def run_scenario(scenario: Scenario, session: NavigationSession) -> ScenarioRun:
    """Prepare a scenario for `session`; await the result to run it.

    Raises:
        ValueError: `scenario.package_id` is not the session's package.
    """
    return ScenarioRun(scenario, session)


def parse_scenario(raw: object) -> Scenario:
    """Validate a scenario document, turning a schema failure into a `ValueError`."""
    try:
        return Scenario.model_validate(raw)
    except ValidationError as err:
        raise ValueError(f"not a scenario: {err}") from err
