"""One contract per tool: schema, error shape, refusal of foreign sessions."""

from __future__ import annotations

import re
from typing import Any

import pytest
from mcp import Client

from tests.integration.mcp_farm import McpFarm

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
    "ui.swipe": {"start": {"x": 1, "y": 1}, "end": {"x": 2, "y": 2}},
    "ui.enter_text": {"text": "hi"},
    "ui.press_back": {},
    "ui.wait_for": {"target": {"test_id": "x"}},
    "diag.logs": {},
    "diag.crash_info": {},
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
