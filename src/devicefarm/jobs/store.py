"""Persistence for jobs and the builds they produce.

Every transition is one conditional UPDATE checked by `rowcount`, so a cancel racing a
worker's finish can never resurrect or overwrite a terminal state.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Collection
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import ClassVar, Final

import aiosqlite
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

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


class JobIdTakenError(DeviceFarmError):
    """The job ID factory repeated an ID; this is a farm fault, not a caller mistake."""

    code: ClassVar[str] = "job_id_taken"


class InvalidJobTransitionError(DeviceFarmError):
    """`finish` was asked for a state that is not terminal."""

    code: ClassVar[str] = "invalid_job_transition"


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
    owner: str
    # Holds the caller's host worktree path; stored for restart, never serialised to clients.
    payload_json: str | None = Field(exclude=True, repr=False)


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
    owner: str
    payload_json: str


@dataclass(frozen=True, slots=True)
class QueuedBuild:
    """A queued job that can be handed back to the workers after a restart."""

    job_id: JobId
    build_id: BuildId
    owner: str
    payload_json: str


def _duplicate_error(err: sqlite3.IntegrityError, submission: BuildSubmission) -> Exception:
    """Map a unique-constraint failure to the ID that collided; anything else is unexpected."""
    message = str(err)
    if "builds.id" in message:
        return BuildIdTakenError(
            f"build {submission.build_id} already exists; submit with a new build ID",
            {"build_id": submission.build_id},
        )
    if "jobs.id" in message:
        return JobIdTakenError(
            f"job {submission.job_id} already exists; the job ID source repeated an ID",
            {"job_id": submission.job_id},
        )
    return err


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
                    "INSERT INTO jobs (id, kind, state, created_at, owner, payload_json) "
                    "VALUES (?, ?, 'queued', ?, ?, ?)",
                    (submission.job_id, BUILD_KIND, now, submission.owner, submission.payload_json),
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
                raise _duplicate_error(err, submission) from err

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
                raise InvalidJobTransitionError(
                    f"job {job_id} cannot be finished as {state}; use a terminal state",
                    {"job_id": job_id, "state": state.value},
                )
            cursor = await self._conn.execute(
                "UPDATE jobs SET state = ?, finished_at = ?, error_code = ?, error_message = ? "
                "WHERE id = ? AND state = 'running'",
                (state.value, _utc_text(self._clock.now()), error_code, error_message, job_id),
            )
            await self._conn.commit()
            return cursor.rowcount == 1

    async def cancel(self, job_id: JobId, caller: str) -> None:
        """Mark a queued or running job of `caller` cancelled.

        Stopping whatever the job is executing is the runner's job; this only wins the
        state transition.

        Raises:
            JobNotFoundError: No such job, or it belongs to another caller.
            JobAlreadyFinishedError: The job is already terminal.
        """
        async with self._write_lock:
            cursor = await self._conn.execute(
                "UPDATE jobs SET state = 'cancelled', finished_at = ? "
                "WHERE id = ? AND owner = ? AND state IN ('queued', 'running')",
                (_utc_text(self._clock.now()), job_id, caller),
            )
            await self._conn.commit()
            if cursor.rowcount == 1:
                return
            job = await self._fetch_job(job_id, caller)
            raise JobAlreadyFinishedError(
                f"job {job_id} already {job.state}; nothing to cancel",
                {"job_id": job_id, "state": job.state.value},
            )

    async def record_build(self, manifest: BuildManifest, apk_path: Path) -> bool:
        """Store a finished build's manifest, only while its job is still running.

        Returns:
            False if the job was cancelled (or otherwise ended) first; nothing is stored
            and the caller must discard the published files.
        """
        async with self._write_lock:
            cursor = await self._conn.execute(
                "UPDATE builds SET package_id = ?, apk_path = ?, apk_sha256 = ?, "
                "manifest_json = ? WHERE id = ? "
                "AND EXISTS (SELECT 1 FROM jobs WHERE jobs.id = builds.job_id "
                "AND jobs.state = 'running')",
                (
                    manifest.package_id,
                    str(apk_path),
                    manifest.apk_sha256,
                    manifest.model_dump_json(),
                    manifest.build_id,
                ),
            )
            await self._conn.commit()
            return cursor.rowcount == 1

    async def fail_unresumable(self, callers: Collection[str]) -> int:
        """End jobs a previous process cannot resume; return how many.

        Running jobs lost their build. A queued job is failed unless it has a stored request,
        a build row, kind `build` and an owner in `callers`: owners that no longer hold a
        token (and `~unowned`, from before ownership existed) must not get builds run for
        them, and anything `queued_builds` would skip must not stay queued forever.
        """
        marks = ", ".join("?" for _ in callers)
        # Only "?" placeholders are formatted in; every value is bound.
        sql = (
            "UPDATE jobs SET state = 'failed', finished_at = ?, "  # noqa: S608
            "error_code = 'job_interrupted', "
            "error_message = 'the farm restarted before this job finished; submit it again' "
            "WHERE state = 'running' OR (state = 'queued' AND ("
            "payload_json IS NULL OR kind != ? "
            "OR NOT EXISTS (SELECT 1 FROM builds WHERE builds.job_id = jobs.id) "
            f"OR owner NOT IN ({marks})))"
        )
        async with self._write_lock:
            cursor = await self._conn.execute(
                sql, (_utc_text(self._clock.now()), BUILD_KIND, *callers)
            )
            await self._conn.commit()
            return cursor.rowcount

    async def queued_builds(self) -> list[QueuedBuild]:
        """Queued jobs with a stored request and a real owner, oldest first."""
        async with (
            self._write_lock,
            self._conn.execute(
                "SELECT jobs.id, builds.id, jobs.owner, jobs.payload_json FROM jobs "
                "JOIN builds ON builds.job_id = jobs.id "
                "WHERE jobs.state = 'queued' AND jobs.payload_json IS NOT NULL "
                "AND jobs.kind = ? ORDER BY jobs.created_at, jobs.rowid",
                (BUILD_KIND,),
            ) as cursor,
        ):
            rows = await cursor.fetchall()
        return [QueuedBuild(JobId(r[0]), BuildId(r[1]), r[2], r[3]) for r in rows]

    async def get_job(self, job_id: JobId, caller: str) -> JobRecord:
        """Return the job if `caller` owns it; raises `JobNotFoundError` otherwise."""
        async with self._write_lock:
            return await self._fetch_job(job_id, caller)

    async def _fetch_job(self, job_id: JobId, caller: str) -> JobRecord:
        async with self._conn.execute(
            "SELECT id, kind, state, created_at, started_at, finished_at, error_code, "
            "error_message, owner, payload_json FROM jobs WHERE id = ? AND owner = ?",
            (job_id, caller),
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
            owner=row[8],
            payload_json=row[9],
        )

    async def get_build(self, build_id: BuildId, caller: str) -> BuildRecord:
        """Return the build if `caller` owns its job; raises `BuildNotFoundError` otherwise.

        Takes the write lock too: on a shared connection an unlocked read would see another
        task's uncommitted half of a submission.
        """
        async with (
            self._write_lock,
            self._conn.execute(
                "SELECT builds.id, builds.job_id, builds.framework, builds.commit_sha, "
                "builds.created_at, builds.manifest_json, builds.apk_path FROM builds "
                "JOIN jobs ON jobs.id = builds.job_id "
                "WHERE builds.id = ? AND jobs.owner = ?",
                (build_id, caller),
            ) as cursor,
        ):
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
