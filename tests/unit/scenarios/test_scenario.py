"""A scenario adds assertions to the saved-step vocabulary; a failure must stop the run."""

from __future__ import annotations

from pathlib import Path

import pytest

from devicefarm.automation.inspector import UiAutomatorInspector
from devicefarm.automation.selectors import Selector
from devicefarm.automation.service import UiAutomation
from devicefarm.contracts.errors import DeviceFarmError
from devicefarm.contracts.ids import AdbSerial
from devicefarm.navigation.paths import BackStep, TapStep, WaitStep
from devicefarm.navigation.replay import NavigationSession
from devicefarm.scenarios.scenario import (
    MAX_SCENARIO_STEPS,
    AssertTextStep,
    AssertVisibleStep,
    Scenario,
    ScenarioFailedError,
    ScenarioStep,
    run_scenario,
)
from devicefarm.testing.fakes import FakeAdbClient, FakeAppAdapter, FakeClock
from tests.conftest import SAMPLE_PACKAGE, SERIALS

SERIAL: AdbSerial = SERIALS["pixel_7"]
TEMPLATE = "dfsample://{route}"
AUTOMATION_FIXTURES = Path(__file__).parents[2] / "fixtures" / "automation"


@pytest.fixture
def adb(fake_adb: FakeAdbClient) -> FakeAdbClient:
    fake_adb.phones[SERIAL].installed_packages.add(SAMPLE_PACKAGE)
    fake_adb.phones[SERIAL].ui_dump = (AUTOMATION_FIXTURES / "sample_app_login.xml").read_text()
    return fake_adb


@pytest.fixture
def session(adb: FakeAdbClient, clock: FakeClock) -> NavigationSession:
    inspector = UiAutomatorInspector(adb, clock)
    adapter = FakeAppAdapter(SAMPLE_PACKAGE, TEMPLATE)
    return NavigationSession(
        SERIAL,
        SAMPLE_PACKAGE,
        adb,
        UiAutomation(adb, inspector, adapter),
        inspector,
        adapter,
        clock,
    )


def scenario(*steps: ScenarioStep) -> Scenario:
    return Scenario(name="login", package_id=SAMPLE_PACKAGE, steps=steps)


async def test_assert_visible_passes_on_a_node_that_is_on_screen(
    session: NavigationSession,
) -> None:
    trace = await run_scenario(
        scenario(AssertVisibleStep(kind="assert_visible", target=Selector(text="Welcome back"))),
        session,
    )()
    assert trace.steps[0].succeeded
    assert trace.steps[0].attempts == 1


async def test_assert_visible_fails_and_names_the_index(session: NavigationSession) -> None:
    steps = (
        AssertVisibleStep(kind="assert_visible", target=Selector(text="Welcome back")),
        AssertVisibleStep(kind="assert_visible", target=Selector(text="Absent label")),
    )
    with pytest.raises(ScenarioFailedError) as err:
        await run_scenario(scenario(*steps), session)()
    assert err.value.code == "assertion_failed"
    assert err.value.details["step_index"] == 1
    assert err.value.details["kind"] == "assert_visible"


async def test_an_assertion_that_never_matches_is_a_scenario_failure(
    session: NavigationSession,
) -> None:
    steps = (AssertVisibleStep(kind="assert_visible", target=Selector(text="Absent"), attempts=2),)
    with pytest.raises(ScenarioFailedError) as err:
        await run_scenario(scenario(*steps), session)()
    assert err.value.details["attempts"] == 2


async def test_assert_text_compares_the_node_text_exactly(session: NavigationSession) -> None:
    trace = await run_scenario(
        scenario(
            AssertTextStep(
                kind="assert_text", target=Selector(test_id="title"), text="Welcome back"
            )
        ),
        session,
    )()
    assert [(entry.kind, entry.succeeded) for entry in trace.steps] == [("assert_text", True)]


async def test_assert_text_fails_when_the_text_differs(session: NavigationSession) -> None:
    with pytest.raises(ScenarioFailedError) as err:
        await run_scenario(
            scenario(
                AssertTextStep(
                    kind="assert_text", target=Selector(test_id="title"), text="Welcome back!"
                )
            ),
            session,
        )()
    assert err.value.details["expected_length"] == len("Welcome back!")


