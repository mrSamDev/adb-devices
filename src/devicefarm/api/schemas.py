"""Request and response bodies that are not already contract models."""

from __future__ import annotations

from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from devicefarm.config import RepoPath
from devicefarm.contracts.ids import BuildId, DeviceId, JobId, SessionId
from devicefarm.contracts.models import BuildManifest, CommitSha, Lease
from devicefarm.contracts.states import DeviceStatus, Framework
from devicefarm.jobs.store import JobRecord
from devicefarm.scheduling.selection import DeviceCriteria

MAX_BUILD_TIMEOUT_SECONDS: Final = 3600


class _Body(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ReadyResponse(_Body):
    """Dependencies the farm needs are reachable."""

    status: Literal["ready"]


class ReserveRequest(_Body):
    """Explicit selection with `device_id`, automatic selection with `criteria`."""

    device_id: Annotated[DeviceId, Field(min_length=1, max_length=128)] | None = None
    criteria: DeviceCriteria = DeviceCriteria()


class SessionResponse(_Body):
    """A reserved session and the lease behind it."""

    session_id: SessionId
    lease: Lease


class ReleaseResponse(_Body):
    """`maintenance` means cleanup failed and the phone needs a human."""

    device_status: DeviceStatus


class BuildSubmitRequest(_Body):
    """What to build.

    `worktree` is only a string here; the build provider confines it to the operator's
    worktree root and rejects anything outside.
    """

    framework: Framework
    commit_sha: CommitSha
    worktree: str = Field(min_length=1, max_length=4096)
    timeout_seconds: int = Field(gt=0, le=MAX_BUILD_TIMEOUT_SECONDS)
    project_file: Annotated[RepoPath, Field(max_length=512)] | None = None
    target_framework: str | None = Field(default=None, pattern=r"^[A-Za-z0-9.\-]{1,64}$")


class JobAccepted(_Body):
    """Returned with 202; poll `GET /jobs/{job_id}` or `GET /builds/{build_id}`."""

    job_id: JobId
    build_id: BuildId


class BuildResponse(_Body):
    """A build, its manifest once it exists, and the job producing it.

    The stored APK path is left out: clients install by build ID.
    """

    build_id: BuildId
    framework: Framework
    commit_sha: CommitSha
    manifest: BuildManifest | None
    job: JobRecord
