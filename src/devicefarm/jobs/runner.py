"""Bounded worker pool that executes queued build jobs.

Job state and the request parameters of queued jobs live in SQLite (`JobStore`), so a
restart re-queues what had not started and fails what was running. Cancelling a running
job cancels its build task, and the container runner removes the container on
cancellation before the task ends.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, ClassVar, Final

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from devicefarm.build.store import BuildStore
from devicefarm.config import RepoPath
from devicefarm.contracts.errors import BuildTimeout, ConfigInvalid, DeviceFarmError
from devicefarm.contracts.ids import BuildId, JobId
from devicefarm.contracts.models import BuildOutput, BuildRequest, CommitSha
from devicefarm.contracts.protocols import BuildProvider
from devicefarm.contracts.states import Framework, JobState
from devicefarm.diagnostics.redaction import redact
from devicefarm.jobs.store import BuildSubmission, JobStore, QueuedBuild
from devicefarm.security.auth import CALLER_NAME

logger = logging.getLogger(__name__)

MAX_BUILD_TIMEOUT_SECONDS: Final = 3600
# Shared by the API request and the stored copy of it, so a replayed row is held to the same
# limits as a fresh request.
TimeoutSeconds = Annotated[int, Field(gt=0, le=MAX_BUILD_TIMEOUT_SECONDS)]
WorktreeText = Annotated[str, Field(min_length=1, max_length=4096)]
ProjectFile = Annotated[RepoPath, Field(max_length=512)]
TargetFramework = Annotated[str, Field(pattern=r"^[A-Za-z0-9.\-]{1,64}$")]

_INTERNAL_ERROR: Final = "internal_error"
_INTERRUPTED: Final = "job_interrupted"


class JobQueueFullError(DeviceFarmError):
    """Too many jobs are waiting; the caller can retry later."""

    code: ClassVar[str] = "job_queue_full"


class RunnerAlreadyRunningError(DeviceFarmError):
    """`running()` was entered while another `running()` block of the same runner is active."""

    code: ClassVar[str] = "runner_already_running"


class CallerJobLimitError(DeviceFarmError):
    """The caller already has its share of queued and running jobs."""

    code: ClassVar[str] = "caller_job_limit"


# Detail keys that carry host paths; an error with any of them is stored without its text.
_PATH_KEYS: Final = frozenset({"path", "resolved", "root", "output_dir", "worktree"})
_PATH_ERROR_MESSAGE: Final = "the build was rejected because of a path or configuration problem"


def _remove_build_dir(directory: Path) -> None:
    # The store makes published builds read-only; the directory must be writable to unlink.
    directory.chmod(0o700)
    shutil.rmtree(directory)


@dataclass(frozen=True, slots=True)
class RunnerSettings:
    """`workers` bounds concurrent builds, `max_queued` bounds the jobs waiting for one.

    `known_callers` are the names that hold a token now; after a restart, queued jobs of any
    other owner are failed instead of re-queued. Re-queued jobs are not held to `max_queued`.

    Each build writes to `<output_root>/<build_id>`; the ID factories must not repeat
    (the store refuses a repeated build ID, but the job is then lost to the caller).
    """

    workers: int
    max_queued: int
    max_active_per_caller: int
    output_root: Path
    known_callers: frozenset[str]
    new_job_id: Callable[[], JobId]
    new_build_id: Callable[[], BuildId]

    def __post_init__(self) -> None:
        for name in self.known_callers:
            if CALLER_NAME.fullmatch(name) is None:
                raise ConfigInvalid(
                    f"known caller {name!r} is not a valid caller name; use the names "
                    "from the API token configuration",
                    {"caller": name},
                )
        if min(self.workers, self.max_queued, self.max_active_per_caller) < 1:
            raise ConfigInvalid(
                "workers, max_queued and max_active_per_caller must be at least 1, got "
                f"{self.workers}, {self.max_queued} and {self.max_active_per_caller}"
            )


@dataclass(frozen=True, slots=True)
class BuildJobRequest:
    """Caller-chosen inputs of a build; IDs are assigned by the runner."""

    framework: Framework
    commit_sha: str
    worktree: Path
    timeout_seconds: int
    project_file: str | None = None
    target_framework: str | None = None


class _StoredRequest(BaseModel):
    """`BuildJobRequest` as persisted in `jobs.payload_json`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    framework: Framework
    commit_sha: CommitSha
    worktree: WorktreeText
    timeout_seconds: TimeoutSeconds
    project_file: ProjectFile | None
    target_framework: TargetFramework | None

    @classmethod
    def of(cls, request: BuildJobRequest) -> _StoredRequest:
        return cls(
            framework=request.framework,
            commit_sha=request.commit_sha,
            worktree=str(request.worktree),
            timeout_seconds=request.timeout_seconds,
            project_file=request.project_file,
            target_framework=request.target_framework,
        )

    def to_request(self) -> BuildJobRequest:
        return BuildJobRequest(
            framework=self.framework,
            commit_sha=self.commit_sha,
            worktree=Path(self.worktree),
            timeout_seconds=self.timeout_seconds,
            project_file=self.project_file,
            target_framework=self.target_framework,
        )


