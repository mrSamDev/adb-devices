"""Registers WP11's MCP tools on a server `mcp/` owns.

`create_mcp_server` takes one `extra_registrar` callback for work packages that have a backend
but do not own `mcp/`; this is WP11's. It only adds tools — every call still goes through the
`CallerSession` that `mcp/` provides, so a foreign or expired session is refused before a phone
is touched.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Final

from pydantic import Field

from devicefarm.contracts.ids import SessionId
from devicefarm.navigation.tools import (
    LayoutCheckResult,
    NameArg,
    NavigationServices,
    RunPathResult,
    SavedPathSpec,
    SavePathResult,
    check_text_layout_tool,
    run_path_tool,
    save_path_tool,
)

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

MAX_SESSION_ARG_CHARS: Final = 128
SessionArg = Annotated[SessionId, Field(min_length=1, max_length=MAX_SESSION_ARG_CHARS)]


def register_navigation_tools(server: MCPServer[None], services: NavigationServices) -> None:
    """Add `ui.save_path`, `ui.run_path` and `ui.check_text_layout`.

    Args:
        server: The server being built; the hook passes the one it is filling in.
        services: WP11's backends, including the `CallerSession` that reaches `mcp/`'s gate.
    """

    @server.tool(name="ui.save_path")
    async def ui_save_path(
        session_id: SessionArg, name: NameArg, spec: SavedPathSpec
    ) -> SavePathResult:
        """Save a successful exploration as a named path for this app; replay it with run_path."""
        return await save_path_tool(services, session_id, name, spec)

    @server.tool(name="ui.run_path")
    async def ui_run_path(session_id: SessionArg, name: NameArg) -> RunPathResult:
        """Replay a saved path step by step and return its trace; screen text is not repeated."""
        return await run_path_tool(services, session_id, name)

    @server.tool(name="ui.check_text_layout")
    async def ui_check_text_layout(session_id: SessionArg) -> LayoutCheckResult:
        """List the on-screen labels that are cut short or lie outside the screen."""
        return await check_text_layout_tool(services, session_id)
