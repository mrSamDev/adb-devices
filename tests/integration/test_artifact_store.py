from __future__ import annotations

import asyncio
import hashlib
import itertools
import os
import shutil
import stat
from collections.abc import AsyncIterator, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

import aiosqlite
import pytest

from devicefarm.artifacts.store import (
    MAX_ARTIFACT_BYTES,
    ArtifactIntegrityError,
    ArtifactRejectedError,
    SqliteArtifactStore,
)
from devicefarm.contracts.errors import ArtifactNotFound
from devicefarm.contracts.ids import ArtifactId, BuildId
from devicefarm.contracts.models import ArtifactMeta, ArtifactRecord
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
        "INSERT INTO jobs (id, kind, state, created_at, owner)"
        " VALUES ('j-1', 'build', 'succeeded', ?, 'alice')",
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


def _ids() -> Callable[[], str]:
    counter = itertools.count(1)
    return lambda: f"art-{next(counter):08x}"


@pytest.fixture
def store(db: aiosqlite.Connection, root: Path, clock: FakeClock) -> SqliteArtifactStore:
    policy = {ArtifactKind.LOGCAT: timedelta(days=7)}
    return SqliteArtifactStore(db, root, clock, policy, _ids())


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
        SqliteArtifactStore(db, worktree / "sub" / "art", clock, {}, _ids())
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
        SqliteArtifactStore(db, link, clock, {}, _ids())


async def test_purge_removes_only_expired_kinds(
    store: SqliteArtifactStore, root: Path, clock: FakeClock
) -> None:
    old_log = await store.put(b"log", _meta(ArtifactKind.LOGCAT))
    screenshot = await store.put(b"png", _meta(ArtifactKind.SCREENSHOT))
    clock.advance(timedelta(days=7) - timedelta(seconds=1))
    assert (await store.purge_expired()).removed == []
    clock.advance(timedelta(seconds=1))
    assert (await store.purge_expired()).removed == [old_log.id]
    with pytest.raises(ArtifactNotFound):
        await store.record(old_log.id)
    assert not (root / old_log.id).exists()
    assert await store.get(screenshot.id) == b"png"


async def test_store_satisfies_the_artifact_store_protocol(store: SqliteArtifactStore) -> None:
    protocol_view: ArtifactStore = store
    record = await protocol_view.put(b"x", _meta())
    assert await protocol_view.record(record.id) == record


def _names(root: Path) -> list[str]:
    return sorted(entry.name for entry in root.iterdir())


async def _rows(db: aiosqlite.Connection) -> list[str]:
    async with db.execute("SELECT id FROM artifacts ORDER BY id") as cur:
        return [row[0] for row in await cur.fetchall()]


async def test_mixed_failing_and_succeeding_concurrent_puts_stay_consistent(
    store: SqliteArtifactStore, db: aiosqlite.Connection, root: Path
) -> None:
    async def attempt(i: int) -> tuple[int, ArtifactRecord | None]:
        build = BuildId("b-missing") if i % 2 else BUILD
        try:
            return i, await store.put(f"content-{i}".encode(), _meta(build=build))
        except ArtifactRejectedError:
            return i, None

    outcomes = await asyncio.gather(*(attempt(i) for i in range(60)))
    stored = {i: r for i, r in outcomes if r is not None}
    assert set(stored) == set(range(0, 60, 2))
    ids = sorted(r.id for r in stored.values())
    assert await _rows(db) == ids
    assert await asyncio.to_thread(_names, root) == ids
    for i, record in stored.items():
        assert await store.get(record.id) == f"content-{i}".encode()


async def test_duplicate_id_is_not_reported_as_unknown_build(
    db: aiosqlite.Connection, root: Path, clock: FakeClock
) -> None:
    store = SqliteArtifactStore(db, root, clock, {}, lambda: "art-00000001")
    await store.put(b"one", _meta())
    with pytest.raises(ArtifactRejectedError) as err:
        await store.put(b"two", _meta())
    assert "already exists" in err.value.message
    assert await store.get(ArtifactId("art-00000001")) == b"one"


async def test_failed_put_does_not_delete_a_foreign_file_with_the_same_name(
    db: aiosqlite.Connection, root: Path, clock: FakeClock
) -> None:
    store = SqliteArtifactStore(db, root, clock, {}, lambda: "art-0000000a")
    await asyncio.to_thread((root / "art-0000000a").write_bytes, b"not ours")
    with pytest.raises(ArtifactRejectedError):
        await store.put(b"x", _meta())
    assert await asyncio.to_thread((root / "art-0000000a").read_bytes) == b"not ours"


async def test_unsafe_id_from_the_source_is_rejected(
    db: aiosqlite.Connection, root: Path, clock: FakeClock
) -> None:
    store = SqliteArtifactStore(db, root, clock, {}, lambda: "../escape")
    with pytest.raises(ArtifactRejectedError):
        await store.put(b"x", _meta())


async def test_grown_file_is_refused_by_size(store: SqliteArtifactStore, root: Path) -> None:
    record = await store.put(b"abc", _meta())
    with (root / record.id).open("ab") as handle:
        await asyncio.to_thread(handle.write, b"def")
    with pytest.raises(ArtifactIntegrityError):
        await store.get(record.id)


