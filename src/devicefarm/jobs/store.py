"""Persistence for jobs and the builds they produce.

Every transition is one conditional UPDATE checked by `rowcount`, so a cancel racing a
worker's finish can never resurrect or overwrite a terminal state.
"""

from __future__ import annotations

import asyncio
import sqlite3
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar, Final

import aiosqlite
from pydantic import AwareDatetime, BaseModel, ConfigDict

from devicefarm.contracts.errors import BuildFailed, DeviceFarmError
from devicefarm.contracts.ids import BuildId, JobId
from devicefarm.contracts.models import BuildManifest, CommitSha
from devicefarm.contracts.protocols import Clock
from devicefarm.contracts.states import Framework, JobState

BUILD_KIND: Final = "build"
_TERMINAL: Final = (
    JobState.SUCCEEDED,
    JobState.FAILED,
    JobState.CANCELLED,
    JobState.TIMED_OUT,
)


class BuildIdTakenError(BuildFailed):
    """A build with this ID already exists; IDs are never reused."""

    code: ClassVar[str] = "build_id_taken"


class JobNotFoundError(DeviceFarmError):
    """No job with the given ID."""

    code: ClassVar[str] = "job_not_found"


class BuildNotFoundError(DeviceFarmError):
    """No build with the given ID."""

    code: ClassVar[str] = "build_not_found"


class JobAlreadyFinishedError(DeviceFarmError):
    """The job reached a terminal state before the request arrived."""

    code: ClassVar[str] = "job_already_finished"


class _Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class JobRecord(_Record):
    """A row of `jobs`."""

    id: JobId
    kind: str
    state: JobState
    created_at: AwareDatetime
    started_at: AwareDatetime | None
    finished_at: AwareDatetime | None
    error_code: str | None
    error_message: str | None


class BuildRecord(_Record):
    """A row of `builds`; `manifest` and `apk_path` are set once the build succeeded."""

    id: BuildId
    job_id: JobId
    framework: Framework
    commit_sha: CommitSha
    created_at: AwareDatetime
    manifest: BuildManifest | None
    apk_path: Path | None


@dataclass(frozen=True, slots=True)
class BuildSubmission:
    """What is persisted when a build is accepted."""

    job_id: JobId
    build_id: BuildId
    framework: Framework
    commit_sha: str
    worktree: Path


def _utc_text(moment: datetime) -> str:
    return moment.astimezone(UTC).isoformat()


def _optional_time(text: str | None) -> datetime | None:
    return None if text is None else datetime.fromisoformat(text)


