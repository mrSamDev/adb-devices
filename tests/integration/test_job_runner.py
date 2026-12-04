from __future__ import annotations

import asyncio
import itertools
import os
from collections.abc import AsyncIterator, Callable, Mapping
from pathlib import Path

import aiosqlite
import pytest

from devicefarm.build.providers import create_android_native
from devicefarm.build.store import BuildStore
from devicefarm.contracts.errors import BuildFailed, BuildTimeout, ConfigInvalid, DeviceFarmError
from devicefarm.contracts.ids import BuildId, JobId
from devicefarm.contracts.models import BuildOutput, BuildRequest
from devicefarm.contracts.protocols import BuildProvider
from devicefarm.contracts.states import Framework, JobState
from devicefarm.db.connection import migrate, open_database
from devicefarm.jobs.runner import (
    BuildJobRequest,
    JobQueueFullError,
    JobRunner,
    RunnerSettings,
)
from devicefarm.jobs.store import BuildIdTakenError, JobStore
from devicefarm.testing.fakes import FakeBuildProvider, FakeClock
from tests.integration.test_build_providers import settings_for

pytestmark = pytest.mark.integration

SHA = "c" * 40
APK = b"PK-fake"


class GatedProvider:
    """Builds nothing; blocks until `release` is set so tests control job overlap."""

    framework = Framework.PREBUILT

    def __init__(self) -> None:
        self.release = asyncio.Event()
        self.started: asyncio.Queue[BuildId] = asyncio.Queue()
        self.active = 0
        self.peak = 0

    async def build(self, request: BuildRequest) -> BuildOutput:
        self.started.put_nowait(request.build_id)
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            await self.release.wait()
        finally:
            self.active -= 1
        raise BuildFailed("gate opened", {"build_id": request.build_id})


class BrokenProvider:
    framework = Framework.PREBUILT

    async def build(self, request: BuildRequest) -> BuildOutput:
        raise RuntimeError(f"boom {request.build_id}")


def fake_provider(failure: DeviceFarmError | None = None) -> FakeBuildProvider:
    return FakeBuildProvider(Framework.PREBUILT, "org.example.app", APK, {"aapt2": "9"}, failure)


def job_request(tmp_path: Path, framework: Framework = Framework.PREBUILT) -> BuildJobRequest:
    worktree = tmp_path / "worktrees" / "repo"
    worktree.mkdir(parents=True, exist_ok=True)
    return BuildJobRequest(
        framework=framework,
        commit_sha=SHA,
        worktree=worktree,
        timeout_seconds=30,
        project_file="app.apk",
    )


