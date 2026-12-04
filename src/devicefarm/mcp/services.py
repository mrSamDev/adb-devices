"""What the MCP tools need, built by the caller so tests can inject fakes."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from typing import TYPE_CHECKING

from devicefarm.contracts.ids import BuildId, SessionId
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


@dataclass(frozen=True, slots=True)
class McpServices:
    """Everything the tools use.

    `sessions_conn` and `audit` each need a connection nothing else writes through (see
    `AuditLog`). `reset_modes` is the operator's policy for `app.reset`; an empty set
    refuses every reset. `installed` remembers, per session, the build installed through
    `app.install`; it lives in this process only.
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
    reset_modes: frozenset[ResetMode]
    installed: dict[SessionId, InstalledApp] = field(default_factory=dict)
