"""One contract per tool: schema, error shape, refusal of foreign sessions."""

from __future__ import annotations

import copy
import re
from typing import Any

import pytest
from mcp import Client

from devicefarm.mcp.server import FarmMcpServer, create_mcp_server
from tests.integration.mcp_farm import CALLERS, McpFarm

pytestmark = pytest.mark.integration

# tool -> (required arguments, optional arguments). Changing a tool's schema must change this.
SCHEMAS: dict[str, tuple[set[str], set[str]]] = {
    "device.list": (set(), {"filters"}),
    "device.reserve": ({"strategy"}, {"requirements", "device_id"}),
    "device.release": ({"session_id"}, set()),
    "device.heartbeat": ({"session_id"}, set()),
    "device.set_display": ({"session_id"}, {"font_scale", "density"}),
    "app.build": ({"source"}, set()),
    "app.get_build": ({"build_id"}, set()),
    "app.install": ({"session_id", "build_id"}, set()),
    "app.launch": ({"session_id"}, set()),
    "app.stop": ({"session_id"}, set()),
    "app.reset": ({"session_id", "mode"}, set()),
    "ui.open_route": ({"session_id", "route"}, set()),
    "ui.screenshot": ({"session_id"}, {"crop_to", "label"}),
    "ui.inspect": ({"session_id"}, {"max_nodes"}),
    "ui.tap": ({"session_id", "target"}, set()),
    "ui.swipe": ({"session_id", "start", "end"}, {"duration_ms"}),
    "ui.enter_text": ({"session_id", "text"}, set()),
    "ui.press_back": ({"session_id"}, set()),
    "ui.save_path": ({"session_id", "name", "spec"}, set()),
    "ui.run_path": ({"session_id", "name"}, set()),
    "ui.check_text_layout": ({"session_id"}, set()),
    "ui.wait_for": ({"session_id", "target"}, {"max_attempts"}),
    "diag.logs": ({"session_id"}, {"since", "tags", "max_bytes"}),
    "diag.crash_info": ({"session_id"}, set()),
    "evidence.compare": ({"before_id", "after_id"}, {"status_bar_px"}),
}
# Arguments that make a session-bound call otherwise valid, so only the session can fail.
SESSION_CALLS: dict[str, dict[str, Any]] = {
    "device.release": {},
    "device.heartbeat": {},
    "device.set_display": {"font_scale": 1.2},
    "app.install": {"build_id": "build-1"},
    "app.launch": {},
    "app.stop": {},
    "app.reset": {"mode": "clear_data"},
    "ui.open_route": {"route": "home"},
    "ui.screenshot": {},
    "ui.inspect": {},
    "ui.tap": {"target": {"x": 1, "y": 1}},
    "ui.save_path": {"name": "x", "spec": {"steps": [{"kind": "back"}]}},
    "ui.run_path": {"name": "x"},
    "ui.swipe": {"start": {"x": 1, "y": 1}, "end": {"x": 2, "y": 2}},
    "ui.enter_text": {"text": "hi"},
    "ui.press_back": {},
    "ui.wait_for": {"target": {"test_id": "x"}},
    "ui.check_text_layout": {},
    "diag.logs": {},
    "diag.crash_info": {},
}
# (tool, argument) -> JSON-schema facts the client sees; unwrapped from Optional.
TYPES: dict[tuple[str, str], dict[str, Any]] = {
    ("device.release", "session_id"): {"type": "string", "minLength": 1, "maxLength": 128},
    ("device.reserve", "strategy"): {"enum": ["automatic", "explicit"]},
    ("device.reserve", "device_id"): {"type": "string", "minLength": 1, "maxLength": 128},
    ("device.set_display", "font_scale"): {"type": "number"},
    ("device.set_display", "density"): {"type": "integer"},
    ("app.get_build", "build_id"): {"type": "string", "minLength": 1, "maxLength": 128},
    ("app.reset", "mode"): {"$ref": "#/$defs/ResetMode"},
    ("ui.open_route", "route"): {"type": "string", "minLength": 1, "maxLength": 200},
    ("ui.screenshot", "label"): {"type": "string", "minLength": 1, "maxLength": 100},
    ("ui.inspect", "max_nodes"): {"type": "integer", "minimum": 1, "maximum": 500},
    ("ui.swipe", "duration_ms"): {"type": "integer", "minimum": 1, "maximum": 10000},
    ("ui.enter_text", "text"): {"type": "string", "maxLength": 1000},
    ("ui.wait_for", "max_attempts"): {"type": "integer", "minimum": 1, "maximum": 10},
    ("diag.logs", "max_bytes"): {"type": "integer", "minimum": 1, "maximum": 65536},
    ("diag.logs", "tags"): {"type": "array", "maxItems": 20},
    ("evidence.compare", "before_id"): {"type": "string", "minLength": 1, "maxLength": 128},
    ("evidence.compare", "status_bar_px"): {"type": "integer", "minimum": 0, "maximum": 1000},
}
FORBIDDEN_WORDS = re.compile(r"shell|adb|command|cmd|argv|exec|script", re.IGNORECASE)


async def _tools(farm: McpFarm) -> dict[str, Any]:
    async with Client(farm.server_for("alice")) as client:
        return {tool.name: tool for tool in (await client.list_tools()).tools}


async def test_the_server_offers_exactly_the_documented_tools(mcp_farm: McpFarm) -> None:
    assert set(await _tools(mcp_farm)) == set(SCHEMAS)


async def test_every_tool_schema_matches_its_contract(mcp_farm: McpFarm) -> None:
    for name, tool in (await _tools(mcp_farm)).items():
        schema = tool.input_schema
        required, optional = SCHEMAS[name]
        assert set(schema.get("required", [])) == required, name
        assert set(schema["properties"]) == required | optional, name
        assert tool.description, name


