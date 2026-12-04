"""Device tools: list, reserve, release, display."""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Literal

from pydantic import ValidationError

from devicefarm.api.audit import AuditUnavailableError
from devicefarm.api.schemas import ReleaseResponse, SessionResponse
from devicefarm.automation.display import DisplayChange
from devicefarm.contracts.errors import AdbCommandFailed, AdbTimeout
from devicefarm.contracts.ids import AdbSerial, DeviceId
from devicefarm.contracts.models import DisplaySettings, Lease
from devicefarm.mcp.errors import InvalidToolArguments, invalid_arguments
from devicefarm.mcp.schemas import DeviceArg, DeviceList, DeviceListing, SessionArg
from devicefarm.mcp.services import McpServices
from devicefarm.mcp.sessions import SessionGate
from devicefarm.scheduling.selection import DeviceCriteria, matches
from devicefarm.scheduling.service import LeaseRequest

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

logger = logging.getLogger(__name__)


def register_device_tools(
    server: MCPServer[None], services: McpServices, gate: SessionGate, caller: str
) -> None:
    """Add `device.list`, `device.reserve`, `device.release` and `device.set_display`."""

    @server.tool(name="device.list")
    async def device_list(filters: DeviceCriteria | None = None) -> DeviceList:
        """List registered devices with model, API level, status and display settings."""
        criteria = filters or DeviceCriteria()
        devices = await services.registry.list_devices()
        async with asyncio.TaskGroup() as group:
            probes = [group.create_task(_display_of(services, d.id, d.adb_serial)) for d in devices]
        listings: list[DeviceListing] = []
        for device, probe in zip(devices, probes, strict=True):
            display = probe.result()
            size = None if display is None else display.physical_size
            if matches(criteria, device, size):
                listings.append(DeviceListing(device=device, display=display))
        return DeviceList(devices=listings)

    @server.tool(name="device.reserve")
    async def device_reserve(
        strategy: Literal["automatic", "explicit"],
        requirements: DeviceCriteria | None = None,
        device_id: DeviceArg | None = None,
    ) -> SessionResponse:
        """Reserve a phone: `automatic` picks by `requirements`, `explicit` takes `device_id`."""
        if strategy == "explicit" and (device_id is None or requirements is not None):
            raise InvalidToolArguments(
                "strategy 'explicit' needs device_id and takes no requirements",
                {"strategy": strategy},
            )
        if strategy == "automatic" and device_id is not None:
            raise InvalidToolArguments(
                "strategy 'automatic' takes requirements, not device_id", {"strategy": strategy}
            )
        session_id, lease = await services.leases.reserve(
            LeaseRequest(
                owner=caller, device_id=device_id, criteria=requirements or DeviceCriteria()
            )
        )
        try:
            await services.audit.record(
                caller, "device.reserve", session_id=session_id, device_id=lease.device_id
            )
        except AuditUnavailableError:
            # The caller never hears of this session, so nobody would release it.
            await services.leases.release(session_id)
            raise
        return SessionResponse(session_id=session_id, lease=lease)

    @server.tool(name="device.release")
    async def device_release(session_id: SessionArg) -> ReleaseResponse:
        """Release a session; display settings are restored and app state cleared first."""
        session = await gate.open(session_id, "device.release")
        try:
            status = await services.leases.release(session.session_id)
        finally:
            services.installed.pop(session.session_id, None)
        return ReleaseResponse(device_status=status)

    @server.tool(name="device.heartbeat")
    async def device_heartbeat(session_id: SessionArg) -> Lease:
        """Extend the session's lease; no other call does."""
        session = await gate.open(session_id, "device.heartbeat")
        return await services.leases.heartbeat(session.session_id)

    @server.tool(name="device.set_display")
    async def device_set_display(
        session_id: SessionArg, font_scale: float | None = None, density: int | None = None
    ) -> DisplaySettings:
        """Override font scale and/or density; restored when the session is released."""
        session = await gate.open(session_id, "device.set_display")
        try:
            change = DisplayChange(font_scale=font_scale, density=density)
        except ValidationError as err:
            raise invalid_arguments(err) from err
        await services.display.apply(session.serial, change)
        return await services.adb.display_settings(session.serial)


async def _display_of(
    services: McpServices, device_id: DeviceId, serial: AdbSerial
) -> DisplaySettings | None:
    try:
        return await services.adb.display_settings(serial)
    except (AdbCommandFailed, AdbTimeout) as err:
        logger.warning(
            "display probe failed; listing the device without display settings",
            extra={"device_id": device_id, "code": err.code},
        )
        return None
