"""The tool backend takes a caller and a session id, never an mcp/ object."""

from __future__ import annotations

from collections.abc import AsyncIterator
from dataclasses import FrozenInstanceError
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pydantic import ValidationError

from devicefarm.automation.inspector import UiAutomatorInspector
from devicefarm.automation.service import UiAutomation
from devicefarm.contracts.ids import AdbSerial, SessionId
from devicefarm.contracts.models import Bounds, PackageId, UiNode
from devicefarm.db.connection import migrate, open_database
from devicefarm.navigation.layout import EllipsisHook, FindingKind
from devicefarm.navigation.paths import BackStep, RouteStep, SavedPath, SavedStep
from devicefarm.navigation.replay import NavigationSession
from devicefarm.navigation.store import (
    NavPathAlreadyExistsError,
    NavPathNotFoundError,
    SavedPathStore,
)
from devicefarm.navigation.tools import (
    NavigationServices,
    SavedPathRepository,
    SavedPathSpec,
    check_text_layout_tool,
    run_path_tool,
    save_path_tool,
)
from devicefarm.testing.fakes import FakeAdbClient, FakeAppAdapter, FakeClock
from tests.conftest import SAMPLE_PACKAGE, SERIALS

SERIAL: AdbSerial = SERIALS["pixel_7"]
OTHER_PACKAGE: PackageId = "org.example.other"
AUTOMATION_FIXTURES = Path(__file__).parents[2] / "fixtures" / "automation"
SCREEN = Bounds(left=0, top=0, right=1080, bottom=2400)
LOGIN = (RouteStep(kind="route", route="login"),)
SESSION = SessionId("sess-1")


class StubSessions:
    """Returns one session for any caller, recording what it was asked for."""

    def __init__(self, session: NavigationSession) -> None:
        self.session = session
        self.asked: list[tuple[str, str]] = []

    async def navigation_session(
        self, caller: str, session_id: SessionId, action: str
    ) -> NavigationSession:
        self.asked.append((caller, session_id))
        return self.session


class StubScreens:
    def __init__(self, bounds: Bounds = SCREEN) -> None:
        self.bounds = bounds

    async def screen_bounds(self, session: NavigationSession) -> Bounds:
        return self.bounds


class StubEllipsis:
    def __init__(self, lost: bool | None) -> None:
        self.lost = lost

    async def lost_text(self, serial: AdbSerial, node: UiNode) -> bool | None:
        return self.lost


@pytest.fixture
async def paths(tmp_path: Path, clock: FakeClock) -> AsyncIterator[SavedPathStore]:
    conn = await open_database(tmp_path / "nav.db")
    try:
        await migrate(conn)
        yield SavedPathStore(conn, clock)
    finally:
        await conn.close()


@pytest.fixture
def session(fake_adb: FakeAdbClient, clock: FakeClock) -> NavigationSession:
    fake_adb.phones[SERIAL].installed_packages.add(SAMPLE_PACKAGE)
    fake_adb.phones[SERIAL].ui_dump = (AUTOMATION_FIXTURES / "sample_app_login.xml").read_text()
    inspector = UiAutomatorInspector(fake_adb, clock)
    adapter = FakeAppAdapter(SAMPLE_PACKAGE, "dfsample://{route}")
    return NavigationSession(
        SERIAL,
        SAMPLE_PACKAGE,
        fake_adb,
        UiAutomation(fake_adb, inspector, adapter),
        inspector,
        adapter,
        clock,
    )


class LocalPaths:
    """`SavedPathRepository` over the real store, which names its operations save and load."""

    def __init__(self, store: SavedPathStore) -> None:
        self._store = store

    async def save_path(self, caller: str, path: SavedPath) -> None:
        await self._store.save(path)

    async def load_path(self, caller: str, package_id: PackageId, name: str) -> SavedPath:
        return await self._store.load(package_id, name)


def services(
    paths: SavedPathStore,
    session: NavigationSession,
    ellipsis: EllipsisHook | None = None,
    caller: str = "alice",
) -> NavigationServices:
    return NavigationServices(
        caller=caller,
        paths=LocalPaths(paths),
        sessions=StubSessions(session),
        screens=StubScreens(),
        ellipsis=ellipsis,
    )


def spec(*steps: SavedStep) -> SavedPathSpec:
    return SavedPathSpec(steps=steps)


