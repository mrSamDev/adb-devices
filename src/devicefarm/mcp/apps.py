"""App tools: build, install, launch, stop, reset."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import TYPE_CHECKING

from devicefarm.api.audit import AuditUnavailableError
from devicefarm.api.schemas import BuildSubmitRequest, JobAccepted
from devicefarm.contracts.errors import AdbCommandFailed, AdbTimeout
from devicefarm.jobs.runner import BuildJobRequest
from devicefarm.jobs.store import BuildNotFoundError
from devicefarm.mcp.errors import ResetNotAllowedError
from devicefarm.mcp.schemas import (
    BuildArg,
    BuildStatus,
    InstallResult,
    JobStatus,
    SessionAck,
    SessionArg,
)
from devicefarm.mcp.services import InstalledApp, McpServices, ResetMode
from devicefarm.mcp.sessions import OwnedSession, SessionGate

if TYPE_CHECKING:
    from mcp.server.mcpserver import MCPServer

logger = logging.getLogger(__name__)


def register_app_tools(
    server: MCPServer[None], services: McpServices, gate: SessionGate, caller: str
) -> None:
    """Add `app.build`, `app.get_build`, `app.install`, `app.launch`, `app.stop`, `app.reset`."""

    @server.tool(name="app.build")
    async def app_build(source: BuildSubmitRequest) -> JobAccepted:
        """Queue a build of a commit; returns at once, poll `app.get_build` with the build ID."""
        job_id, build_id = await services.runner.submit_build(
            BuildJobRequest(
                framework=source.framework,
                commit_sha=source.commit_sha,
                worktree=Path(source.worktree),
                timeout_seconds=source.timeout_seconds,
                project_file=source.project_file,
                target_framework=source.target_framework,
            ),
            caller,
        )
        try:
            await services.audit.record(
                caller,
                "app.build",
                build_id=build_id,
                details={"job_id": job_id, "framework": source.framework.value},
            )
        except AuditUnavailableError:
            await services.runner.cancel(job_id, caller)
            raise
        return JobAccepted(job_id=job_id, build_id=build_id)

    @server.tool(name="app.get_build")
    async def app_get_build(build_id: BuildArg) -> BuildStatus:
        """Build status, manifest once built, and its job; only for builds you submitted."""
        build = await services.jobs.get_build(build_id, caller)
        job = await services.jobs.get_job(build.job_id, caller)
        return BuildStatus(
            build_id=build.id,
            framework=build.framework,
            commit_sha=build.commit_sha,
            manifest=build.manifest,
            job=JobStatus(
                id=job.id,
                state=job.state,
                created_at=job.created_at,
                started_at=job.started_at,
                finished_at=job.finished_at,
                error_code=job.error_code,
                error_message=job.error_message,
            ),
        )

    @server.tool(name="app.install")
    async def app_install(session_id: SessionArg, build_id: BuildArg) -> InstallResult:
        """Install a finished build, by ID, on the session's phone."""
        session = await gate.open(session_id, "app.install")
        build = await services.jobs.get_build(build_id, caller)
        if build.manifest is None or build.apk_path is None:
            raise BuildNotFoundError(
                f"build {build_id} is not built yet; poll app.get_build until its job succeeds",
                {"build_id": build_id},
            )
        await services.adb.install(session.serial, build.apk_path)
        services.installed[session.session_id] = InstalledApp(
            build_id=build.id,
            commit_sha=build.commit_sha,
            package_id=build.manifest.package_id,
            framework=build.framework,
        )
        return InstallResult(
            session_id=session.session_id, build_id=build.id, package_id=build.manifest.package_id
        )

    @server.tool(name="app.launch")
    async def app_launch(session_id: SessionArg) -> SessionAck:
        """Start the installed app."""
        session = await gate.open(session_id, "app.launch")
        await services.adb.launch(session.serial, gate.installed(session).package_id)
        return _ack(session)

    @server.tool(name="app.stop")
    async def app_stop(session_id: SessionArg) -> SessionAck:
        """Force-stop the installed app."""
        session = await gate.open(session_id, "app.stop")
        await services.adb.force_stop(session.serial, gate.installed(session).package_id)
        return _ack(session)

    @server.tool(name="app.reset")
    async def app_reset(session_id: SessionArg, mode: ResetMode) -> SessionAck:
        """Clear the app's data or uninstall it; only the modes the operator allows."""
        session = await gate.open(session_id, "app.reset")
        app = gate.installed(session)
        if mode not in services.reset_modes:
            raise ResetNotAllowedError(
                f"app.reset mode {mode.value} is not allowed by the operator's policy",
                {"mode": mode.value},
            )
        if mode is ResetMode.CLEAR_DATA:
            await services.adb.clear_data(session.serial, app.package_id)
        else:
            await services.adb.uninstall(session.serial, app.package_id)
            del services.installed[session.session_id]
        return _ack(session)


async def clear_app_state(services: McpServices, session: OwnedSession) -> None:
    """Clear the data of the app a session installed, as part of release.

    A phone that cannot be cleared must not stay leased, so the failure is logged and the
    release goes on.
    """
    app = services.installed.get(session.session_id)
    if app is None:
        return
    try:
        await services.adb.clear_data(session.serial, app.package_id)
    except (AdbCommandFailed, AdbTimeout):
        logger.warning(
            "could not clear app data on release",
            extra={"session_id": session.session_id, "device_id": session.device_id},
            exc_info=True,
        )


def _ack(session: OwnedSession) -> SessionAck:
    return SessionAck(session_id=session.session_id, device_id=session.device_id)
