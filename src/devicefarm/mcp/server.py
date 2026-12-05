"""Builds the MCP server for one caller and runs it over stdio."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.types import CallToolResult, InputRequiredResult

from devicefarm.automation.display import DisplayGuard, DisplayRestoreError
from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.mcp.apps import register_app_tools
from devicefarm.mcp.devices import register_device_tools
from devicefarm.mcp.errors import failure_result, tool_not_found
from devicefarm.mcp.evidence import register_evidence_tools
from devicefarm.mcp.navigation import navigation_services
from devicefarm.mcp.services import McpServices
from devicefarm.mcp.sessions import SessionGate, holding_device_locks
from devicefarm.mcp.ui import register_ui_tools
from devicefarm.navigation.register import register_navigation_tools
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
        if name not in {tool.name for tool in await self.list_tools()}:
            return tool_not_found()
        async with holding_device_locks():
            try:
                return await super().call_tool(name, arguments, context)
            except ToolError as err:
                return failure_result(err)


def create_mcp_server(
    services: McpServices,
    caller: str,
    configured_callers: frozenset[str],
    extra_registrar: Callable[[FarmMcpServer], None] | None = None,
) -> FarmMcpServer:
    """Build a server whose tools act only for `caller`.

    Args:
        services: Backends the tools call.
        caller: Caller name; it owns every session this server reserves and is the only
            owner it may act for.
        configured_callers: The caller names of the validated token configuration, the same
            set `BearerAuthenticator` and `RunnerSettings.known_callers` use.
        extra_registrar: Adds the tools of a module that does not own `mcp/`. One plain
            callable, not a registry, because only a work package with its own backend
            needs it and `mcp/` keeps the decision of when its tools are added. The
            navigation tools are registered without it: the security review found that an
            optional seam is one a caller forgets, so `mcp/navigation.py` is wired here
            unconditionally.

    Raises:
        ConfigInvalid: `caller` is not a valid name or not a configured caller. The message
            does not repeat it.
    """
    if CALLER_NAME.fullmatch(caller) is None or caller not in configured_callers:
        raise ConfigInvalid(
            "the MCP caller must be one of the callers in the token configuration; "
            "check the caller name the server is started with"
        )
    server = FarmMcpServer(name="devicefarm")
    gate = SessionGate(services, caller)
    register_device_tools(server, services, gate, caller)
    register_app_tools(server, services, gate, caller)
    register_ui_tools(server, services, gate)
    register_evidence_tools(server, services, gate, caller)
    register_navigation_tools(server, navigation_services(services, gate, caller))
    if extra_registrar is not None:
        extra_registrar(server)
    return server


async def restore_display_on_start(display: DisplayGuard) -> None:
    """Undo display overrides a crashed farm left on phones.

    The composition root calls this once per farm process, before the first reservation: it
    restores every journal, so running it while sessions are active would reset their
    phones. `DisplayGuard` offers no per-journal restore, so active devices cannot be
    skipped here.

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


async def serve_stdio(
    services: McpServices, caller: str, configured_callers: frozenset[str]
) -> None:
    """Serve the tools over stdio until the client leaves."""
    await create_mcp_server(services, caller, configured_callers).run_stdio_async()