class JobStore:
    """Job and build rows over one SQLite connection.

    Writes are serialised by a lock: the connection has one transaction, so a rollback
    after a duplicate build ID would otherwise also discard another task's pending insert.
    """

    def __init__(self, conn: aiosqlite.Connection, clock: Clock) -> None:
        self._conn = conn
        self._clock = clock
        self._write_lock = asyncio.Lock()

    async def submit_build(self, submission: BuildSubmission) -> None:
        """Insert a queued job and its build in one transaction.

        Raises:
            BuildIdTakenError: `build_id` exists. `builds.id` is the uniqueness guarantee the
                build framework leaves to its callers.
        """
        async with self._write_lock:
            now = _utc_text(self._clock.now())
            try:
                await self._conn.execute(
                    "INSERT INTO jobs (id, kind, state, created_at) VALUES (?, ?, 'queued', ?)",
                    (submission.job_id, BUILD_KIND, now),
                )
                await self._conn.execute(
                    "INSERT INTO builds (id, job_id, framework, commit_sha, worktree, created_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        submission.build_id,
                        submission.job_id,
                        submission.framework.value,
                        submission.commit_sha,
                        str(submission.worktree),
                        now,
                    ),
                )
                await self._conn.commit()
            except sqlite3.IntegrityError as err:
                await self._conn.rollback()
                raise BuildIdTakenError(
                    f"build {submission.build_id} already exists; submit with a new build ID",
                    {"build_id": submission.build_id},
                ) from err

    async def claim(self, job_id: JobId) -> bool:
        """Move `queued` to `running`; False if another worker or a cancel got there first."""
        async with self._write_lock:
            cursor = await self._conn.execute(
                "UPDATE jobs SET state = 'running', started_at = ? "
                "WHERE id = ? AND state = 'queued'",
                (_utc_text(self._clock.now()), job_id),
            )
            await self._conn.commit()
            return cursor.rowcount == 1

    async def finish(
        self,
        job_id: JobId,
        state: JobState,
        error_code: str | None = None,
        error_message: str | None = None,
    ) -> bool:
        """Move `running` to a terminal state; False if the job is no longer running."""
        async with self._write_lock:
            if state not in _TERMINAL:
                raise ValueError(f"finish needs a terminal state, got {state}")
            cursor = await self._conn.execute(
                "UPDATE jobs SET state = ?, finished_at = ?, error_code = ?, error_message = ? "
                "WHERE id = ? AND state = 'running'",
                (state.value, _utc_text(self._clock.now()), error_code, error_message, job_id),
            )
            await self._conn.commit()
            return cursor.rowcount == 1

    async def cancel(self, job_id: JobId) -> None:
        """Mark a queued or running job cancelled.

        Stopping whatever the job is executing is the runner's job; this only wins the
        state transition.

        Raises:
            JobNotFoundError: No such job.
            JobAlreadyFinishedError: The job is already terminal.
        """
        async with self._write_lock:
            cursor = await self._conn.execute(
                "UPDATE jobs SET state = 'cancelled', finished_at = ? "
                "WHERE id = ? AND state IN ('queued', 'running')",
                (_utc_text(self._clock.now()), job_id),
            )
            await self._conn.commit()
            if cursor.rowcount == 1:
                return
            job = await self.get_job(job_id)
            raise JobAlreadyFinishedError(
                f"job {job_id} already {job.state}; nothing to cancel",
                {"job_id": job_id, "state": job.state.value},
            )

    async def record_build(self, manifest: BuildManifest, apk_path: Path) -> None:
        """Store a finished build's manifest and the path of its published APK."""
        async with self._write_lock:
            cursor = await self._conn.execute(
                "UPDATE builds SET package_id = ?, apk_path = ?, apk_sha256 = ?, manifest_json = ? "
                "WHERE id = ?",
                (
                    manifest.package_id,
                    str(apk_path),
                    manifest.apk_sha256,
                    manifest.model_dump_json(),
                    manifest.build_id,
                ),
            )
            await self._conn.commit()
            if cursor.rowcount != 1:
                raise BuildNotFoundError(
                    f"build {manifest.build_id} does not exist", {"build_id": manifest.build_id}
                )

    async def fail_interrupted(self) -> int:
        """End jobs a previous process left queued or running; return how many.

        Their request parameters lived in memory, so they cannot resume.
        """
        async with self._write_lock:
            cursor = await self._conn.execute(
                "UPDATE jobs SET state = 'failed', finished_at = ?, "
                "error_code = 'job_interrupted', "
                "error_message = 'the farm restarted before this job finished; submit it again' "
                "WHERE state IN ('queued', 'running')",
                (_utc_text(self._clock.now()),),
            )
            await self._conn.commit()
            return cursor.rowcount

    async def get_job(self, job_id: JobId) -> JobRecord:
        """Return the job; raises `JobNotFoundError`."""
        async with self._conn.execute(
            "SELECT id, kind, state, created_at, started_at, finished_at, error_code, "
            "error_message FROM jobs WHERE id = ?",
            (job_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            raise JobNotFoundError(f"no job {job_id}", {"job_id": job_id})
        return JobRecord(
            id=JobId(row[0]),
            kind=row[1],
            state=JobState(row[2]),
            created_at=datetime.fromisoformat(row[3]),
            started_at=_optional_time(row[4]),
            finished_at=_optional_time(row[5]),
            error_code=row[6],
            error_message=row[7],
        )

    async def get_build(self, build_id: BuildId) -> BuildRecord:
        """Return the build; raises `BuildNotFoundError`."""
        async with self._conn.execute(
            "SELECT id, job_id, framework, commit_sha, created_at, manifest_json, apk_path "
            "FROM builds WHERE id = ?",
            (build_id,),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            raise BuildNotFoundError(f"no build {build_id}", {"build_id": build_id})
        return BuildRecord(
            id=BuildId(row[0]),
            job_id=JobId(row[1]),
            framework=Framework(row[2]),
            commit_sha=row[3],
            created_at=datetime.fromisoformat(row[4]),
            manifest=None if row[5] is None else BuildManifest.model_validate_json(row[5]),
            apk_path=None if row[6] is None else Path(row[6]),
        )
