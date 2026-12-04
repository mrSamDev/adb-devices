"""What the MCP tools need, built by the caller so tests can inject fakes."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from devicefarm.contracts.ids import AdbSerial, BuildId, DeviceId
from devicefarm.contracts.models import PackageId
from devicefarm.contracts.states import Framework

if TYPE_CHECKING:
    import aiosqlite

    from devicefarm.api.audit import AuditLog
    from devicefarm.automation.display import DisplayGuard
    from devicefarm.automation.service import UiAutomation
    from devicefarm.contracts.protocols import (
        AdbClient,
        AppAdapter,
        ArtifactStore,
        Clock,
        Inspector,
    )
    from devicefarm.discovery.registry import DeviceRegistry
    from devicefarm.jobs.runner import JobRunner
    from devicefarm.jobs.store import JobStore
    from devicefarm.scheduling.service import LeaseService


class ResetMode(StrEnum):
    """How `app.reset` returns an app to a clean state."""

    CLEAR_DATA = "clear_data"
    UNINSTALL = "uninstall"


@dataclass(frozen=True, slots=True)
class InstalledApp:
    """The build a session installed; screenshots and crash scans are tied to it."""

    build_id: BuildId
    commit_sha: str
    package_id: PackageId
    framework: Framework


class ForegroundProbe(Protocol):
    """Names the package showing on a phone.

    No `AdbClient` operation reports this yet (see the WP-08 report, Contract requests), so
    the composition root has nothing to inject until the Architect adds one.
    """

    async def foreground_package(self, serial: AdbSerial) -> str | None:
        """Return the foreground package, or `None` when no app is in front."""
        ...


@dataclass(slots=True)
class ScreenshotUsage:
    """Screenshots one session has stored."""

    count: int = 0
    total_bytes: int = 0


@dataclass(slots=True)
class PhoneRecords:
    """What this process knows about the lease each phone is on, by adb serial.

    `installed_packages` holds every package installed since the lease began; `installed` the
    latest build, which screenshots and crash scans are tied to; `screenshot_usage` the
    evidence stored. All three are emptied by `clear_app_state_hook` when the lease ends, and
    all are lost on a farm restart.
    """

    installed_packages: dict[AdbSerial, set[PackageId]] = field(default_factory=dict)
    installed: dict[AdbSerial, InstalledApp] = field(default_factory=dict)
    screenshot_usage: dict[AdbSerial, ScreenshotUsage] = field(default_factory=dict)


class DeviceLocks:
    """One lock per device, held while a tool acts on it and while its lease is cleaned up.

    Without it a call still running when its session ends would act on the next tenant's
    phone: cleanup would finish and the device be re-leased under the call.
    """

    def __init__(self) -> None:
        self._locks: dict[DeviceId, asyncio.Lock] = {}

    def of(self, device_id: DeviceId) -> asyncio.Lock:
        """Return the device's lock, creating it on first use."""
        return self._locks.setdefault(device_id, asyncio.Lock())


@dataclass(frozen=True, slots=True)
class McpServices:
    """Everything the tools use.

    `sessions_conn` and `audit` each need a connection nothing else writes through (see
    `AuditLog`). `reset_modes` is the operator's policy for `app.reset`; an empty set
    refuses every reset. `records` and `locks` must be the same objects the cleanup hooks
    in `mcp.cleanup` were built with.
    """

    leases: LeaseService
    registry: DeviceRegistry
    runner: JobRunner
    jobs: JobStore
    artifacts: ArtifactStore
    audit: AuditLog
    sessions_conn: aiosqlite.Connection
    adb: AdbClient
    automation: UiAutomation
    display: DisplayGuard
    adapter: AppAdapter
    inspector: Inspector
    clock: Clock
    foreground: ForegroundProbe
    reset_modes: frozenset[ResetMode]
    records: PhoneRecords
    locks: DeviceLocks