async def test_a_failed_assertion_stops_the_steps_after_it(
    session: NavigationSession, adb: FakeAdbClient
) -> None:
    steps = (
        AssertVisibleStep(kind="assert_visible", target=Selector(text="Absent")),
        BackStep(kind="back"),
    )
    with pytest.raises(ScenarioFailedError):
        await run_scenario(scenario(*steps), session)()
    assert adb.phones[SERIAL].back_presses == 0


async def test_a_saved_step_that_fails_is_reported_as_a_scenario_failure(
    session: NavigationSession,
) -> None:
    steps = (TapStep(kind="tap", target=Selector(test_id="absent")),)
    with pytest.raises(ScenarioFailedError) as err:
        await run_scenario(scenario(*steps), session)()
    assert err.value.details["step_index"] == 0
    assert err.value.code == "selector_not_found"
    assert isinstance(err.value.__cause__, DeviceFarmError)


async def test_the_trace_survives_a_failure(session: NavigationSession) -> None:
    steps = (
        BackStep(kind="back"),
        AssertVisibleStep(kind="assert_visible", target=Selector(text="Absent")),
    )
    run = run_scenario(scenario(*steps), session)
    with pytest.raises(ScenarioFailedError):
        await run()
    assert [(entry.kind, entry.succeeded) for entry in run.trace.steps] == [
        ("back", True),
        ("assert_visible", False),
    ]


async def test_a_scenario_for_another_package_is_refused(
    session: NavigationSession, adb: FakeAdbClient
) -> None:
    other = Scenario(name="x", package_id="org.example.other", steps=(BackStep(kind="back"),))
    with pytest.raises(ValueError, match=r"not org\.example\.dfsample"):
        run_scenario(other, session)
    assert adb.phones[SERIAL].back_presses == 0


def test_a_scenario_needs_at_least_one_step() -> None:
    with pytest.raises(ValueError, match="at least 1"):
        Scenario(name="x", package_id=SAMPLE_PACKAGE, steps=())


def test_a_scenario_is_bounded_in_length() -> None:
    steps = tuple(BackStep(kind="back") for _ in range(MAX_SCENARIO_STEPS + 1))
    with pytest.raises(ValueError, match="at most 50"):
        Scenario(name="x", package_id=SAMPLE_PACKAGE, steps=steps)


async def test_assert_text_fails_when_the_selector_matches_nothing(
    session: NavigationSession,
) -> None:
    steps = (AssertTextStep(kind="assert_text", target=Selector(test_id="absent"), text="x"),)
    with pytest.raises(ScenarioFailedError) as err:
        await run_scenario(scenario(*steps), session)()
    assert err.value.code == "selector_not_found"
    assert err.value.details == {"step_index": 0, "kind": "assert_text"}


async def test_assert_text_fails_when_the_selector_matches_several_nodes(
    session: NavigationSession,
) -> None:
    """`Sign in` labels two nodes in the recorded screen; an assertion must not guess."""
    steps = (AssertTextStep(kind="assert_text", target=Selector(text="Sign in"), text="Sign in"),)
    with pytest.raises(ScenarioFailedError) as err:
        await run_scenario(scenario(*steps), session)()
    assert err.value.code == "ambiguous_selector"


async def test_a_wait_step_inside_a_scenario_succeeds(session: NavigationSession) -> None:
    """`wait` is part of the saved-step vocabulary, so a scenario must run it."""
    steps = (
        WaitStep(kind="wait", target=Selector(test_id="login_button"), max_attempts=3),
        AssertVisibleStep(kind="assert_visible", target=Selector(test_id="login_button")),
    )
    run = run_scenario(scenario(*steps), session)
    trace = await run()
    assert [entry.kind for entry in trace.steps] == ["wait", "assert_visible"]
    assert all(entry.succeeded for entry in trace.steps)


async def test_a_wait_that_times_out_fails_the_scenario_and_is_in_the_trace(
    session: NavigationSession,
) -> None:
    """The failed step is numbered and recorded before the error propagates."""
    steps = (
        AssertVisibleStep(kind="assert_visible", target=Selector(test_id="login_button")),
        WaitStep(kind="wait", target=Selector(text="Absent label"), max_attempts=2),
    )
    run = run_scenario(scenario(*steps), session)
    with pytest.raises(ScenarioFailedError) as err:
        await run()
    assert err.value.code == "wait_timed_out"
    assert err.value.details["step_index"] == 1
    assert [entry.kind for entry in run.trace.steps] == ["assert_visible", "wait"]
    assert [entry.succeeded for entry in run.trace.steps] == [True, False]