def _unwrap(prop: dict[str, Any]) -> dict[str, Any]:
    options = [o for o in prop.get("anyOf", []) if o.get("type") != "null"]
    return options[0] if options else prop


async def test_argument_types_and_bounds_match_their_contract(mcp_farm: McpFarm) -> None:
    tools = await _tools(mcp_farm)
    for (name, argument), expected in TYPES.items():
        actual = _unwrap(tools[name].input_schema["properties"][argument])
        facts = {key: actual[key] for key in expected if key in actual}
        assert facts == expected, (name, argument, actual)


async def test_no_tool_or_argument_names_a_raw_shell_or_adb_command(mcp_farm: McpFarm) -> None:
    for name, tool in (await _tools(mcp_farm)).items():
        assert not FORBIDDEN_WORDS.search(name), name
        for argument in tool.input_schema["properties"]:
            assert not FORBIDDEN_WORDS.search(argument), (name, argument)


async def test_session_calls_cover_every_tool_that_takes_a_session(mcp_farm: McpFarm) -> None:
    with_session = {name for name, (required, _) in SCHEMAS.items() if "session_id" in required}
    assert with_session == set(SESSION_CALLS)


@pytest.mark.parametrize("tool", sorted(SESSION_CALLS))
async def test_a_foreign_session_is_refused_exactly_like_a_missing_one(
    mcp_farm: McpFarm, tool: str
) -> None:
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.install_build("alice", session_id)
    foreign = await mcp_farm.failed("bob", tool, session_id=session_id, **SESSION_CALLS[tool])
    missing = await mcp_farm.failed("bob", tool, session_id="sess-999", **SESSION_CALLS[tool])
    assert foreign["code"] == missing["code"] == "session_not_found"
    assert foreign["message"].replace(session_id, "X") == missing["message"].replace(
        "sess-999", "X"
    )
    assert foreign["details"] == {"session_id": session_id}
    assert missing["details"] == {"session_id": "sess-999"}
    phone = mcp_farm.adb.phones
    assert not any(p.taps or p.swipes or p.typed_text or p.opened_uris for p in phone.values())


@pytest.mark.parametrize("tool", sorted(SESSION_CALLS))
async def test_a_tool_without_its_session_argument_fails_in_the_error_shape(
    mcp_farm: McpFarm, tool: str
) -> None:
    arguments = dict(SESSION_CALLS[tool])
    error = await mcp_farm.failed("alice", tool, **arguments)
    assert error["code"] == "invalid_request"
    assert error["details"] == {"fields": "session_id"}


async def test_an_unknown_tool_fails_in_the_error_shape(mcp_farm: McpFarm) -> None:
    error = await mcp_farm.failed("alice", "device.shell", command="id")
    assert set(error) == {"code", "message", "details"}


NON_SESSION_CALLS: dict[str, dict[str, Any]] = {
    "device.list": {"filters": {"bogus": 1}},
    "device.reserve": {"strategy": "nearest"},
    "app.build": {"source": {}},
    "app.get_build": {"build_id": ""},
    "evidence.compare": {"before_id": "a"},
}


@pytest.mark.parametrize("tool", sorted(NON_SESSION_CALLS))
async def test_tools_without_a_session_fail_in_the_error_shape(
    mcp_farm: McpFarm, tool: str
) -> None:
    error = await mcp_farm.failed("alice", tool, **NON_SESSION_CALLS[tool])
    assert error["code"] == "invalid_request"


def _snapshot(farm: McpFarm) -> dict[str, Any]:
    return {
        "phones": copy.deepcopy(farm.adb.phones),
        "artifacts": len(farm.artifacts._records),  # the fake has no listing
        "installed": dict(farm.services.records.installed),
        "packages": copy.deepcopy(farm.services.records.installed_packages),
        "usage": copy.deepcopy(farm.services.records.screenshot_usage),
    }


@pytest.mark.parametrize("tool", sorted(SESSION_CALLS))
async def test_a_foreign_session_changes_nothing_anywhere(mcp_farm: McpFarm, tool: str) -> None:
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.install_build("alice", session_id)
    before = _snapshot(mcp_farm)
    devices_before = await mcp_farm.services.registry.list_devices()
    await mcp_farm.failed("bob", tool, session_id=session_id, **SESSION_CALLS[tool])
    assert _snapshot(mcp_farm) == before
    assert await mcp_farm.services.registry.list_devices() == devices_before
    still_alice = await mcp_farm.ok("alice", "device.heartbeat", session_id=session_id)
    assert still_alice["lease_id"] == session_id


async def test_without_a_registrar_the_tool_list_is_the_documented_one(mcp_farm: McpFarm) -> None:
    server = create_mcp_server(mcp_farm.services, "alice", CALLERS)
    async with Client(server) as client:
        assert {tool.name for tool in (await client.list_tools()).tools} == set(SCHEMAS)


async def test_a_registrar_adds_its_tool_to_the_list_and_the_tool_answers(
    mcp_farm: McpFarm,
) -> None:
    def register_echo(server: FarmMcpServer) -> None:
        @server.tool(name="probe.echo")
        async def probe_echo() -> str:
            """Reply with a fixed value so the call has an observable result."""
            return "pong"

    server = create_mcp_server(mcp_farm.services, "alice", CALLERS, register_echo)
    async with Client(server) as client:
        assert {tool.name for tool in (await client.list_tools()).tools} == set(SCHEMAS) | {
            "probe.echo"
        }
        result = await client.call_tool("probe.echo", {})
    assert not result.is_error, result.content
    assert [content.text for content in result.content] == ["pong"]
