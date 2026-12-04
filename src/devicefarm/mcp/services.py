"""What the MCP tools need, built by the caller so tests can inject fakes."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol

from devicefarm.contracts.ids import AdbSerial, BuildId, SessionId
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


@dataclass(frozen=True, slots=True)
class McpServices:
    """Everything the tools use.

    `sessions_conn` and `audit` each need a connection nothing else writes through (see
    `AuditLog`). `reset_modes` is the operator's policy for `app.reset`; an empty set
    refuses every reset. `installed` remembers, per session, the build installed through
    `app.install`. `installed_packages` holds every package installed on a phone since it was
    leased, by adb serial, and is shared with `clear_app_state_hook`, which empties it on
    release. Both live in this process only: a farm restart forgets them.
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
    installed_packages: dict[AdbSerial, set[PackageId]]
    installed: dict[SessionId, InstalledApp] = field(default_factory=dict)
    screenshot_usage: dict[SessionId, ScreenshotUsage] = field(default_factory=dict)
