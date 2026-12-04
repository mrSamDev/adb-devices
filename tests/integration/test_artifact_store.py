from __future__ import annotations

import asyncio
import hashlib
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiosqlite
import pytest

from devicefarm.artifacts.store import (
    ArtifactIntegrityError,
    ArtifactRejectedError,
    SqliteArtifactStore,
)
from devicefarm.contracts.errors import ArtifactNotFound
from devicefarm.contracts.ids import ArtifactId, BuildId
from devicefarm.contracts.models import ArtifactMeta
from devicefarm.contracts.protocols import ArtifactStore
from devicefarm.contracts.states import ArtifactKind
from devicefarm.db.connection import migrate, open_database
from devicefarm.testing.fakes import FakeClock

pytestmark = pytest.mark.integration

SHA = "a" * 40
BUILD = BuildId("b-1")
NOW = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)


def _meta(kind: ArtifactKind = ArtifactKind.LOGCAT, build: BuildId = BUILD) -> ArtifactMeta:
    return ArtifactMeta(kind=kind, media_type="text/plain", build_id=build, commit_sha=SHA)


def _files(root: Path) -> list[Path]:
    return list(root.iterdir())


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    conn = await open_database(tmp_path / "farm.db")
    await migrate(conn)
    await conn.execute(
        "INSERT INTO jobs (id, kind, state, created_at) VALUES ('j-1', 'build', 'succeeded', ?)",
        (NOW.isoformat(),),
    )
    await conn.execute(
        "INSERT INTO builds (id, job_id, framework, commit_sha, worktree, created_at)"
        " VALUES ('b-1', 'j-1', 'prebuilt', ?, '/w', ?)",
        (SHA, NOW.isoformat()),
    )
    await conn.commit()
    yield conn
    await conn.close()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    return tmp_path / "artifacts"


@pytest.fixture
def store(db: aiosqlite.Connection, root: Path, clock: FakeClock) -> SqliteArtifactStore:
    policy = {ArtifactKind.LOGCAT: timedelta(days=7)}
    return SqliteArtifactStore(db, root, clock, policy)


async def test_put_records_checksum_size_build_and_commit(
    store: SqliteArtifactStore, db: aiosqlite.Connection, clock: FakeClock
) -> None:
    record = await store.put(b"hello", _meta())
    assert record.sha256 == hashlib.sha256(b"hello").hexdigest()
    assert record.size_bytes == 5
    assert record.created_at == clock.now()
    assert (record.meta.build_id, record.meta.commit_sha) == (BUILD, SHA)
    async with db.execute(
        "SELECT sha256, build_id, commit_sha FROM artifacts WHERE id = ?", (record.id,)
    ) as cur:
        assert await cur.fetchone() == (record.sha256, "b-1", SHA)
    assert await store.record(record.id) == record
    assert await store.get(record.id) == b"hello"


async def test_ids_are_distinct_for_identical_content(store: SqliteArtifactStore) -> None:
    first = await store.put(b"same", _meta())
    second = await store.put(b"same", _meta())
    assert first.id != second.id


async def test_concurrent_puts_get_distinct_ids(store: SqliteArtifactStore) -> None:
    records = await asyncio.gather(*(store.put(bytes([i]), _meta()) for i in range(50)))
    assert len({r.id for r in records}) == 50


async def test_unknown_build_is_rejected_and_leaves_no_file(
    store: SqliteArtifactStore, root: Path
) -> None:
    with pytest.raises(ArtifactRejectedError) as err:
        await store.put(b"x", _meta(build=BuildId("b-missing")))
    assert err.value.details["build_id"] == "b-missing"
    assert _files(root) == []


async def test_missing_artifact_raises_not_found(store: SqliteArtifactStore) -> None:
    for call in (store.get, store.record):
        with pytest.raises(ArtifactNotFound):
            await call(ArtifactId("art-nope"))


async def test_tampered_content_fails_the_checksum(store: SqliteArtifactStore, root: Path) -> None:
    record = await store.put(b"original", _meta())
    (root / record.id).write_bytes(b"tampered")
    with pytest.raises(ArtifactIntegrityError) as err:
        await store.get(record.id)
    assert err.value.details["artifact_id"] == record.id


async def test_symlink_in_place_of_content_is_refused(
    store: SqliteArtifactStore, root: Path, tmp_path: Path
) -> None:
    record = await store.put(b"original", _meta())
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"original")
    (root / record.id).unlink()
    (root / record.id).symlink_to(outside)
    with pytest.raises(ArtifactIntegrityError):
        await store.get(record.id)


async def test_database_path_escaping_root_is_refused(
    store: SqliteArtifactStore, db: aiosqlite.Connection, tmp_path: Path
) -> None:
    record = await store.put(b"x", _meta())
    await db.execute("UPDATE artifacts SET path = ? WHERE id = ?", ("../escape", record.id))
    await db.commit()
    with pytest.raises(ArtifactIntegrityError):
        await store.get(record.id)


async def test_root_inside_a_git_worktree_is_rejected(
    db: aiosqlite.Connection, tmp_path: Path, clock: FakeClock
) -> None:
    worktree = tmp_path / "wt"
    (worktree / "sub").mkdir(parents=True)
    (worktree / ".git").write_text("gitdir: /elsewhere\n")
    with pytest.raises(ArtifactRejectedError) as err:
        SqliteArtifactStore(db, worktree / "sub" / "art", clock, {})
    assert "worktree" in err.value.message


async def test_root_reached_through_symlink_into_a_worktree_is_rejected(
    db: aiosqlite.Connection, tmp_path: Path, clock: FakeClock
) -> None:
    worktree = tmp_path / "wt"
    worktree.mkdir()
    (worktree / ".git").mkdir()
    link = tmp_path / "link"
    link.symlink_to(worktree)
    with pytest.raises(ArtifactRejectedError):
        SqliteArtifactStore(db, link, clock, {})


async def test_purge_removes_only_expired_kinds(
    store: SqliteArtifactStore, root: Path, clock: FakeClock
) -> None:
    old_log = await store.put(b"log", _meta(ArtifactKind.LOGCAT))
    screenshot = await store.put(b"png", _meta(ArtifactKind.SCREENSHOT))
    clock.advance(timedelta(days=7) - timedelta(seconds=1))
    assert await store.purge_expired() == []
    clock.advance(timedelta(seconds=1))
    assert await store.purge_expired() == [old_log.id]
    with pytest.raises(ArtifactNotFound):
        await store.record(old_log.id)
    assert not (root / old_log.id).exists()
    assert await store.get(screenshot.id) == b"png"


async def test_purged_ids_are_not_reused(store: SqliteArtifactStore, clock: FakeClock) -> None:
    gone = await store.put(b"log", _meta())
    clock.advance(timedelta(days=8))
    await store.purge_expired()
    assert (await store.put(b"log", _meta())).id != gone.id


async def test_store_satisfies_the_artifact_store_protocol(store: SqliteArtifactStore) -> None:
    protocol_view: ArtifactStore = store
    record = await protocol_view.put(b"x", _meta())
    assert await protocol_view.record(record.id) == record