@pytest.fixture
async def conn(tmp_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    connection = await open_database(tmp_path / "farm.db")
    await migrate(connection)
    yield connection
    await connection.close()


type Factory = Callable[..., JobRunner]


@pytest.fixture
def store(conn: aiosqlite.Connection, clock: FakeClock) -> JobStore:
    return JobStore(conn, clock)


@pytest.fixture
def make_runner(store: JobStore, tmp_path: Path) -> Factory:
    for name in ("outputs", "published", "worktrees"):
        (tmp_path / name).mkdir(exist_ok=True)
        (tmp_path / name).chmod(0o700)

    def make(
        providers: Mapping[Framework, BuildProvider] | None = None,
        workers: int = 1,
        max_queued: int = 4,
        build_ids: Callable[[], BuildId] | None = None,
    ) -> JobRunner:
        job_counter = itertools.count(1)
        build_counter = itertools.count(1)
        return JobRunner(
            store,
            BuildStore(tmp_path / "published" / "store", os.geteuid()),
            providers or {Framework.PREBUILT: fake_provider()},
            RunnerSettings(
                workers=workers,
                max_queued=max_queued,
                output_root=tmp_path / "outputs",
                new_job_id=lambda: JobId(f"job-{next(job_counter)}"),
                new_build_id=build_ids or (lambda: BuildId(f"build-{next(build_counter)}")),
            ),
        )

    return make


async def test_successful_build_is_published_and_recorded(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    runner = make_runner()
    async with runner.running():
        job_id, build_id = await runner.submit_build(job_request(tmp_path))
        await runner.join()
    assert (await store.get_job(job_id)).state is JobState.SUCCEEDED
    build = await store.get_build(build_id)
    assert build.manifest is not None
    assert build.manifest.commit_sha == SHA
    assert build.apk_path == tmp_path / "published" / "store" / build_id / "app.apk"
    assert build.apk_path.read_bytes() == APK


@pytest.mark.parametrize(
    ("failure", "outcome"),
    [
        (BuildFailed("gradle failed"), (JobState.FAILED, "build_failed")),
        (BuildTimeout("too slow"), (JobState.TIMED_OUT, "build_timeout")),
        (ConfigInvalid("bad path"), (JobState.FAILED, "config_invalid")),
    ],
)
async def test_provider_errors_map_to_job_states(
    make_runner: Factory,
    store: JobStore,
    tmp_path: Path,
    failure: DeviceFarmError,
    outcome: tuple[JobState, str],
) -> None:
    runner = make_runner({Framework.PREBUILT: fake_provider(failure)})
    async with runner.running():
        job_id, _ = await runner.submit_build(job_request(tmp_path))
        await runner.join()
    job = await store.get_job(job_id)
    assert (job.state, job.error_code) == outcome


async def test_error_message_is_redacted_before_it_is_stored(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    failure = BuildFailed("gradle said password=hunter2hunter2 and died")
    runner = make_runner({Framework.PREBUILT: fake_provider(failure)})
    async with runner.running():
        job_id, _ = await runner.submit_build(job_request(tmp_path))
        await runner.join()
    job = await store.get_job(job_id)
    assert job.error_message is not None
    assert "hunter2hunter2" not in job.error_message
    assert "gradle said" in job.error_message


async def test_unexpected_error_fails_the_job_and_the_worker_survives(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    runner = make_runner({Framework.PREBUILT: BrokenProvider()})
    async with runner.running():
        first, _ = await runner.submit_build(job_request(tmp_path))
        second, _ = await runner.submit_build(job_request(tmp_path))
        await runner.join()
    for job_id in (first, second):
        job = await store.get_job(job_id)
        assert (job.state, job.error_code) == (JobState.FAILED, "internal_error")
        assert job.error_message is not None
        assert "boom" not in job.error_message


async def test_unknown_framework_is_refused_before_anything_is_stored(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    runner = make_runner()
    with pytest.raises(ConfigInvalid, match="flutter"):
        await runner.submit_build(job_request(tmp_path, Framework.FLUTTER))
    with pytest.raises(Exception, match="no job"):
        await store.get_job(JobId("job-1"))


async def test_workers_are_bounded(make_runner: Factory, tmp_path: Path) -> None:
    gate = GatedProvider()
    runner = make_runner({Framework.PREBUILT: gate}, workers=2, max_queued=10)
    async with runner.running():
        for _ in range(5):
            await runner.submit_build(job_request(tmp_path))
        await gate.started.get()
        await gate.started.get()
        assert gate.active == 2
        gate.release.set()
        await runner.join()
    assert gate.peak == 2
    assert gate.started.qsize() == 3


async def test_queue_is_bounded_and_refusal_stores_nothing(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    runner = make_runner(max_queued=2)
    await runner.submit_build(job_request(tmp_path))
    await runner.submit_build(job_request(tmp_path))
    with pytest.raises(JobQueueFullError) as err:
        await runner.submit_build(job_request(tmp_path))
    assert err.value.details["max_queued"] == 2
    with pytest.raises(Exception, match="no job"):
        await store.get_job(JobId("job-3"))


async def test_concurrent_submissions_never_exceed_the_queue(
    make_runner: Factory, tmp_path: Path
) -> None:
    runner = make_runner(max_queued=3)
    outcomes = await asyncio.gather(
        *(runner.submit_build(job_request(tmp_path)) for _ in range(20)),
        return_exceptions=True,
    )
    accepted = [o for o in outcomes if isinstance(o, tuple)]
    refused = [o for o in outcomes if isinstance(o, JobQueueFullError)]
    assert len(accepted) == 3
    assert len(refused) == 17


async def test_reused_build_id_is_refused_and_frees_its_queue_slot(
    make_runner: Factory, tmp_path: Path
) -> None:
    runner = make_runner(max_queued=2, build_ids=lambda: BuildId("same"))
    await runner.submit_build(job_request(tmp_path))
    with pytest.raises(BuildIdTakenError):
        await runner.submit_build(job_request(tmp_path))
    assert runner.queued == 1


async def test_cancelling_a_queued_job_means_it_never_runs(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    gate = GatedProvider()
    runner = make_runner({Framework.PREBUILT: gate})
    async with runner.running():
        first, _ = await runner.submit_build(job_request(tmp_path))
        second, _ = await runner.submit_build(job_request(tmp_path))
        await gate.started.get()
        await runner.cancel(second)
        gate.release.set()
        await runner.join()
    assert (await store.get_job(second)).state is JobState.CANCELLED
    assert (await store.get_job(first)).state is JobState.FAILED
    assert gate.started.empty()


async def test_cancelling_a_running_job_cancels_its_build_and_frees_the_worker(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    gate = GatedProvider()
    runner = make_runner({Framework.PREBUILT: gate})
    async with runner.running():
        first, _ = await runner.submit_build(job_request(tmp_path))
        second, _ = await runner.submit_build(job_request(tmp_path))
        await gate.started.get()
        await runner.cancel(first)
        assert gate.active == 0
        await gate.started.get()
        await runner.cancel(second)
        await runner.join()
    assert (await store.get_job(first)).state is JobState.CANCELLED
    assert (await store.get_job(second)).state is JobState.CANCELLED
    assert (await store.get_job(first)).error_code is None


async def test_cancel_during_container_build_removes_the_container_and_frees_the_job(
    make_runner: Factory,
    store: JobStore,
    tmp_path: Path,
    fake_docker: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fake docker executable, not a real daemon: proves we cancel and `rm -f` by name.
    started = tmp_path / "started"
    os.mkfifo(started)
    monkeypatch.setenv("FAKE_DOCKER_MODE", "hang")
    monkeypatch.setenv("FAKE_DOCKER_STARTED", str(started))
    native = create_android_native(settings_for(tmp_path, str(fake_docker)))
    runner = make_runner(
        {Framework.ANDROID_NATIVE: native, Framework.PREBUILT: fake_provider()}, max_queued=4
    )
    async with runner.running():
        first, _ = await runner.submit_build(job_request(tmp_path, Framework.ANDROID_NATIVE))
        assert await asyncio.to_thread(started.read_text) == "up"
        assert sorted(p.name for p in (tmp_path / "containers").iterdir()) == [
            "devicefarm-build-build-1"
        ]
        await runner.cancel(first)
        assert list((tmp_path / "containers").iterdir()) == []
        second, _ = await runner.submit_build(job_request(tmp_path))
        await runner.join()
    assert (await store.get_job(first)).state is JobState.CANCELLED
    assert (await store.get_job(second)).state is JobState.SUCCEEDED


async def test_shutdown_during_a_build_ends_the_job_as_interrupted(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    gate = GatedProvider()
    runner = make_runner({Framework.PREBUILT: gate})
    async with runner.running():
        job_id, _ = await runner.submit_build(job_request(tmp_path))
        await gate.started.get()
    job = await store.get_job(job_id)
    assert (job.state, job.error_code) == (JobState.FAILED, "job_interrupted")
    assert gate.active == 0


async def test_jobs_left_over_from_a_previous_run_are_failed_on_start(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    first = make_runner()
    job_id, _ = await first.submit_build(job_request(tmp_path))
    async with make_runner().running():
        pass
    job = await store.get_job(job_id)
    assert (job.state, job.error_code) == (JobState.FAILED, "job_interrupted")
