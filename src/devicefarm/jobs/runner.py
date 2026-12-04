"""Bounded worker pool that executes queued build jobs.

Job state lives in SQLite (`JobStore`); the request parameters of a queued job live in
memory, so a restart fails what was left rather than resuming it. Cancelling a running
job cancels its build task, and the container runner removes the container on
cancellation before the task ends.
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar, Final

from devicefarm.build.store import BuildStore
from devicefarm.contracts.errors import BuildTimeout, ConfigInvalid, DeviceFarmError
from devicefarm.contracts.ids import BuildId, JobId
from devicefarm.contracts.models import BuildRequest
from devicefarm.contracts.protocols import BuildProvider
from devicefarm.contracts.states import Framework, JobState
from devicefarm.diagnostics.redaction import redact
from devicefarm.jobs.store import BuildSubmission, JobStore

logger = logging.getLogger(__name__)

_INTERNAL_ERROR: Final = "internal_error"
_INTERRUPTED: Final = "job_interrupted"


class JobQueueFullError(DeviceFarmError):
    """Too many jobs are waiting; the caller can retry later."""

    code: ClassVar[str] = "job_queue_full"


@dataclass(frozen=True, slots=True)
class RunnerSettings:
    """`workers` bounds concurrent builds, `max_queued` bounds the jobs waiting for one.

    Each build writes to `<output_root>/<build_id>`; the ID factories must not repeat
    (the store refuses a repeated build ID, but the job is then lost to the caller).
    """

    workers: int
    max_queued: int
    output_root: Path
    new_job_id: Callable[[], JobId]
    new_build_id: Callable[[], BuildId]

    def __post_init__(self) -> None:
        if self.workers < 1 or self.max_queued < 1:
            raise ConfigInvalid(
                f"workers and max_queued must be at least 1, got {self.workers} and "
                f"{self.max_queued}"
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
        self._requests: dict[JobId, tuple[BuildId, BuildJobRequest]] = {}
        self._running: dict[JobId, asyncio.Task[None]] = {}

    @property
    def queued(self) -> int:
        """Jobs accepted but not yet picked up by a worker."""
        return self._queue.qsize() + self._reserved

    async def submit_build(self, request: BuildJobRequest) -> tuple[JobId, BuildId]:
        """Persist a queued build job and hand it to the workers.

        Raises:
            ConfigInvalid: No provider is installed for `request.framework`.
            JobQueueFullError: `max_queued` jobs are already waiting.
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
        # Reserved before the first await so concurrent submissions see each other.
        self._reserved += 1
        try:
            job_id, build_id = self._settings.new_job_id(), self._settings.new_build_id()
            await self._store.submit_build(
                BuildSubmission(
                    job_id, build_id, request.framework, request.commit_sha, request.worktree
                )
            )
            self._requests[job_id] = (build_id, request)
            self._queue.put_nowait(job_id)
        finally:
            self._reserved -= 1
        return job_id, build_id

    async def cancel(self, job_id: JobId) -> None:
        """Cancel a queued or running job; returns once its build task has ended.

        Raises:
            JobNotFoundError: No such job.
            JobAlreadyFinishedError: The job is already terminal.
        """
        await self._store.cancel(job_id)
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

        Jobs a previous process left queued or running are failed first. On exit the
        workers are cancelled, which cancels their builds.
        """
        await self._store.fail_interrupted()
        workers: deque[asyncio.Task[None]] = deque()
        async with asyncio.TaskGroup() as group:
            try:
                for _ in range(self._settings.workers):
                    workers.append(group.create_task(self._work()))
                yield
            finally:
                for worker in workers:
                    worker.cancel()

    async def _work(self) -> None:
        while True:
            job_id = await self._queue.get()
            try:
                await self._run(job_id)
            finally:
                self._queue.task_done()

    async def _run(self, job_id: JobId) -> None:
        build_id, request = self._requests.pop(job_id)
        if not await self._store.claim(job_id):
            return
        task = asyncio.create_task(self._build(build_id, request))
        self._running[job_id] = task
        try:
            # A cancel that landed between the claim and the registration above found no
            # task to stop, so look once more.
            if (await self._store.get_job(job_id)).state is JobState.CANCELLED:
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
        published = await self._build_store.publish(output)
        await self._store.record_build(published.manifest, published.apk_path)

    async def _settle(self, job_id: JobId, task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        error = task.exception()
        if error is None:
            await self._store.finish(job_id, JobState.SUCCEEDED)
        elif isinstance(error, BuildTimeout):
            await self._store.finish(job_id, JobState.TIMED_OUT, error.code, redact(error.message))
        elif isinstance(error, DeviceFarmError):
            await self._store.finish(job_id, JobState.FAILED, error.code, redact(error.message))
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
