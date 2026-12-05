"""Replaying a saved path must act only through the checked automation backend."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from devicefarm.automation.inspector import UiAutomatorInspector
from devicefarm.automation.selectors import Selector
from devicefarm.automation.service import Point, UiAutomation
from devicefarm.contracts.errors import DeviceFarmError
from devicefarm.contracts.ids import AdbSerial
from devicefarm.navigation.paths import (
    BackStep,
    EnterTextStep,
    RouteStep,
    SavedPath,
    SwipeStep,
    TapStep,
    WaitStep,
)
from devicefarm.navigation.replay import (
    NavigationSession,
    RouteOpenError,
    StepFailedError,
    open_route,
)
from devicefarm.testing.fakes import FakeAdbClient, FakeAppAdapter, FakeClock
from tests.conftest import ADB_FIXTURES, SAMPLE_PACKAGE, SERIALS, load_phone

SERIAL: AdbSerial = SERIALS["pixel_7"]
TEMPLATE = "dfsample://{route}"
# `sample_app_login.xml` holds the sign-in screen; these two selectors match unique nodes in it.
AUTOMATION_FIXTURES = Path(__file__).parents[2] / "fixtures" / "automation"
SYNTHETIC_LOGIN_SCREEN = AUTOMATION_FIXTURES / "sample_app_login.xml"
LOGIN_BUTTON = Selector(test_id="login_button")
TITLE = Selector(text="Welcome back")


@pytest.fixture
def adb(fake_adb: FakeAdbClient) -> FakeAdbClient:
    fake_adb.phones[SERIAL].installed_packages.add(SAMPLE_PACKAGE)
    return fake_adb


@pytest.fixture
def navigation(adb: FakeAdbClient, clock: FakeClock) -> NavigationSession:
    """A session whose inspector reads the hand-written login screen (see WP-05 report)."""
    adb.phones[SERIAL].ui_dump = SYNTHETIC_LOGIN_SCREEN.read_text()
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


async def test_open_route_builds_the_uri_through_the_adapter(adb: FakeAdbClient) -> None:
    await open_route(adb, FakeAppAdapter(SAMPLE_PACKAGE, TEMPLATE), SERIAL, SAMPLE_PACKAGE, "x")
    assert adb.phones[SERIAL].opened_uris == ["dfsample://x"]


@pytest.mark.parametrize("route", ["a b", "a\\b", "x" * 201])
async def test_open_route_refuses_a_route_the_adapter_cannot_turn_into_a_uri(
    adb: FakeAdbClient, route: str
) -> None:
    # The URI the template builds is validated as a deep link, so a route carrying a space,
    # a backslash or enough characters must not reach the phone even though the adapter took it.
    adapter = FakeAppAdapter(SAMPLE_PACKAGE, "dfsample://login/{route}")
    with pytest.raises(RouteOpenError) as err:
        await open_route(adb, adapter, SERIAL, SAMPLE_PACKAGE, route)
    assert err.value.details["route_length"] == len(route)
    assert adb.phones[SERIAL].opened_uris == []


async def test_a_blocked_uri_scheme_from_the_adapter_is_refused(adb: FakeAdbClient) -> None:
    adapter = FakeAppAdapter(SAMPLE_PACKAGE, "file:///{route}")
    with pytest.raises(RouteOpenError):
        await open_route(adb, adapter, SERIAL, SAMPLE_PACKAGE, "data")
    assert adb.phones[SERIAL].opened_uris == []


async def test_route_step_opens_the_route(
    navigation: NavigationSession, adb: FakeAdbClient
) -> None:
    trace = await navigation.run((RouteStep(kind="route", route="login"),))
    assert adb.phones[SERIAL].opened_uris == ["dfsample://login"]
    assert [entry.kind for entry in trace.steps] == ["route"]
    assert trace.steps[0].succeeded


async def test_tap_step_resolves_the_selector_then_taps_its_centre(
    navigation: NavigationSession, adb: FakeAdbClient
) -> None:
    await navigation.run((TapStep(kind="tap", target=LOGIN_BUTTON),))
    # login_button bounds are [96,1800][984,1944] in the fixture.
    assert adb.phones[SERIAL].taps == [(540, 1872)]


async def test_tap_step_accepts_a_point(navigation: NavigationSession, adb: FakeAdbClient) -> None:
    await navigation.run((TapStep(kind="tap", target=Point(x=10, y=20)),))
    assert adb.phones[SERIAL].taps == [(10, 20)]


async def test_enter_text_and_back_steps_reach_adb(
    navigation: NavigationSession, adb: FakeAdbClient
) -> None:
    await navigation.run((EnterTextStep(kind="enter_text", text="agent@"), BackStep(kind="back")))
    assert adb.phones[SERIAL].typed_text == ["agent@"]
    assert adb.phones[SERIAL].back_presses == 1


async def test_swipe_step_reaches_adb(navigation: NavigationSession, adb: FakeAdbClient) -> None:
    await navigation.run(
        (
            SwipeStep(
                kind="swipe", start=Point(x=500, y=1500), end=Point(x=500, y=500), duration_ms=250
            ),
        )
    )
    assert adb.phones[SERIAL].swipes == [((500, 1500), (500, 500), 250)]


async def test_wait_step_returns_the_attempt_that_matched(navigation: NavigationSession) -> None:
    trace = await navigation.run((WaitStep(kind="wait", target=TITLE, max_attempts=3),))
    assert trace.steps[0].attempts == 1


async def test_wait_step_raises_when_the_target_never_appears(
    navigation: NavigationSession,
) -> None:
    missing = WaitStep(kind="wait", target=Selector(text="Absent label"), max_attempts=2)
    with pytest.raises(StepFailedError) as err:
        await navigation.run((missing,))
    assert err.value.code == "wait_timed_out"
    assert err.value.details["step_index"] == 0


async def test_a_failed_wait_is_recorded_in_the_trace(
    navigation: NavigationSession,
) -> None:
    """A run that dies in a wait is the case whose trace matters most."""
    missing = WaitStep(kind="wait", target=Selector(text="Absent label"), max_attempts=1)
    run = navigation.start((missing,))
    with pytest.raises(StepFailedError):
        await run()
    trace = run.trace
    assert [entry.kind for entry in trace.steps] == ["wait"]
    assert [entry.succeeded for entry in trace.steps] == [False]


async def test_a_failing_step_names_its_index_and_stops_the_run(
    navigation: NavigationSession, adb: FakeAdbClient
) -> None:
    steps = (
        BackStep(kind="back"),
        TapStep(kind="tap", target=Selector(test_id="absent")),
        BackStep(kind="back"),
    )
    with pytest.raises(StepFailedError) as err:
        await navigation.run(steps)
    assert err.value.details["step_index"] == 1
    assert err.value.details["kind"] == "tap"
    assert err.value.code == "selector_not_found"
    assert adb.phones[SERIAL].back_presses == 1


async def test_the_trace_of_a_failure_keeps_the_steps_that_succeeded(
    navigation: NavigationSession,
) -> None:
    steps = (BackStep(kind="back"), TapStep(kind="tap", target=Selector(test_id="absent")))
    run = navigation.start(steps)
    with pytest.raises(StepFailedError):
        await run()
    assert [(entry.kind, entry.succeeded) for entry in run.trace.steps] == [
        ("back", True),
        ("tap", False),
    ]


async def test_a_path_for_another_package_is_refused_before_any_step(
    navigation: NavigationSession, adb: FakeAdbClient
) -> None:
    path = SavedPath(name="login", package_id="org.example.other", steps=(BackStep(kind="back"),))
    with pytest.raises(StepFailedError) as err:
        await navigation.run_path(path)
    assert err.value.details["package_id"] == "org.example.other"
    assert adb.phones[SERIAL].back_presses == 0


async def test_the_whole_path_runs_in_order(
    navigation: NavigationSession, adb: FakeAdbClient
) -> None:
    path = SavedPath(
        name="login",
        package_id=SAMPLE_PACKAGE,
        steps=(
            RouteStep(kind="route", route="login"),
            WaitStep(kind="wait", target=TITLE, max_attempts=2),
            TapStep(kind="tap", target=LOGIN_BUTTON),
        ),
    )
    trace = await navigation.run_path(path)
    assert [entry.kind for entry in trace.steps] == ["route", "wait", "tap"]
    assert adb.phones[SERIAL].opened_uris == ["dfsample://login"]


async def test_the_wait_polls_without_sleeping_and_stays_bounded(
    adb: FakeAdbClient, clock: FakeClock
) -> None:
    """Every attempt reads the screen once; the clock never moves because nothing sleeps."""
    reads: Iterator[int] = iter(range(10_000))
    inspector = UiAutomatorInspector(adb, clock)
    adapter = FakeAppAdapter(SAMPLE_PACKAGE, TEMPLATE)
    session = NavigationSession(
        SERIAL,
        SAMPLE_PACKAGE,
        adb,
        UiAutomation(adb, inspector, adapter),
        inspector,
        adapter,
        clock,
    )
    started = clock.now()
    with pytest.raises(StepFailedError) as err:
        await session.run((WaitStep(kind="wait", target=Selector(text="Absent"), max_attempts=3),))
    assert err.value.code == "wait_timed_out"
    assert clock.now() == started
    assert next(reads) == 0


async def test_an_uninstalled_package_fails_the_route_step(clock: FakeClock) -> None:
    """The fake adb refuses an intent for a package it does not hold, like the phone does."""
    adb = FakeAdbClient(
        devices_l=(ADB_FIXTURES / "devices_l.txt").read_text(),
        phones={SERIAL: load_phone("pixel_7")},
        apk_packages={},
    )
    inspector = UiAutomatorInspector(adb, clock)
    adapter = FakeAppAdapter(SAMPLE_PACKAGE, TEMPLATE)
    session = NavigationSession(
        SERIAL,
        SAMPLE_PACKAGE,
        adb,
        UiAutomation(adb, inspector, adapter),
        inspector,
        adapter,
        clock,
    )
    with pytest.raises(StepFailedError) as err:
        await session.run((RouteStep(kind="route", route="login"),))
    assert err.value.code == "route_open_failed"
    assert isinstance(err.value.__cause__, DeviceFarmError)
