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
from devicefarm.contracts.models import BuildManifest, BuildOutput, BuildRequest
from devicefarm.contracts.protocols import BuildProvider
from devicefarm.contracts.states import Framework, JobState
from devicefarm.db.connection import migrate, open_database
from devicefarm.jobs.runner import (
    BuildJobRequest,
    CallerJobLimitError,
    JobQueueFullError,
    JobRunner,
    RunnerAlreadyRunningError,
    RunnerSettings,
)
from devicefarm.jobs.store import BuildIdTakenError, JobNotFoundError, JobStore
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
        *,
        workers: int = 1,
        max_queued: int = 4,
        per_caller: int = 100,
        callers: frozenset[str] = frozenset({"alice", "bob"}),
        build_ids: Callable[[], BuildId] | None = None,
        job_store: JobStore | None = None,
        build_store: BuildStore | None = None,
    ) -> JobRunner:
        job_counter = itertools.count(1)
        build_counter = itertools.count(1)
        return JobRunner(
            job_store or store,
            build_store or BuildStore(tmp_path / "published" / "store", os.geteuid()),
            providers or {Framework.PREBUILT: fake_provider()},
            RunnerSettings(
                workers=workers,
                max_queued=max_queued,
                max_active_per_caller=per_caller,
                known_callers=callers,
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
        job_id, build_id = await runner.submit_build(job_request(tmp_path), "alice")
        await runner.join()
    assert (await store.get_job(job_id, "alice")).state is JobState.SUCCEEDED
    build = await store.get_build(build_id, "alice")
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
        job_id, _ = await runner.submit_build(job_request(tmp_path), "alice")
        await runner.join()
    job = await store.get_job(job_id, "alice")
    assert (job.state, job.error_code) == outcome


async def test_error_message_is_redacted_before_it_is_stored(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    failure = BuildFailed("gradle said password=hunter2hunter2 and died")
    runner = make_runner({Framework.PREBUILT: fake_provider(failure)})
    async with runner.running():
        job_id, _ = await runner.submit_build(job_request(tmp_path), "alice")
        await runner.join()
    job = await store.get_job(job_id, "alice")
    assert job.error_message is not None
    assert "hunter2hunter2" not in job.error_message
    assert "gradle said" in job.error_message


async def test_unexpected_error_fails_the_job_and_the_worker_survives(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    runner = make_runner({Framework.PREBUILT: BrokenProvider()})
    async with runner.running():
        first, _ = await runner.submit_build(job_request(tmp_path), "alice")
        second, _ = await runner.submit_build(job_request(tmp_path), "alice")
        await runner.join()
    for job_id in (first, second):
        job = await store.get_job(job_id, "alice")
        assert (job.state, job.error_code) == (JobState.FAILED, "internal_error")
        assert job.error_message is not None
        assert "boom" not in job.error_message


async def test_unknown_framework_is_refused_before_anything_is_stored(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    runner = make_runner()
    with pytest.raises(ConfigInvalid, match="flutter"):
        await runner.submit_build(job_request(tmp_path, Framework.FLUTTER), "alice")
    with pytest.raises(Exception, match="no job"):
        await store.get_job(JobId("job-1"), "alice")


async def test_workers_are_bounded(make_runner: Factory, tmp_path: Path) -> None:
    gate = GatedProvider()
    runner = make_runner({Framework.PREBUILT: gate}, workers=2, max_queued=10)
    async with runner.running():
        for _ in range(5):
            await runner.submit_build(job_request(tmp_path), "alice")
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
    await runner.submit_build(job_request(tmp_path), "alice")
    await runner.submit_build(job_request(tmp_path), "alice")
    with pytest.raises(JobQueueFullError) as err:
        await runner.submit_build(job_request(tmp_path), "alice")
    assert err.value.details["max_queued"] == 2
    with pytest.raises(Exception, match="no job"):
        await store.get_job(JobId("job-3"), "alice")


async def test_concurrent_submissions_never_exceed_the_queue(
    make_runner: Factory, tmp_path: Path
) -> None:
    runner = make_runner(max_queued=3)
    outcomes = await asyncio.gather(
        *(runner.submit_build(job_request(tmp_path), "alice") for _ in range(20)),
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
    await runner.submit_build(job_request(tmp_path), "alice")
    with pytest.raises(BuildIdTakenError):
        await runner.submit_build(job_request(tmp_path), "alice")
    assert runner.queued == 1


async def test_cancelling_a_queued_job_means_it_never_runs(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    gate = GatedProvider()
    runner = make_runner({Framework.PREBUILT: gate})
    async with runner.running():
        first, _ = await runner.submit_build(job_request(tmp_path), "alice")
        second, _ = await runner.submit_build(job_request(tmp_path), "alice")
        await gate.started.get()
        await runner.cancel(second, "alice")
        gate.release.set()
        await runner.join()
    assert (await store.get_job(second, "alice")).state is JobState.CANCELLED
    assert (await store.get_job(first, "alice")).state is JobState.FAILED
    assert gate.started.empty()


async def test_cancelling_a_running_job_cancels_its_build_and_frees_the_worker(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    gate = GatedProvider()
    runner = make_runner({Framework.PREBUILT: gate})
    async with runner.running():
        first, _ = await runner.submit_build(job_request(tmp_path), "alice")
        second, _ = await runner.submit_build(job_request(tmp_path), "alice")
        await gate.started.get()
        await runner.cancel(first, "alice")
        assert gate.active == 0
        await gate.started.get()
        await runner.cancel(second, "alice")
        await runner.join()
    assert (await store.get_job(first, "alice")).state is JobState.CANCELLED
    assert (await store.get_job(second, "alice")).state is JobState.CANCELLED
    assert (await store.get_job(first, "alice")).error_code is None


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
        first, _ = await runner.submit_build(
            job_request(tmp_path, Framework.ANDROID_NATIVE), "alice"
        )
        assert await asyncio.to_thread(started.read_text) == "up"
        assert sorted(p.name for p in (tmp_path / "containers").iterdir()) == [
            "devicefarm-build-build-1"
        ]
        await runner.cancel(first, "alice")
        assert list((tmp_path / "containers").iterdir()) == []
        second, _ = await runner.submit_build(job_request(tmp_path), "alice")
        await runner.join()
    assert (await store.get_job(first, "alice")).state is JobState.CANCELLED
    assert (await store.get_job(second, "alice")).state is JobState.SUCCEEDED


async def test_shutdown_during_a_build_ends_the_job_as_interrupted(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    gate = GatedProvider()
    runner = make_runner({Framework.PREBUILT: gate})
    async with runner.running():
        job_id, _ = await runner.submit_build(job_request(tmp_path), "alice")
        await gate.started.get()
    job = await store.get_job(job_id, "alice")
    assert (job.state, job.error_code) == (JobState.FAILED, "job_interrupted")
    assert gate.active == 0


async def test_queued_job_from_a_previous_run_is_requeued_and_built_for_its_owner(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    job_id, build_id = await make_runner().submit_build(job_request(tmp_path), "alice")
    second = make_runner()
    async with second.running():
        await second.join()
    job = await store.get_job(job_id, "alice")
    assert job.state is JobState.SUCCEEDED
    assert (await store.get_build(build_id, "alice")).manifest is not None
    assert second._active_for("alice") == 0


async def test_requeued_job_counts_against_its_owners_limit(
    make_runner: Factory, tmp_path: Path
) -> None:
    await make_runner().submit_build(job_request(tmp_path), "alice")
    gate = GatedProvider()
    second = make_runner({Framework.PREBUILT: gate}, per_caller=1)
    async with second.running():
        with pytest.raises(CallerJobLimitError):
            await second.submit_build(job_request(tmp_path), "alice")
        gate.release.set()


async def test_job_running_when_the_farm_died_is_failed_on_start(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    job_id, _ = await make_runner().submit_build(job_request(tmp_path), "alice")
    assert await store.claim(job_id)
    async with make_runner().running():
        pass
    job = await store.get_job(job_id, "alice")
    assert (job.state, job.error_code) == (JobState.FAILED, "job_interrupted")


async def test_legacy_unowned_and_unreadable_jobs_are_failed_not_run(
    make_runner: Factory, store: JobStore, conn: aiosqlite.Connection, tmp_path: Path
) -> None:
    first = make_runner()
    legacy, _ = await first.submit_build(job_request(tmp_path), "alice")
    await conn.execute("UPDATE jobs SET owner = '~unowned' WHERE id = ?", (legacy,))
    broken, _ = await first.submit_build(job_request(tmp_path), "alice")
    await conn.execute(
        "UPDATE jobs SET payload_json = '{\"framework\": 7}' WHERE id = ?", (broken,)
    )
    await conn.commit()
    runner = make_runner()
    async with runner.running():
        await runner.join()
    assert (await store.get_job(broken, "alice")).error_code == "job_interrupted"
    async with conn.execute("SELECT state, error_code FROM jobs WHERE id = ?", (legacy,)) as cur:
        assert await cur.fetchall() == [("failed", "job_interrupted")]
    assert not (tmp_path / "outputs" / "build-1").exists()
    assert not (tmp_path / "outputs" / "build-2").exists()


async def test_cancel_by_another_caller_leaves_the_job_running(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    gate = GatedProvider()
    runner = make_runner({Framework.PREBUILT: gate})
    async with runner.running():
        job_id, _ = await runner.submit_build(job_request(tmp_path), "alice")
        await gate.started.get()
        with pytest.raises(JobNotFoundError):
            await runner.cancel(job_id, "bob")
        assert (await store.get_job(job_id, "alice")).state is JobState.RUNNING
        gate.release.set()


async def test_one_caller_cannot_use_the_whole_queue(make_runner: Factory, tmp_path: Path) -> None:
    runner = make_runner(max_queued=10, per_caller=2)
    first, _ = await runner.submit_build(job_request(tmp_path), "alice")
    await runner.submit_build(job_request(tmp_path), "alice")
    with pytest.raises(CallerJobLimitError) as err:
        await runner.submit_build(job_request(tmp_path), "alice")
    assert err.value.details["max_active_per_caller"] == 2
    await runner.submit_build(job_request(tmp_path), "bob")
    await runner.cancel(first, "alice")
    await runner.submit_build(job_request(tmp_path), "alice")


async def test_a_finished_job_stops_counting_against_its_caller(
    make_runner: Factory, tmp_path: Path
) -> None:
    runner = make_runner(per_caller=1)
    async with runner.running():
        for _ in range(3):
            await runner.submit_build(job_request(tmp_path), "alice")
            await runner.join()


async def test_concurrent_submissions_respect_the_caller_limit(
    make_runner: Factory, tmp_path: Path
) -> None:
    runner = make_runner(max_queued=30, per_caller=4)
    outcomes = await asyncio.gather(
        *(runner.submit_build(job_request(tmp_path), "alice") for _ in range(20)),
        return_exceptions=True,
    )
    assert sum(isinstance(o, tuple) for o in outcomes) == 4
    assert sum(isinstance(o, CallerJobLimitError) for o in outcomes) == 16


class CancelBeforeRecord(JobStore):
    """Lets a cancel win the state transition between publish and record."""

    async def record_build(self, manifest: BuildManifest, apk_path: Path) -> bool:
        await self.cancel(JobId("job-1"), "alice")
        return await super().record_build(manifest, apk_path)


async def test_cancel_between_publish_and_record_leaves_no_stored_build(
    make_runner: Factory,
    conn: aiosqlite.Connection,
    clock: FakeClock,
    store: JobStore,
    tmp_path: Path,
) -> None:
    runner = make_runner(job_store=CancelBeforeRecord(conn, clock))
    async with runner.running():
        await runner.submit_build(job_request(tmp_path), "alice")
        await runner.join()
    assert (await store.get_job(JobId("job-1"), "alice")).state is JobState.CANCELLED
    build = await store.get_build(BuildId("build-1"), "alice")
    assert (build.manifest, build.apk_path) == (None, None)
    assert not (tmp_path / "published" / "store" / "build-1").exists()


class GatedBuildStore:
    def __init__(self, inner: BuildStore) -> None:
        self.inner = inner
        self.entered = asyncio.Event()
        self.proceed = asyncio.Event()

    async def publish(self, output: BuildOutput) -> BuildOutput:
        self.entered.set()
        await self.proceed.wait()
        return await self.inner.publish(output)


async def test_cancel_during_publish_removes_what_publish_stored(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    gated = GatedBuildStore(BuildStore(tmp_path / "published" / "store", os.geteuid()))
    runner = make_runner(build_store=gated)  # type: ignore[arg-type]  # duck-typed gate
    async with runner.running():
        job_id, build_id = await runner.submit_build(job_request(tmp_path), "alice")
        await gated.entered.wait()
        async with asyncio.TaskGroup() as group:
            group.create_task(runner.cancel(job_id, "alice"))
            gated.proceed.set()
        await runner.join()
    assert (await store.get_job(job_id, "alice")).state is JobState.CANCELLED
    assert not (tmp_path / "published" / "store" / build_id).exists()


@pytest.mark.parametrize(
    "failure",
    [
        ConfigInvalid("worktree /srv/secret/repo escapes", {"path": "/srv/secret/repo"}),
        BuildFailed("/srv/secret/out/app.apk is not a regular file", {"path": "/srv/secret/out"}),
        BuildFailed("link at /srv/secret/x", {"output_dir": "/srv/secret/x"}),
    ],
)
async def test_host_paths_never_reach_the_stored_error(
    make_runner: Factory, store: JobStore, tmp_path: Path, failure: DeviceFarmError
) -> None:
    runner = make_runner({Framework.PREBUILT: fake_provider(failure)})
    async with runner.running():
        job_id, _ = await runner.submit_build(job_request(tmp_path), "alice")
        await runner.join()
    job = await store.get_job(job_id, "alice")
    assert job.error_code == failure.code
    assert job.error_message is not None
    assert "/srv" not in job.error_message


async def test_job_submitted_before_running_starts_is_built_once(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    runner = make_runner()
    job_id, _ = await runner.submit_build(job_request(tmp_path), "alice")
    async with runner.running():
        await runner.join()
    assert (await store.get_job(job_id, "alice")).state is JobState.SUCCEEDED


async def test_entering_running_twice_does_not_queue_a_job_twice(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    runner = make_runner()
    job_id, _ = await runner.submit_build(job_request(tmp_path), "alice")
    async with runner.running():
        pass
    async with runner.running():
        await runner.join()
    assert (await store.get_job(job_id, "alice")).state is JobState.SUCCEEDED


async def failed_with(store: JobStore, job_id: JobId, caller: str) -> tuple[JobState, str | None]:
    job = await store.get_job(job_id, caller)
    return job.state, job.error_code


async def test_job_whose_owner_has_no_token_any_more_is_failed_not_built(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    job_id, _ = await make_runner().submit_build(job_request(tmp_path), "alice")
    restarted = make_runner(callers=frozenset({"bob"}))
    async with restarted.running():
        await restarted.join()
    assert await failed_with(store, job_id, "alice") == (JobState.FAILED, "job_interrupted")
    assert not (tmp_path / "outputs" / "build-1").exists()


async def test_stored_request_outside_the_api_limits_is_failed_not_built(
    make_runner: Factory, store: JobStore, conn: aiosqlite.Connection, tmp_path: Path
) -> None:
    first = make_runner(max_queued=10)
    ids = [(await first.submit_build(job_request(tmp_path), "alice"))[0] for _ in range(5)]
    bad = {
        ids[0]: ("timeout_seconds", "999999"),
        ids[1]: ("target_framework", '"net9.0; rm -rf /"'),
        ids[2]: ("project_file", '"../../etc/passwd"'),
        ids[3]: ("worktree", '"' + "w" * 5000 + '"'),
        ids[4]: ("commit_sha", '"not-a-sha"'),
    }
    for job_id, (field, value) in bad.items():
        await conn.execute(
            f"UPDATE jobs SET payload_json = json_set(payload_json, '$.{field}', json(?)) "  # noqa: S608
            "WHERE id = ?",
            (value, job_id),
        )
    await conn.commit()
    restarted = make_runner()
    async with restarted.running():
        await restarted.join()
    for job_id in ids:
        assert await failed_with(store, job_id, "alice") == (JobState.FAILED, "job_interrupted")
    assert list((tmp_path / "outputs").iterdir()) == []


async def test_requeue_respects_a_lowered_per_caller_limit(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    first = make_runner()
    one, _ = await first.submit_build(job_request(tmp_path), "alice")
    two, _ = await first.submit_build(job_request(tmp_path), "alice")
    restarted = make_runner(per_caller=1)
    async with restarted.running():
        await restarted.join()
    assert await failed_with(store, one, "alice") == (JobState.SUCCEEDED, None)
    assert await failed_with(store, two, "alice") == (JobState.FAILED, "job_interrupted")


async def test_requeue_fails_a_job_whose_provider_is_no_longer_installed(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    first = make_runner()
    job_id, _ = await first.submit_build(job_request(tmp_path), "alice")
    restarted = make_runner({Framework.FLUTTER: fake_provider()})
    async with restarted.running():
        await restarted.join()
    assert await failed_with(store, job_id, "alice") == (JobState.FAILED, "job_interrupted")


async def test_unreadable_stored_request_is_logged_without_its_content(
    make_runner: Factory,
    conn: aiosqlite.Connection,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    first = make_runner()
    job_id, _ = await first.submit_build(job_request(tmp_path), "alice")
    await conn.execute(
        'UPDATE jobs SET payload_json = \'{"framework": 7, "worktree": "/secret/tree"}\' '
        "WHERE id = ?",
        (job_id,),
    )
    await conn.commit()
    restarted = make_runner()
    with caplog.at_level("ERROR"):
        async with restarted.running():
            pass
    (record,) = [r for r in caplog.records if r.name == "devicefarm.jobs.runner"]
    assert record.exc_info is None
    assert record.job_id == job_id  # type: ignore[attr-defined]  # logging extra field
    assert record.error_count >= 1  # type: ignore[attr-defined]  # logging extra field
    assert "enum" in record.error_types  # type: ignore[attr-defined]  # logging extra field
    assert "/secret/tree" not in caplog.text
    assert "7" not in record.getMessage()


async def test_second_running_while_the_first_is_active_is_refused_and_harms_nothing(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    gate = GatedProvider()
    runner = make_runner({Framework.PREBUILT: gate})
    async with runner.running():
        job_id, _ = await runner.submit_build(job_request(tmp_path), "alice")
        await gate.started.get()
        with pytest.raises(RunnerAlreadyRunningError) as err:
            async with runner.running():
                pass
        assert "already running" in err.value.message
        assert (await store.get_job(job_id, "alice")).state is JobState.RUNNING
        gate.release.set()
        await runner.join()
    async with runner.running():
        pass


async def test_duplicate_enqueue_of_a_job_is_harmless(
    make_runner: Factory, store: JobStore, tmp_path: Path
) -> None:
    runner = make_runner()
    job_id, build_id = await runner.submit_build(job_request(tmp_path), "alice")
    runner._enqueue(job_id, build_id, job_request(tmp_path), "alice")
    assert runner.queued == 1
    async with runner.running():
        await runner.join()
    assert (await store.get_job(job_id, "alice")).state is JobState.SUCCEEDED


async def test_known_callers_must_be_valid_caller_names(tmp_path: Path) -> None:
    with pytest.raises(ConfigInvalid, match="~unowned"):
        RunnerSettings(
            workers=1,
            max_queued=1,
            max_active_per_caller=1,
            output_root=tmp_path,
            known_callers=frozenset({"alice", "~unowned"}),
            new_job_id=lambda: JobId("j"),
            new_build_id=lambda: BuildId("b"),
        )


async def test_submit_outside_the_api_limits_is_a_config_error_not_a_crash(
    make_runner: Factory, tmp_path: Path
) -> None:
    request = job_request(tmp_path)
    too_long = BuildJobRequest(
        request.framework, request.commit_sha, request.worktree, 999999, request.project_file
    )
    with pytest.raises(ConfigInvalid, match="timeout_seconds"):
        await make_runner().submit_build(too_long, "alice")
