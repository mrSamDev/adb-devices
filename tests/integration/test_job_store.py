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
OWNER = "alice"
PAYLOAD = '{"timeout_seconds": 30}'


def submission(n: int = 1, build: str | None = None) -> BuildSubmission:
    return BuildSubmission(
        job_id=JobId(f"job-{n}"),
        build_id=BuildId(build or f"build-{n}"),
        framework=Framework.PREBUILT,
        commit_sha=SHA,
        worktree=Path("/srv/wt/app"),
        owner=OWNER,
        payload_json=PAYLOAD,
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
    job = await store.get_job(JobId("job-1"), OWNER)
    build = await store.get_build(BuildId("build-1"), OWNER)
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
        await store.get_job(JobId("job-2"), OWNER)


async def test_claim_is_single_winner(store: JobStore, clock: FakeClock) -> None:
    await store.submit_build(submission())
    wins = await asyncio.gather(*(store.claim(JobId("job-1")) for _ in range(20)))
    assert wins.count(True) == 1
    job = await store.get_job(JobId("job-1"), OWNER)
    assert job.state is JobState.RUNNING
    assert job.started_at == clock.now()


async def test_finish_only_applies_to_running_jobs(store: JobStore) -> None:
    await store.submit_build(submission())
    assert not await store.finish(JobId("job-1"), JobState.SUCCEEDED)
    await store.claim(JobId("job-1"))
    assert await store.finish(JobId("job-1"), JobState.FAILED, "build_failed", "boom")
    assert not await store.finish(JobId("job-1"), JobState.SUCCEEDED)
    job = await store.get_job(JobId("job-1"), OWNER)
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
    await store.cancel(JobId("job-1"), OWNER)
    await store.cancel(JobId("job-2"), OWNER)
    with pytest.raises(JobAlreadyFinishedError) as err:
        await store.cancel(JobId("job-1"), OWNER)
    assert err.value.details["state"] == "cancelled"
    assert not await store.claim(JobId("job-1"))
    assert not await store.finish(JobId("job-2"), JobState.SUCCEEDED)


async def test_cancel_unknown_job(store: JobStore) -> None:
    with pytest.raises(JobNotFoundError) as err:
        await store.cancel(JobId("nope"), OWNER)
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
    build = await store.get_build(BuildId("build-1"), OWNER)
    assert build.manifest == manifest
    assert build.apk_path == Path("/var/builds/build-1/app.apk")


async def test_submit_stores_owner_and_payload(store: JobStore) -> None:
    await store.submit_build(submission())
    job = await store.get_job(JobId("job-1"), OWNER)
    assert (job.owner, job.payload_json) == (OWNER, PAYLOAD)
    assert PAYLOAD not in repr(job)
    assert "payload_json" not in job.model_dump()


async def test_another_callers_job_is_indistinguishable_from_a_missing_one(
    store: JobStore,
) -> None:
    await store.submit_build(submission())
    with pytest.raises(JobNotFoundError) as theirs:
        await store.get_job(JobId("job-1"), "bob")
    with pytest.raises(JobNotFoundError) as missing:
        await store.get_job(JobId("job-9"), "bob")
    assert theirs.value.message.replace("job-1", "X") == missing.value.message.replace("job-9", "X")
    assert theirs.value.details.keys() == missing.value.details.keys()


async def test_cancel_by_another_caller_changes_nothing(store: JobStore) -> None:
    await store.submit_build(submission())
    with pytest.raises(JobNotFoundError):
        await store.cancel(JobId("job-1"), "bob")
    assert (await store.get_job(JobId("job-1"), OWNER)).state is JobState.QUEUED


async def test_build_is_visible_only_to_its_jobs_owner(store: JobStore) -> None:
    await store.submit_build(submission())
    with pytest.raises(BuildNotFoundError) as err:
        await store.get_build(BuildId("build-1"), "bob")
    assert err.value.details == {"build_id": "build-1"}
    with pytest.raises(BuildNotFoundError):
        await store.get_build(BuildId("build-9"), "bob")


async def test_restart_fails_running_jobs_and_keeps_queued_ones_with_a_payload(
    store: JobStore,
) -> None:
    for n in (1, 2, 3):
        await store.submit_build(submission(n))
    await store.claim(JobId("job-2"))
    await store.claim(JobId("job-3"))
    await store.finish(JobId("job-3"), JobState.SUCCEEDED)
    assert await store.fail_unresumable({OWNER}) == 1
    states = [(await store.get_job(JobId(f"job-{n}"), OWNER)) for n in (1, 2, 3)]
    assert [job.state for job in states] == [
        JobState.QUEUED,
        JobState.FAILED,
        JobState.SUCCEEDED,
    ]
    assert states[1].error_code == "job_interrupted"
    assert [
        (q.job_id, q.build_id, q.owner, q.payload_json) for q in await store.queued_builds()
    ] == [(JobId("job-1"), BuildId("build-1"), OWNER, PAYLOAD)]


async def test_legacy_and_payloadless_queued_jobs_fail_on_restart(
    store: JobStore, conn: aiosqlite.Connection
) -> None:
    await store.submit_build(submission(1))
    await conn.execute("UPDATE jobs SET owner = '~unowned' WHERE id = 'job-1'")
    await store.submit_build(submission(2))
    await conn.execute("UPDATE jobs SET payload_json = NULL WHERE id = 'job-2'")
    await conn.commit()
    assert await store.fail_unresumable({OWNER}) == 2
    assert await store.queued_builds() == []
    async with conn.execute("SELECT state, error_code FROM jobs ORDER BY id") as cur:
        assert await cur.fetchall() == [("failed", "job_interrupted")] * 2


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
        await store.cancel(JobId("job-1"), OWNER)
    assert not await store.record_build(manifest_for("build-1"), Path("/x/app.apk"))
    build = await store.get_build(BuildId("build-1"), OWNER)
    assert (build.manifest, build.apk_path) == (None, None)


async def test_duplicate_job_id_is_not_reported_as_a_duplicate_build(store: JobStore) -> None:
    await store.submit_build(submission(1))
    with pytest.raises(JobIdTakenError) as err:
        await store.submit_build(submission(1, build="other-build"))
    assert err.value.details["job_id"] == "job-1"
    with pytest.raises(BuildNotFoundError):
        await store.get_build(BuildId("other-build"), OWNER)


async def test_finish_refuses_a_non_terminal_state(store: JobStore) -> None:
    await store.submit_build(submission())
    await store.claim(JobId("job-1"))
    with pytest.raises(InvalidJobTransitionError) as err:
        await store.finish(JobId("job-1"), JobState.QUEUED)
    assert err.value.details["state"] == "queued"
    assert (await store.get_job(JobId("job-1"), OWNER)).state is JobState.RUNNING


async def test_restart_fails_jobs_whose_owner_has_no_token_any_more(
    store: JobStore, conn: aiosqlite.Connection
) -> None:
    await store.submit_build(submission(1))
    await conn.execute("UPDATE jobs SET owner = 'mallory' WHERE id = 'job-1'")
    await store.submit_build(submission(2))
    await conn.commit()
    assert await store.fail_unresumable({OWNER, "carol"}) == 1
    assert [q.job_id for q in await store.queued_builds()] == [JobId("job-2")]
    async with conn.execute("SELECT state, error_code FROM jobs WHERE id = 'job-1'") as cur:
        assert await cur.fetchall() == [("failed", "job_interrupted")]


async def test_restart_with_no_known_callers_fails_every_queued_job(store: JobStore) -> None:
    await store.submit_build(submission(1))
    assert await store.fail_unresumable(set()) == 1


async def test_queued_jobs_that_cannot_be_requeued_are_failed_not_left_queued(
    store: JobStore, conn: aiosqlite.Connection
) -> None:
    await store.submit_build(submission(1))
    await conn.execute("DELETE FROM builds WHERE job_id = 'job-1'")
    await store.submit_build(submission(2))
    await conn.execute("UPDATE jobs SET kind = 'scenario' WHERE id = 'job-2'")
    await store.submit_build(submission(3))
    await conn.commit()
    assert await store.fail_unresumable({OWNER}) == 2
    assert [q.job_id for q in await store.queued_builds()] == [JobId("job-3")]
    async with conn.execute("SELECT id, state FROM jobs ORDER BY id") as cur:
        assert await cur.fetchall() == [
            ("job-1", "failed"),
            ("job-2", "failed"),
            ("job-3", "queued"),
        ]
