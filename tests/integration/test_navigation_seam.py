"""The navigation seam against the real `SessionGate`, not a double.

The security review that produced `mcp/navigation.py` found that every WP11 test used a
hand-written `CallerSession` double, so the authorisation duty was never exercised. These
tests go through `create_mcp_server`, the real gate, the real audit table and the real
`nav_paths` table.
"""

from __future__ import annotations

import aiosqlite

from tests.integration.mcp_farm import PIXEL, SAMPLE_PACKAGE, McpFarm

BACK_ONLY = {"steps": [{"kind": "back"}]}


async def test_a_foreign_session_is_refused_through_the_real_gate(mcp_farm: McpFarm) -> None:
    """Alice's session is unknown to Bob: no existence oracle, and nothing is touched."""
    session_id = await mcp_farm.reserve("alice")
    refused = await mcp_farm.failed("bob", "ui.run_path", session_id=session_id, name="any")
    missing = await mcp_farm.failed(
        "bob", "ui.run_path", session_id="sess-does-not-exist", name="any"
    )
    # The id Bob asked for is echoed back in both cases, so the two responses differ only in
    # the id he already knew. What must not differ is the code: Bob cannot learn from it
    # whether Alice holds that session.
    assert refused["code"] == missing["code"] == "session_not_found"
    assert set(refused["details"]) == set(missing["details"])


async def test_an_expired_session_cannot_replay_a_path(mcp_farm: McpFarm) -> None:
    """Liveness is checked by the gate, so a lease that ran out is refused by name."""
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.ok("alice", "device.release", session_id=session_id)
    body = await mcp_farm.failed("alice", "ui.run_path", session_id=session_id, name="any")
    assert body["code"] == "lease_expired"


async def test_each_navigation_tool_writes_an_audit_row_naming_it(mcp_farm: McpFarm) -> None:
    """The action argument exists so the trail can tell the three tools apart."""
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.install_build("alice", session_id)
    await mcp_farm.ok("alice", "ui.save_path", session_id=session_id, name="login", spec=BACK_ONLY)
    await mcp_farm.ok("alice", "ui.check_text_layout", session_id=session_id)

    replayed = await mcp_farm.ok("alice", "ui.run_path", session_id=session_id, name="login")
    assert len(replayed["trace"]) == 1

    async with aiosqlite.connect(mcp_farm.db_path) as conn:
        cursor = await conn.execute(
            "SELECT DISTINCT action FROM audit_events WHERE session_id = ?", (session_id,)
        )
        actions = {row[0] for row in await cursor.fetchall()}
    assert {"ui.save_path", "ui.run_path", "ui.check_text_layout"} <= actions


async def test_a_replay_is_refused_when_another_app_is_in_front(mcp_farm: McpFarm) -> None:
    """Taps and keys go to whatever is in front, so input waits for the app's own screen."""
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.install_build("alice", session_id)
    await mcp_farm.ok("alice", "ui.save_path", session_id=session_id, name="login", spec=BACK_ONLY)

    mcp_farm.foreground.shown[PIXEL] = "com.other.foreground"

    refused = await mcp_farm.failed("alice", "ui.run_path", session_id=session_id, name="login")
    assert refused["code"] == "app_not_in_foreground"

    # A read-only tool still works with another app in front.
    checked = await mcp_farm.ok("alice", "ui.check_text_layout", session_id=session_id)
    assert checked["text_nodes"] >= 0


async def test_a_saved_path_survives_into_the_real_store(mcp_farm: McpFarm) -> None:
    """The adapter's repository is the real `SavedPathStore`, not a list in memory."""
    session_id = await mcp_farm.reserve("alice")
    await mcp_farm.install_build("alice", session_id)
    await mcp_farm.ok("alice", "ui.save_path", session_id=session_id, name="login", spec=BACK_ONLY)

    async with aiosqlite.connect(mcp_farm.db_path) as conn:
        cursor = await conn.execute("SELECT name, package_id FROM nav_paths")
        assert await cursor.fetchall() == [("login", SAMPLE_PACKAGE)]
