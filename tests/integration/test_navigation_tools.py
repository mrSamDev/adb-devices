"""The registrar adds WP11's three tools; a foreign session never reaches a phone."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from mcp import Client
from mcp.types import CallToolResult, TextContent

from devicefarm.automation.inspector import UiAutomatorInspector
from devicefarm.automation.service import UiAutomation
from devicefarm.contracts.errors import DeviceFarmError
from devicefarm.contracts.ids import AdbSerial, SessionId
from devicefarm.contracts.models import Bounds, PackageId
from devicefarm.db.connection import migrate, open_database
from devicefarm.mcp.server import FarmMcpServer
from devicefarm.navigation.paths import SavedPath
from devicefarm.navigation.register import register_navigation_tools
from devicefarm.navigation.replay import NavigationSession
from devicefarm.navigation.store import SavedPathStore
from devicefarm.navigation.tools import NavigationServices
from devicefarm.testing.fakes import FakeAdbClient, FakeAppAdapter, FakeClock
from tests.conftest import SAMPLE_PACKAGE, SERIALS

pytestmark = pytest.mark.integration

SERIAL: AdbSerial = SERIALS["pixel_7"]
ALICE_SESSION = SessionId("sess-alice")
AUTOMATION_FIXTURES = Path(__file__).parents[1] / "fixtures" / "automation"
SCREEN = Bounds(left=0, top=0, right=1080, bottom=2400)
TOOLS = {"ui.save_path", "ui.run_path", "ui.check_text_layout"}


class SessionNotFoundError(DeviceFarmError):
    """Stands in for mcp/'s error of the same name: the caller does not own this session."""

    code = "session_not_found"


class OwnedSessions:
    """Admits one session for one caller, as `SessionGate` does for every tool call."""

    def __init__(self, session: NavigationSession) -> None:
        self.session = session
        self.asked: list[tuple[str, str]] = []

    async def navigation_session(
        self, caller: str, session_id: SessionId, action: str
    ) -> NavigationSession:
        self.asked.append((caller, session_id))
        if caller != "alice" or session_id != ALICE_SESSION:
            raise SessionNotFoundError(f"no session {session_id}", {"session_id": session_id})
        return self.session


class FixedScreens:
    async def screen_bounds(self, session: NavigationSession) -> Bounds:
        return SCREEN


class LocalPaths:
    """`SavedPathRepository` over the store, which names its operations save and load."""

    def __init__(self, store: SavedPathStore) -> None:
        self._store = store

    async def save_path(self, caller: str, path: SavedPath) -> None:
        await self._store.save(path)

    async def load_path(self, caller: str, package_id: PackageId, name: str) -> SavedPath:
        return await self._store.load(package_id, name)


@pytest.fixture
async def store(tmp_path: Path, clock: FakeClock) -> AsyncIterator[SavedPathStore]:
    conn = await open_database(tmp_path / "nav.db")
    try:
        await migrate(conn)
        yield SavedPathStore(conn, clock)
    finally:
        await conn.close()


@pytest.fixture
def navigation(fake_adb: FakeAdbClient, clock: FakeClock) -> NavigationSession:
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


@pytest.fixture
def owned(navigation: NavigationSession, store: SavedPathStore) -> OwnedSessions:
    return OwnedSessions(navigation)


@pytest.fixture
def server(owned: OwnedSessions, store: SavedPathStore) -> FarmMcpServer:
    built = FarmMcpServer(name="test")
    services = NavigationServices("alice", LocalPaths(store), owned, FixedScreens())
    register_navigation_tools(built, services)
    return built


def _text(result: CallToolResult) -> str:
    first = result.content[0]
    assert isinstance(first, TextContent)
    return first.text


def _body(result: CallToolResult) -> dict[str, object]:
    parsed: dict[str, object] = json.loads(_text(result))
    return parsed


async def call(server: FarmMcpServer, tool: str, **arguments: object) -> CallToolResult:
    async with Client(server) as client:
        return await client.call_tool(tool, arguments)


async def test_the_registrar_adds_exactly_its_three_tools(server: FarmMcpServer) -> None:
    async with Client(server) as client:
        names = {tool.name for tool in (await client.list_tools()).tools}
    assert names == TOOLS


async def test_save_then_run_round_trips_through_the_tools(
    server: FarmMcpServer, fake_adb: FakeAdbClient
) -> None:
    saved = await call(
        server,
        "ui.save_path",
        session_id=ALICE_SESSION,
        name="login",
        spec={"steps": [{"kind": "route", "route": "login"}]},
    )
    assert not saved.is_error, saved.content
    assert _body(saved) == {"name": "login", "package_id": SAMPLE_PACKAGE, "steps": 1}
    replayed = await call(server, "ui.run_path", session_id=ALICE_SESSION, name="login")
    assert not replayed.is_error, replayed.content
    # The phone is only touched by the replay, through the checked automation backend.
    assert fake_adb.phones[SERIAL].opened_uris == ["dfsample://login"]
    assert _body(replayed)["trace"] == [
        {"index": 0, "kind": "route", "succeeded": True, "attempts": 1}
    ]


async def test_check_text_layout_reports_what_it_checked(server: FarmMcpServer) -> None:
    result = await call(server, "ui.check_text_layout", session_id=ALICE_SESSION)
    assert not result.is_error, result.content
    body = _body(result)
    assert body["findings"] == []
    assert isinstance(body["text_nodes"], int)
    assert body["text_nodes"] > 0


async def test_a_step_outside_the_vocabulary_is_a_request_error(server: FarmMcpServer) -> None:
    result = await call(
        server,
        "ui.save_path",
        session_id=ALICE_SESSION,
        name="login",
        spec={"steps": [{"kind": "shell", "command": "id"}]},
    )
    assert result.is_error
    error = _body(result)["error"]
    assert isinstance(error, dict)
    assert error["code"] == "invalid_request"


async def test_a_foreign_session_is_refused_in_the_error_shape(
    server: FarmMcpServer, owned: OwnedSessions, fake_adb: FakeAdbClient
) -> None:
    result = await call(server, "ui.run_path", session_id="sess-999", name="login")
    assert result.is_error
    error = _body(result)["error"]
    assert isinstance(error, dict)
    assert error["code"] == "session_not_found"
    assert error["details"] == {"session_id": "sess-999"}
    assert owned.asked == [("alice", "sess-999")]
    assert not any(phone.opened_uris for phone in fake_adb.phones.values())


async def test_no_tool_name_or_argument_names_a_raw_shell_command(server: FarmMcpServer) -> None:
    async with Client(server) as client:
        tools = (await client.list_tools()).tools
    for tool in tools:
        for text in (tool.name, *tool.input_schema["properties"]):
            assert not any(word in text for word in ("shell", "command", "argv", "exec")), text