def _stored_json(request: BuildJobRequest) -> str:
    try:
        return _StoredRequest.of(request).model_dump_json()
    except ValidationError as err:
        fields = ", ".join(str(error["loc"][0]) for error in err.errors(include_input=False))
        raise ConfigInvalid(
            f"build request is outside the allowed limits ({fields}); correct it and resubmit",
            {"fields": fields},
        ) from err


class JobRunner:
    """Accepts build jobs and runs them on a fixed number of workers."""

    def __init__(
        self,
        store: JobStore,
        build_store: BuildStore,
        providers: Mapping[Framework, BuildProvider],
        settings: RunnerSettings,
    ) -> None:
        self._store = store
        self._build_store = build_store
        self._providers = providers
        self._settings = settings
        self._queue: asyncio.Queue[JobId] = asyncio.Queue()
        self._reserved = 0
        self._requests: dict[JobId, tuple[BuildId, BuildJobRequest, str]] = {}
        self._owners: dict[JobId, str] = {}
        self._reserved_by: dict[str, int] = {}
        self._running: dict[JobId, asyncio.Task[None]] = {}
        self._serving = False

    @property
    def queued(self) -> int:
        """Jobs accepted but not yet picked up by a worker."""
        return self._queue.qsize() + self._reserved

    async def submit_build(self, request: BuildJobRequest, caller: str) -> tuple[JobId, BuildId]:
        """Persist a queued build job and hand it to the workers.

        Raises:
            ConfigInvalid: No provider is installed for `request.framework`.
            JobQueueFullError: `max_queued` jobs are already waiting.
            CallerJobLimitError: `caller` has `max_active_per_caller` jobs queued or running.
            BuildIdTakenError: The generated build ID exists.
        """
        if request.framework not in self._providers:
            raise ConfigInvalid(
                f"no build provider for framework {request.framework}; "
                "enable its plugin or choose another framework",
                {"framework": request.framework.value},
            )
        if self.queued >= self._settings.max_queued:
            raise JobQueueFullError(
                f"{self.queued} jobs are already queued; retry when some have started",
                {"max_queued": self._settings.max_queued},
            )
        if self._active_for(caller) >= self._settings.max_active_per_caller:
            raise CallerJobLimitError(
                f"{caller} already has {self._settings.max_active_per_caller} jobs queued or "
                "running; wait for one to finish or cancel it",
                {"max_active_per_caller": self._settings.max_active_per_caller},
            )
        # Reserved before the first await so concurrent submissions see each other.
        self._reserved += 1
        self._reserved_by[caller] = self._reserved_by.get(caller, 0) + 1
        try:
            payload = _stored_json(request)
            job_id, build_id = self._settings.new_job_id(), self._settings.new_build_id()
            await self._store.submit_build(
                BuildSubmission(
                    job_id,
                    build_id,
                    request.framework,
                    request.commit_sha,
                    request.worktree,
                    caller,
                    payload,
                )
            )
            self._enqueue(job_id, build_id, request, caller)
        finally:
            self._reserved -= 1
            self._reserved_by[caller] -= 1
        return job_id, build_id

    def _enqueue(
        self, job_id: JobId, build_id: BuildId, request: BuildJobRequest, caller: str
    ) -> None:
        if job_id in self._requests:
            return
        self._requests[job_id] = (build_id, request, caller)
        self._owners[job_id] = caller
        self._queue.put_nowait(job_id)

    def _active_for(self, caller: str) -> int:
        owned = sum(1 for owner in self._owners.values() if owner == caller)
        return owned + self._reserved_by.get(caller, 0)

    async def cancel(self, job_id: JobId, caller: str) -> None:
        """Cancel a queued or running job of `caller`; returns once its build task has ended.

        Raises:
            JobNotFoundError: No such job, or it belongs to another caller.
            JobAlreadyFinishedError: The job is already terminal.
        """
        await self._store.cancel(job_id, caller)
        self._owners.pop(job_id, None)
        task = self._running.get(job_id)
        if task is not None:
            task.cancel()
            await asyncio.wait({task})

    async def join(self) -> None:
        """Wait until every accepted job has finished."""
        await self._queue.join()

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        """Run the workers for the duration of the block.

        Jobs a previous process left running are failed and its queued jobs are put back
        in the queue first. On exit the workers are cancelled, which cancels their builds.

        Raises:
            RunnerAlreadyRunningError: Another `running()` block is active; a second one would
                restart the queue under live jobs. Entering again after the first block has
                exited is fine.
        """
        if self._serving:
            raise RunnerAlreadyRunningError(
                "the job runner is already running; use the existing running() block "
                "instead of entering a second one"
            )
        self._serving = True
        try:
            async with self._serve():
                yield
        finally:
            self._serving = False

    @asynccontextmanager
    async def _serve(self) -> AsyncIterator[None]:
        await self._store.fail_unresumable(self._settings.known_callers)
        for queued in await self._store.queued_builds():
            await self._requeue(queued)
        workers: deque[asyncio.Task[None]] = deque()
        async with asyncio.TaskGroup() as group:
            try:
                for _ in range(self._settings.workers):
                    workers.append(group.create_task(self._work()))
                yield
            finally:
                for worker in workers:
                    worker.cancel()

    async def _requeue(self, queued: QueuedBuild) -> None:
        if queued.job_id in self._requests:
            # Submitted in this process (or by an earlier `running()`): already in the queue.
            return
        try:
            request = _StoredRequest.model_validate_json(queued.payload_json).to_request()
        except ValidationError as err:
            # No traceback, input or field names: stored text has host paths and unknown keys.
            logger.error(  # noqa: TRY400
                "stored build request is unreadable",
                extra={
                    "job_id": queued.job_id,
                    "error_count": err.error_count(),
                    "error_types": sorted({e["type"] for e in err.errors(include_input=False)}),
                },
            )
            await self._fail_requeue(queued, "the stored request could not be read")
            return
        if request.framework not in self._providers:
            await self._fail_requeue(queued, f"no build provider for {request.framework} now")
            return
        if self._active_for(queued.owner) >= self._settings.max_active_per_caller:
            await self._fail_requeue(queued, "the caller's job limit was lowered")
            return
        self._enqueue(queued.job_id, queued.build_id, request, queued.owner)

    async def _fail_requeue(self, queued: QueuedBuild, reason: str) -> None:
        if await self._store.claim(queued.job_id):
            await self._store.finish(
                queued.job_id, JobState.FAILED, _INTERRUPTED, f"{reason}; submit it again"
            )

    async def _work(self) -> None:
        while True:
            job_id = await self._queue.get()
            try:
                await self._run(job_id)
            finally:
                self._queue.task_done()

    async def _run(self, job_id: JobId) -> None:
        build_id, request, owner = self._requests.pop(job_id)
        if not await self._store.claim(job_id):
            return
        # A bare task, not a TaskGroup child: a failing build must not cancel its siblings,
        # and `cancel` needs a handle to stop exactly this build. It is always awaited below.
        task = asyncio.create_task(self._build(build_id, request))
        self._running[job_id] = task
        try:
            # A cancel that landed between the claim and the registration above found no
            # task to stop, so look once more.
            if (await self._store.get_job(job_id, owner)).state is JobState.CANCELLED:
                task.cancel()
            await asyncio.wait({task})
        except asyncio.CancelledError:
            task.cancel()
            await asyncio.wait({task})
            await self._store.finish(
                job_id, JobState.FAILED, _INTERRUPTED, "the farm shut down; submit it again"
            )
            raise
        finally:
            del self._running[job_id]
            self._owners.pop(job_id, None)
        await self._settle(job_id, task)

    async def _build(self, build_id: BuildId, request: BuildJobRequest) -> None:
        output_dir = self._settings.output_root / build_id
        await asyncio.to_thread(output_dir.mkdir, mode=0o700)
        output = await self._providers[request.framework].build(
            BuildRequest(
                build_id=build_id,
                commit_sha=request.commit_sha,
                worktree=request.worktree,
                output_dir=output_dir,
                timeout_seconds=request.timeout_seconds,
                project_file=request.project_file,
                target_framework=request.target_framework,
            )
        )
        published = await self._publish(output)
        recorded = False
        try:
            recorded = await self._store.record_build(published.manifest, published.apk_path)
        finally:
            # Not recorded means the job was cancelled first (or recording failed): leave no
            # stored build behind for a job that did not succeed.
            if not recorded:
                await asyncio.to_thread(_remove_build_dir, published.apk_path.parent)

    async def _publish(self, output: BuildOutput) -> BuildOutput:
        publishing = asyncio.ensure_future(self._build_store.publish(output))
        try:
            return await asyncio.shield(publishing)
        except asyncio.CancelledError:
            # The copy runs in a thread that cannot be cancelled; wait for it so what it
            # stored can be removed.
            (stored,) = await asyncio.gather(publishing, return_exceptions=True)
            if isinstance(stored, BuildOutput):
                await asyncio.to_thread(_remove_build_dir, stored.apk_path.parent)
            raise

    @staticmethod
    def _stored_text(error: DeviceFarmError) -> str:
        """Message safe to persist and return to callers: no host paths, no secrets."""
        if isinstance(error, ConfigInvalid) or _PATH_KEYS & error.details.keys():
            logger.warning(
                "build rejected: %s", error.message, extra={"details": dict(error.details)}
            )
            return _PATH_ERROR_MESSAGE
        return redact(error.message)

    async def _settle(self, job_id: JobId, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is None:
            await self._store.finish(job_id, JobState.SUCCEEDED)
        elif isinstance(error, BuildTimeout):
            await self._store.finish(
                job_id, JobState.TIMED_OUT, error.code, self._stored_text(error)
            )
        elif isinstance(error, DeviceFarmError):
            await self._store.finish(job_id, JobState.FAILED, error.code, self._stored_text(error))
        else:
            # Build output and exception text are untrusted; keep them out of the row.
            logger.error(
                "build job crashed",
                extra={"job_id": job_id},
                exc_info=(type(error), error, error.__traceback__),
            )
            await self._store.finish(
                job_id,
                JobState.FAILED,
                _INTERNAL_ERROR,
                "the build crashed inside the farm; see the farm log",
            )