async def test_non_regular_file_is_refused_without_blocking(
    store: SqliteArtifactStore, root: Path
) -> None:
    record = await store.put(b"abc", _meta())
    path = root / record.id
    await asyncio.to_thread(path.unlink)
    await asyncio.to_thread(os.mkfifo, path)
    with pytest.raises(ArtifactIntegrityError):
        await store.get(record.id)


async def test_root_and_files_are_private(store: SqliteArtifactStore, root: Path) -> None:
    record = await store.put(b"abc", _meta())
    assert stat.S_IMODE((await asyncio.to_thread(root.stat)).st_mode) == 0o700
    assert stat.S_IMODE((await asyncio.to_thread((root / record.id).stat)).st_mode) == 0o600


async def test_root_swapped_for_a_symlink_after_construction_is_refused(
    store: SqliteArtifactStore, root: Path, tmp_path: Path
) -> None:
    elsewhere = tmp_path / "elsewhere"
    await asyncio.to_thread(elsewhere.mkdir)
    await asyncio.to_thread(shutil.move, root, tmp_path / "moved")
    await asyncio.to_thread(root.symlink_to, elsewhere)
    with pytest.raises(ArtifactRejectedError):
        await store.put(b"x", _meta())
    assert await asyncio.to_thread(_names, elsewhere) == []


async def test_root_that_became_part_of_a_worktree_is_refused(
    store: SqliteArtifactStore, root: Path
) -> None:
    stored = await store.put(b"x", _meta())
    await asyncio.to_thread((root.parent / ".git").mkdir)
    with pytest.raises(ArtifactRejectedError):
        await store.put(b"x", _meta())
    with pytest.raises(ArtifactRejectedError):
        await store.get(stored.id)


async def test_purge_removes_files_without_a_row_but_keeps_other_files(
    store: SqliteArtifactStore, root: Path
) -> None:
    kept = await store.put(b"png", _meta(ArtifactKind.SCREENSHOT))
    await asyncio.to_thread((root / "art-0000dead").write_bytes, b"orphan")
    await asyncio.to_thread((root / "notes.txt").write_bytes, b"mine")
    await store.purge_expired()
    assert await asyncio.to_thread(_names, root) == sorted(["notes.txt", kept.id])


async def _insert_row(db: aiosqlite.Connection, artifact_id: str, created: datetime) -> None:
    await db.execute(
        "INSERT INTO artifacts (id, kind, media_type, path, sha256, size_bytes, build_id,"
        " commit_sha, created_at) VALUES (?, 'logcat', 'text/plain', ?, ?, 1, 'b-1', ?, ?)",
        (artifact_id, artifact_id, "0" * 64, SHA, created.isoformat()),
    )
    await db.commit()


async def test_poisoned_row_id_never_reaches_the_filesystem_on_purge(
    store: SqliteArtifactStore, db: aiosqlite.Connection, root: Path, clock: FakeClock
) -> None:
    victim = root.parent / "victim"
    await asyncio.to_thread(victim.write_bytes, b"keep me")
    await _insert_row(db, "../victim", clock.now())
    clock.advance(timedelta(days=30))
    report = await store.purge_expired()
    assert report.removed == []
    assert "../victim" in report.skipped
    assert await asyncio.to_thread(victim.read_bytes) == b"keep me"


async def test_poisoned_row_id_is_refused_on_get(
    store: SqliteArtifactStore, db: aiosqlite.Connection, root: Path, clock: FakeClock
) -> None:
    await asyncio.to_thread((root.parent / "victim").write_bytes, b"x")
    await _insert_row(db, "../victim", clock.now())
    with pytest.raises(ArtifactIntegrityError):
        await store.get(ArtifactId("../victim"))


async def test_directory_named_like_an_artifact_does_not_break_retention(
    store: SqliteArtifactStore, root: Path, clock: FakeClock
) -> None:
    await asyncio.to_thread((root / "art-deadbeef").mkdir)
    old = await store.put(b"log", _meta())
    clock.advance(timedelta(days=8))
    report = await store.purge_expired()
    assert report.removed == [old.id]
    assert report.skipped == ["art-deadbeef"]
    assert await asyncio.to_thread((root / "art-deadbeef").is_dir)
    assert (await store.purge_expired()).removed == []


async def test_group_accessible_existing_root_is_refused(
    db: aiosqlite.Connection, root: Path, clock: FakeClock
) -> None:
    await asyncio.to_thread(root.mkdir, mode=0o755)
    await asyncio.to_thread(root.chmod, 0o755)
    with pytest.raises(ArtifactRejectedError) as err:
        SqliteArtifactStore(db, root, clock, {}, _ids())
    assert "0755" in err.value.message


async def test_root_made_group_accessible_later_is_refused(
    store: SqliteArtifactStore, root: Path
) -> None:
    await asyncio.to_thread(root.chmod, 0o770)
    with pytest.raises(ArtifactRejectedError):
        await store.put(b"x", _meta())


async def test_oversized_content_is_refused_before_anything_is_written(
    store: SqliteArtifactStore, db: aiosqlite.Connection, root: Path
) -> None:
    class Big(bytes):
        def __len__(self) -> int:
            return MAX_ARTIFACT_BYTES + 1

    with pytest.raises(ArtifactRejectedError) as err:
        await store.put(Big(b"x"), _meta())
    assert err.value.details["size_bytes"] == MAX_ARTIFACT_BYTES + 1
    assert await _rows(db) == []
    assert await asyncio.to_thread(_names, root) == []
