"""REST endpoints. Every mutating call is audited under the authenticated caller."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Final

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import PlainTextResponse

from devicefarm.api.audit import AuditUnavailableError
from devicefarm.api.errors import ErrorResponse
from devicefarm.api.schemas import (
    BuildResponse,
    BuildSubmitRequest,
    JobAccepted,
    ReadyResponse,
    ReleaseResponse,
    ReserveRequest,
    SessionResponse,
)
from devicefarm.api.sessions import (
    SessionForbiddenError,
    SessionRecord,
    owned_session,
)
from devicefarm.app import HealthResponse
from devicefarm.build.files import MAX_LOG_BYTES, read_regular
from devicefarm.contracts.errors import ArtifactNotFound, DeviceFarmError
from devicefarm.contracts.ids import ArtifactId, BuildId, JobId, SessionId
from devicefarm.contracts.models import ArtifactRecord, Device, Lease
from devicefarm.diagnostics.redaction import redact
from devicefarm.jobs.runner import BuildJobRequest
from devicefarm.jobs.store import (
    BuildNotFoundError,
    JobAlreadyFinishedError,
    JobNotFoundError,
    JobRecord,
)
from devicefarm.scheduling.service import LeaseRequest

if TYPE_CHECKING:
    from devicefarm.api.app import ApiServices

_ERRORS: Final[dict[int | str, dict[str, Any]]] = {
    401: {"model": ErrorResponse},
    404: {"model": ErrorResponse},
    409: {"model": ErrorResponse},
    422: {"model": ErrorResponse},
}
router = APIRouter(responses=_ERRORS)


def _services(request: Request) -> ApiServices:
    services: ApiServices = request.app.state.services
    return services


def _caller(request: Request) -> str:
    caller: str = request.state.caller
    return caller


Services = Annotated["ApiServices", Depends(_services)]
Caller = Annotated[str, Depends(_caller)]


@router.get("/health")
async def health() -> HealthResponse:
    """Liveness; says nothing about dependencies."""
    return HealthResponse(status="ok")


@router.get("/ready")
async def ready(services: Services) -> ReadyResponse:
    """Readiness: the database answers and adb is reachable."""
    await services.adb.devices_l()
    await services.registry.list_devices()
    return ReadyResponse(status="ready")


@router.get("/devices")
async def list_devices(services: Services) -> list[Device]:
    """Every registered device with status, health and current lease."""
    return await services.registry.list_devices()


@router.post("/sessions", status_code=201)
async def reserve_session(
    body: ReserveRequest, services: Services, caller: Caller
) -> SessionResponse:
    """Reserve a device, by `device_id` or by `criteria`."""
    session_id, lease = await services.leases.reserve(
        LeaseRequest(owner=caller, device_id=body.device_id, criteria=body.criteria)
    )
    try:
        await services.audit.record(
            caller, "session.reserve", session_id=session_id, device_id=lease.device_id
        )
    except AuditUnavailableError:
        # The client never hears of this session, so nobody would ever release it.
        await services.leases.release(session_id)
        raise
    return SessionResponse(session_id=session_id, lease=lease)


async def _owned(
    services: ApiServices, session_id: SessionId, caller: str, action: str
) -> SessionRecord:
    try:
        return await owned_session(services.sessions_conn, session_id, caller)
    except SessionForbiddenError:
        await services.audit.record(
            caller,
            f"{action}.denied",
            session_id=session_id,
            details={"code": SessionForbiddenError.code},
        )
        raise


@router.post("/sessions/{session_id}/heartbeat")
async def heartbeat_session(session_id: SessionId, services: Services, caller: Caller) -> Lease:
    """Extend the lease of a session the caller owns."""
    session = await _owned(services, session_id, caller, "session.heartbeat")
    await services.audit.record(
        caller, "session.heartbeat", session_id=session_id, device_id=session.device_id
    )
    return await services.leases.heartbeat(session_id)


@router.delete("/sessions/{session_id}")
async def release_session(
    session_id: SessionId, services: Services, caller: Caller
) -> ReleaseResponse:
    """Release a session the caller owns; cleanup runs before the device is available again."""
    session = await _owned(services, session_id, caller, "session.release")
    await services.audit.record(
        caller, "session.release", session_id=session_id, device_id=session.device_id
    )
    return ReleaseResponse(device_status=await services.leases.release(session_id))


@router.post("/builds", status_code=202, responses={429: {"model": ErrorResponse}})
async def submit_build(
    body: BuildSubmitRequest, response: Response, services: Services, caller: Caller
) -> JobAccepted:
    """Queue a build; returns at once, poll the job."""
    job_id, build_id = await services.runner.submit_build(
        BuildJobRequest(
            framework=body.framework,
            commit_sha=body.commit_sha,
            worktree=Path(body.worktree),
            timeout_seconds=body.timeout_seconds,
            project_file=body.project_file,
            target_framework=body.target_framework,
        ),
        caller,
    )
    try:
        await services.audit.record(
            caller,
            "build.submit",
            build_id=build_id,
            details={"job_id": job_id, "framework": body.framework.value},
        )
    except AuditUnavailableError:
        await services.runner.cancel(job_id, caller)
        raise
    response.headers["Location"] = f"/jobs/{job_id}"
    return JobAccepted(job_id=job_id, build_id=build_id)


@router.get("/builds/{build_id}")
async def get_build(build_id: BuildId, services: Services, caller: Caller) -> BuildResponse:
    """Build identity, manifest once built, and its job; only for the caller who submitted it."""
    build = await services.jobs.get_build(build_id, caller)
    return BuildResponse(
        build_id=build.id,
        framework=build.framework,
        commit_sha=build.commit_sha,
        manifest=build.manifest,
        job=await services.jobs.get_job(build.job_id, caller),
    )


@router.get("/builds/{build_id}/log", responses={200: {"content": {"text/plain": {}}}})
async def get_build_log(build_id: BuildId, services: Services, caller: Caller) -> PlainTextResponse:
    """The build log with secrets redacted; stored logs are untrusted and unredacted."""
    build = await services.jobs.get_build(build_id, caller)
    if build.apk_path is None:
        raise BuildNotFoundError(
            f"build {build_id} has no stored log yet; poll its job until it succeeds",
            {"build_id": build_id},
        )
    raw = await _read_log(build.apk_path.with_name("build.log"))
    text = redact(raw.decode("utf-8", errors="replace"))
    return PlainTextResponse(text, headers={"X-Content-Type-Options": "nosniff"})


@router.get("/jobs/{job_id}")
async def get_job(job_id: JobId, services: Services, caller: Caller) -> JobRecord:
    """Job state; poll until it is terminal."""
    return await services.jobs.get_job(job_id, caller)


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: JobId, services: Services, caller: Caller) -> JobRecord:
    """Cancel a queued or running job the caller submitted.

    The attempt is audited first, then the job is marked cancelled; a running build is
    stopped (its container removed) before the response is sent.
    """
    await services.audit.record(caller, "job.cancel", details={"job_id": job_id})
    try:
        await services.runner.cancel(job_id, caller)
    except (JobNotFoundError, JobAlreadyFinishedError) as err:
        await services.audit.record(
            caller, "job.cancel_denied", details={"job_id": job_id, "code": err.code}
        )
        raise
    return await services.jobs.get_job(job_id, caller)


@router.get("/artifacts/{artifact_id}")
async def get_artifact(
    artifact_id: ArtifactId, services: Services, caller: Caller
) -> ArtifactRecord:
    """Artifact metadata: kind, checksum, build ID and commit SHA."""
    return await _owned_artifact(services, artifact_id, caller)


@router.get(
    "/artifacts/{artifact_id}/content",
    responses={200: {"content": {"application/octet-stream": {}}}},
)
async def get_artifact_content(
    artifact_id: ArtifactId, services: Services, caller: Caller
) -> Response:
    """Artifact bytes, served as a download so a stored page or SVG cannot run in a browser."""
    record = await _owned_artifact(services, artifact_id, caller)
    content = await services.artifacts.get(artifact_id)
    return Response(
        content,
        media_type=record.meta.media_type,
        headers={
            "X-Content-Type-Options": "nosniff",
            "Content-Disposition": f'attachment; filename="{artifact_id}"',
        },
    )


async def _owned_artifact(
    services: ApiServices, artifact_id: ArtifactId, caller: str
) -> ArtifactRecord:
    """An artifact belongs to whoever owns the build it is tied to."""
    record = await services.artifacts.record(artifact_id)
    try:
        await services.jobs.get_build(record.meta.build_id, caller)
    except BuildNotFoundError as err:
        raise ArtifactNotFound(
            f"artifact {artifact_id} does not exist", {"artifact_id": artifact_id}
        ) from err
    return record


async def _read_log(path: Path) -> bytes:
    try:
        return await asyncio.to_thread(read_regular, path, MAX_LOG_BYTES)
    except OSError as err:
        raise DeviceFarmError(
            "the stored build log cannot be read; the build store may be damaged",
            {"file": path.name},
        ) from err