async def test_save_path_stores_for_the_session_package(
    paths: SavedPathStore, session: NavigationSession
) -> None:
    result = await save_path_tool(services(paths, session), SESSION, "login", spec(*LOGIN))
    assert (result.name, result.package_id, result.steps) == ("login", SAMPLE_PACKAGE, 1)
    stored = await paths.load(SAMPLE_PACKAGE, "login")
    assert stored.steps == LOGIN


async def test_save_then_run_replays_what_was_saved(
    paths: SavedPathStore, session: NavigationSession, fake_adb: FakeAdbClient
) -> None:
    await save_path_tool(services(paths, session), SESSION, "login", spec(*LOGIN))
    result = await run_path_tool(services(paths, session), SESSION, "login")
    assert [step.kind for step in result.trace] == ["route"]
    assert fake_adb.phones[SERIAL].opened_uris == ["dfsample://login"]


async def test_a_saved_path_is_scoped_to_its_package(
    paths: SavedPathStore, session: NavigationSession
) -> None:
    await paths.save(SavedPath(name="login", package_id=OTHER_PACKAGE, steps=LOGIN))
    with pytest.raises(NavPathNotFoundError):
        await run_path_tool(services(paths, session), SESSION, "login")


async def test_saving_a_taken_name_is_refused(
    paths: SavedPathStore, session: NavigationSession
) -> None:
    await save_path_tool(services(paths, session), SESSION, "login", spec(*LOGIN))
    with pytest.raises(NavPathAlreadyExistsError):
        await save_path_tool(services(paths, session), SESSION, "login", spec(*LOGIN))


async def test_the_caller_is_the_one_the_boundary_is_asked_for(
    paths: SavedPathStore, session: NavigationSession
) -> None:
    await paths.save(SavedPath(name="login", package_id=SAMPLE_PACKAGE, steps=LOGIN))
    sessions = StubSessions(session)
    boundary = NavigationServices("bob", LocalPaths(paths), sessions, StubScreens())
    result = await run_path_tool(boundary, SessionId("sess-2"), "login")
    assert sessions.asked == [("bob", "sess-2")]
    assert result.name == "login"


@pytest.mark.parametrize("name", ["", "UPPER", "a/b", "a" * 65, "../x"])
async def test_a_name_that_is_not_a_slug_fails_before_a_session_is_admitted(
    paths: SavedPathStore, session: NavigationSession, name: str
) -> None:
    sessions = StubSessions(session)
    boundary = NavigationServices("alice", LocalPaths(paths), sessions, StubScreens())
    with pytest.raises(ValidationError):
        await save_path_tool(boundary, SESSION, name, spec(*LOGIN))
    assert sessions.asked == []


@pytest.mark.parametrize("count", [0, 51])
async def test_a_step_count_outside_the_bound_is_refused(paths: SavedPathStore, count: int) -> None:
    with pytest.raises(ValidationError):
        SavedPathSpec(steps=tuple(BackStep(kind="back") for _ in range(count)))
    # Nothing reached the phone: the tool checks step limits before it admits the session.
    assert await paths.list(SAMPLE_PACKAGE) == []


async def test_check_text_layout_reports_a_clean_screen(
    paths: SavedPathStore, session: NavigationSession
) -> None:
    result = await check_text_layout_tool(services(paths, session), SESSION)
    assert result.findings == ()
    assert result.text_nodes > 0
    assert result.captured_at == datetime(2026, 12, 4, 9, 0, tzinfo=UTC)


async def test_the_hook_turns_every_unmarked_label_into_a_finding(
    paths: SavedPathStore, session: NavigationSession
) -> None:
    """A hook that reports lost text everywhere is the worst case; the tool must pass it on."""
    result = await check_text_layout_tool(services(paths, session, StubEllipsis(True)), SESSION)
    assert len(result.findings) == result.text_nodes
    assert {finding.kind for finding in result.findings} == {FindingKind.ELLIPSIS_HOOK}


def test_navigation_services_is_frozen(paths: SavedPathStore, session: NavigationSession) -> None:
    boundary = services(paths, session)
    with pytest.raises(FrozenInstanceError):
        boundary.paths = paths  # type: ignore[misc]


def test_the_adapter_satisfies_the_repository_protocol(paths: SavedPathStore) -> None:
    """`SavedPathStore` names its operations save and load, so mcp/ adapts it to the protocol."""
    assert isinstance(LocalPaths(paths), SavedPathRepository)
