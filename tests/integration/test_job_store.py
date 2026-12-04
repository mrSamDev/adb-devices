from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import aiosqlite
import pytest

from devicefarm.contracts.ids import BuildId, JobId
from devicefarm.contracts.models import BuildManifest
from devicefarm.contracts.states import Framework, JobState
from devicefarm.db.connection import migrate, open_database
from devicefarm.jobs.store import (
    BuildIdTakenError,
    BuildNotFoundError,
    BuildSubmission,
    InvalidJobTransitionError,
    JobAlreadyFinishedError,
    JobIdTakenError,
    JobNotFoundError,
    JobStore,
)
from devicefarm.testing.fakes import FakeClock

pytestmark = pytest.mark.integration

SHA = "a" * 40


def submission(n: int = 1, build: str | None = None) -> BuildSubmission:
    return BuildSubmission(
        job_id=JobId(f"job-{n}"),
        build_id=BuildId(build or f"build-{n}"),
        framework=Framework.PREBUILT,
        commit_sha=SHA,
        worktree=Path("/srv/wt/app"),
    )


@pytest.fixture
async def conn(tmp_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    connection = await open_database(tmp_path / "farm.db")
    await migrate(connection)
    yield connection
    await connection.close()


@pytest.fixture
def store(conn: aiosqlite.Connection, clock: FakeClock) -> JobStore:
    return JobStore(conn, clock)


async def test_submit_creates_queued_job_and_build(store: JobStore) -> None:
    await store.submit_build(submission())
    job = await store.get_job(JobId("job-1"))
    build = await store.get_build(BuildId("build-1"))
    assert job.state is JobState.QUEUED
    assert job.kind == "build"
    assert job.started_at is None
    assert build.job_id == "job-1"
    assert build.commit_sha == SHA
    assert build.manifest is None


async def test_duplicate_build_id_is_refused_and_leaves_no_orphan_job(store: JobStore) -> None:
    await store.submit_build(submission(1))
    with pytest.raises(BuildIdTakenError) as err:
        await store.submit_build(submission(2, build="build-1"))
    assert err.value.details["build_id"] == "build-1"
    with pytest.raises(JobNotFoundError):
        await store.get_job(JobId("job-2"))


async def test_claim_is_single_winner(store: JobStore, clock: FakeClock) -> None:
    await store.submit_build(submission())
    wins = await asyncio.gather(*(store.claim(JobId("job-1")) for _ in range(20)))
    assert wins.count(True) == 1
    job = await store.get_job(JobId("job-1"))
    assert job.state is JobState.RUNNING
    assert job.started_at == clock.now()


async def test_finish_only_applies_to_running_jobs(store: JobStore) -> None:
    await store.submit_build(submission())
    assert not await store.finish(JobId("job-1"), JobState.SUCCEEDED)
    await store.claim(JobId("job-1"))
    assert await store.finish(JobId("job-1"), JobState.FAILED, "build_failed", "boom")
    assert not await store.finish(JobId("job-1"), JobState.SUCCEEDED)
    job = await store.get_job(JobId("job-1"))
    assert (job.state, job.error_code, job.error_message) == (
        JobState.FAILED,
        "build_failed",
        "boom",
    )
    assert job.finished_at is not None


async def test_cancel_from_queued_and_running_but_not_twice(store: JobStore) -> None:
    await store.submit_build(submission(1))
    await store.submit_build(submission(2))
    await store.claim(JobId("job-2"))
    await store.cancel(JobId("job-1"))
    await store.cancel(JobId("job-2"))
    with pytest.raises(JobAlreadyFinishedError) as err:
        await store.cancel(JobId("job-1"))
    assert err.value.details["state"] == "cancelled"
    assert not await store.claim(JobId("job-1"))
    assert not await store.finish(JobId("job-2"), JobState.SUCCEEDED)


async def test_cancel_unknown_job(store: JobStore) -> None:
    with pytest.raises(JobNotFoundError) as err:
        await store.cancel(JobId("nope"))
    assert err.value.details["job_id"] == "nope"


async def test_record_build_stores_manifest(store: JobStore) -> None:
    await store.submit_build(submission())
    manifest = BuildManifest(
        build_id=BuildId("build-1"),
        commit_sha=SHA,
        framework=Framework.PREBUILT,
        package_id="org.example.app",
        apk_sha256="b" * 64,
        toolchain={"aapt2": "9"},
    )
    await store.claim(JobId("job-1"))
    assert await store.record_build(manifest, Path("/var/builds/build-1/app.apk"))
    build = await store.get_build(BuildId("build-1"))
    assert build.manifest == manifest
    assert build.apk_path == Path("/var/builds/build-1/app.apk")


async def test_fail_interrupted_ends_queued_and_running_only(store: JobStore) -> None:
    for n in (1, 2, 3):
        await store.submit_build(submission(n))
    await store.claim(JobId("job-2"))
    await store.claim(JobId("job-3"))
    await store.finish(JobId("job-3"), JobState.SUCCEEDED)
    assert await store.fail_interrupted() == 2
    one = await store.get_job(JobId("job-1"))
    two = await store.get_job(JobId("job-2"))
    three = await store.get_job(JobId("job-3"))
    assert [one.state, two.state, three.state] == [
        JobState.FAILED,
        JobState.FAILED,
        JobState.SUCCEEDED,
    ]
    assert one.error_code == "job_interrupted"


async def test_concurrent_submissions_with_duplicates_leave_no_orphans(
    store: JobStore, conn: aiosqlite.Connection
) -> None:
    submissions = [submission(n, build=f"build-{n % 10}") for n in range(40)]
    outcomes = await asyncio.gather(
        *(store.submit_build(s) for s in submissions), return_exceptions=True
    )
    assert sum(isinstance(o, BuildIdTakenError) for o in outcomes) == 30
    async with conn.execute("SELECT COUNT(*) FROM jobs") as cur:
        jobs = (await cur.fetchone())[0]  # type: ignore[index]  # COUNT always yields a row
    async with conn.execute("SELECT COUNT(*) FROM builds") as cur:
        builds = (await cur.fetchone())[0]  # type: ignore[index]  # COUNT always yields a row
    assert (jobs, builds) == (10, 10)


def manifest_for(build: str) -> BuildManifest:
    return BuildManifest(
        build_id=BuildId(build),
        commit_sha=SHA,
        framework=Framework.PREBUILT,
        package_id="org.example.app",
        apk_sha256="b" * 64,
        toolchain={},
    )


@pytest.mark.parametrize("ended_by", ["cancel", "never_claimed"])
async def test_record_build_is_refused_unless_the_job_is_running(
    store: JobStore, ended_by: str
) -> None:
    await store.submit_build(submission())
    if ended_by == "cancel":
        await store.claim(JobId("job-1"))
        await store.cancel(JobId("job-1"))
    assert not await store.record_build(manifest_for("build-1"), Path("/x/app.apk"))
    build = await store.get_build(BuildId("build-1"))
    assert (build.manifest, build.apk_path) == (None, None)


async def test_duplicate_job_id_is_not_reported_as_a_duplicate_build(store: JobStore) -> None:
    await store.submit_build(submission(1))
    with pytest.raises(JobIdTakenError) as err:
        await store.submit_build(submission(1, build="other-build"))
    assert err.value.details["job_id"] == "job-1"
    with pytest.raises(BuildNotFoundError):
        await store.get_build(BuildId("other-build"))


async def test_finish_refuses_a_non_terminal_state(store: JobStore) -> None:
    await store.submit_build(submission())
    await store.claim(JobId("job-1"))
    with pytest.raises(InvalidJobTransitionError) as err:
        await store.finish(JobId("job-1"), JobState.QUEUED)
    assert err.value.details["state"] == "queued"
    assert (await store.get_job(JobId("job-1"))).state is JobState.RUNNING
