"""Builds the MCP server for one caller and runs it over stdio."""

from __future__ import annotations

import logging
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import CallToolResult, InputRequiredResult

from devicefarm.automation.display import DisplayGuard, DisplayRestoreError
from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.mcp.apps import register_app_tools
from devicefarm.mcp.devices import register_device_tools
from devicefarm.mcp.errors import failure_result
from devicefarm.mcp.evidence import register_evidence_tools
from devicefarm.mcp.services import McpServices
from devicefarm.mcp.sessions import SessionGate
from devicefarm.mcp.ui import register_ui_tools
from devicefarm.security.auth import CALLER_NAME

logger = logging.getLogger(__name__)


class FarmMcpServer(MCPServer[None]):
    """`MCPServer` whose failed calls all carry the farm's error shape.

    The SDK words argument-validation and crash failures itself; this turns every
    `ToolError` into `{"error": {"code", "message", "details"}}` so agents parse one format.
    """

    async def call_tool(
        self, name: str, arguments: dict[str, Any], context: Context[None, Any] | None = None
    ) -> CallToolResult | InputRequiredResult:
        """Run the tool; a failure comes back as an error result, never as a protocol error."""
        try:
            return await super().call_tool(name, arguments, context)
        except ToolError as err:
            return failure_result(err)


def create_mcp_server(services: McpServices, caller: str) -> FarmMcpServer:
    """Build a server whose tools act only for `caller`.

    Args:
        services: Backends the tools call.
        caller: Caller name from the validated auth configuration; it owns every session
            this server reserves and is the only owner it may act for.

    Raises:
        ConfigInvalid: `caller` is not a valid caller name.
    """
    if CALLER_NAME.fullmatch(caller) is None:
        raise ConfigInvalid(
            "the MCP caller must be a name from the token configuration "
            "(lowercase letters, digits, '_', '.', '-')",
            {"caller": caller},
        )
    server = FarmMcpServer(name="devicefarm")
    gate = SessionGate(services, caller)
    register_device_tools(server, services, gate, caller)
    register_app_tools(server, services, gate, caller)
    register_ui_tools(server, services, gate)
    register_evidence_tools(server, services, gate, caller)
    return server


async def restore_display_on_start(display: DisplayGuard) -> None:
    """Undo display overrides a crashed farm left on phones.

    A journal that cannot be restored stays on disk for the release-time retry, so a
    single unreachable phone does not keep the whole farm from starting.
    """
    try:
        restored = await display.restore_pending()
    except DisplayRestoreError as err:
        logger.exception("display restore at start-up incomplete", extra=err.details)
        return
    if restored:
        logger.info(
            "restored display settings left by a previous run", extra={"count": len(restored)}
        )


async def serve_stdio(services: McpServices, caller: str) -> None:
    """Restore leftover display settings, then serve over stdio until the client leaves."""
    await restore_display_on_start(services.display)
    await create_mcp_server(services, caller).run_stdio_async()
