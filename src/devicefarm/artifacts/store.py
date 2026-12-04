"""SQLite-backed ArtifactStore writing content to a directory outside any git worktree.

Evidence must survive `git clean` and branch switches and must never be committed, so the
store refuses a root that sits inside a worktree, and re-checks that on every operation
because the directory can be replaced after construction. Files are named by artifact ID
only and opened relative to a directory descriptor with `O_NOFOLLOW`, so no caller string
reaches a path and no symlink is followed.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import os
import re
import sqlite3
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import ClassVar, Final

import aiosqlite

from devicefarm.contracts.errors import ArtifactNotFound, DeviceFarmError
from devicefarm.contracts.ids import ArtifactId, BuildId, SessionId
from devicefarm.contracts.models import ArtifactMeta, ArtifactRecord
from devicefarm.contracts.protocols import Clock
from devicefarm.contracts.states import ArtifactKind

# Kinds absent from the mapping are kept until removed by hand.
type RetentionPolicy = Mapping[ArtifactKind, timedelta]
# Supplies artifact IDs; production wiring passes `lambda: f"art-{uuid.uuid4().hex}"` so IDs
# stay unique across restarts and instances, tests pass a counter.
type IdSource = Callable[[], str]

_ID_PATTERN: Final = re.compile(r"^art-[0-9a-f]{8,64}$")
_FILE_MODE: Final = 0o600
_ROOT_MODE: Final = 0o700
# Largest artifact `put` accepts; a built APK is the biggest expected evidence.
MAX_ARTIFACT_BYTES: Final = 512 * 1024 * 1024


class ArtifactRejectedError(DeviceFarmError):
    """The store refused the root or the artifact (unknown build or session, unsafe path)."""

    code: ClassVar[str] = "artifact_rejected"


class ArtifactIntegrityError(DeviceFarmError):
    """Stored content is missing, escaped the root, or no longer matches its record."""

    code: ClassVar[str] = "artifact_integrity"


@dataclass(frozen=True, slots=True)
class PurgeReport:
    """Outcome of a retention pass.

    `skipped` lists names the pass refused to touch: row IDs that are not valid artifact
    IDs, and artifact-named entries that are not regular files or cannot be removed.
    """

    removed: list[ArtifactId]
    skipped: list[str]


def enclosing_worktree(path: Path) -> Path | None:
    """Return the nearest directory at or above `path` that holds a `.git` entry."""
    for candidate in (path, *path.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


class SqliteArtifactStore:
    """Immutable evidence store: one file per artifact plus a row in `artifacts`.

    Args:
        conn: Migrated database connection, shared with other users; `put` is serialised
            so one put's rollback cannot discard another's insert.
        root: Directory for content; created `0700` if absent. Must not be inside a git
            worktree.
        clock: Source of `created_at` and of retention decisions.
        retention: How long each kind is kept.
        new_id: Source of artifact IDs (`art-` plus 8-64 hex characters).

    Accepted risk: between `_open_root` re-checking the root and the descriptor being
    opened, a process with write access to a parent directory could swap the root. The
    root and its parents are expected to be writable only by the farm's user.
    """

    def __init__(
        self,
        conn: aiosqlite.Connection,
        root: Path,
        clock: Clock,
        retention: RetentionPolicy,
        new_id: IdSource,
    ) -> None:
        resolved = root.resolve()
        _require_outside_worktree(resolved)
        resolved.mkdir(mode=_ROOT_MODE, parents=True, exist_ok=True)
        _require_private(resolved, resolved.stat().st_mode)
        self._conn = conn
        self._root = resolved
        self._clock = clock
        self._retention = retention
        self._new_id = new_id
        self._lock = asyncio.Lock()

    async def put(self, content: bytes, meta: ArtifactMeta) -> ArtifactRecord:
        """Store `content`; the row and file are committed together or not at all.

        Raises:
            ArtifactRejectedError: `meta` names a build or session that is not registered,
                the ID source repeated an ID, or the root is no longer safe.
        """
        if len(content) > MAX_ARTIFACT_BYTES:
            raise ArtifactRejectedError(
                f"artifact of {len(content)} bytes exceeds the {MAX_ARTIFACT_BYTES} byte limit",
                {"size_bytes": len(content)},
            )
        async with self._lock:
            created_at = self._clock.now()
            artifact_id = self._checked_id(self._new_id())
            record = ArtifactRecord(
                id=artifact_id,
                meta=meta,
                sha256=hashlib.sha256(content).hexdigest(),
                size_bytes=len(content),
                created_at=created_at,
            )
            file_created = False
            try:
                await self._insert(record)
                await asyncio.to_thread(self._write_new, artifact_id, content)
                file_created = True
                await self._conn.commit()
            except BaseException:
                await self._conn.rollback()
                if file_created:
                    await asyncio.to_thread(self._unlink, artifact_id)
                raise
            return record

    async def get(self, artifact_id: ArtifactId) -> bytes:
        """Return content after re-verifying its type, size and checksum.

        Raises:
            ArtifactNotFound: No such artifact.
            ArtifactIntegrityError: Content changed or is not a plain file under the root.
            ArtifactRejectedError: The root is no longer safe.
        """
        record = await self.record(artifact_id)
        _require_valid_name(artifact_id)
        async with self._conn.execute(
            "SELECT path FROM artifacts WHERE id = ?", (artifact_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None or row[0] != artifact_id:
            raise ArtifactIntegrityError(
                f"artifact {artifact_id} has an unexpected stored path",
                {"artifact_id": artifact_id},
            )
        content = await asyncio.to_thread(self._read, artifact_id, record.size_bytes)
        if hashlib.sha256(content).hexdigest() != record.sha256:
            raise ArtifactIntegrityError(
                f"artifact {artifact_id} does not match its recorded checksum",
                {"artifact_id": artifact_id},
            )
        return content

    async def record(self, artifact_id: ArtifactId) -> ArtifactRecord:
        """Return the stored record; raises `ArtifactNotFound`."""
        async with self._conn.execute(
            "SELECT kind, media_type, build_id, commit_sha, session_id, label, sha256,"
            " size_bytes, created_at FROM artifacts WHERE id = ?",
            (artifact_id,),
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            raise ArtifactNotFound(
                f"artifact {artifact_id} does not exist", {"artifact_id": artifact_id}
            )
        kind, media_type, build_id, commit_sha, session_id, label, sha256, size, created = row
        meta = ArtifactMeta(
            kind=ArtifactKind(kind),
            media_type=media_type,
            build_id=BuildId(build_id),
            commit_sha=commit_sha,
            session_id=None if session_id is None else SessionId(session_id),
            label=label,
        )
        return ArtifactRecord(
            id=artifact_id,
            meta=meta,
            sha256=sha256,
            size_bytes=size,
            created_at=datetime.fromisoformat(created),
        )

    async def purge_expired(self) -> PurgeReport:
        """Delete artifacts older than their kind's retention.

        Also removes regular files in the root that are named like artifacts but have no
        row (left by a crash between write and commit). Other files are never touched, and
        a row whose ID is not a valid artifact ID is left alone and reported.
        """
        async with self._lock:
            now = self._clock.now()
            async with self._conn.execute("SELECT id, kind, created_at FROM artifacts") as cur:
                rows = await cur.fetchall()
            invalid = [row[0] for row in rows if not _ID_PATTERN.fullmatch(row[0])]
            valid = [row for row in rows if _ID_PATTERN.fullmatch(row[0])]
            expired = [
                ArtifactId(artifact_id)
                for artifact_id, kind, created in valid
                if (keep := self._retention.get(ArtifactKind(kind))) is not None
                and datetime.fromisoformat(created) + keep <= now
            ]
            for artifact_id in expired:
                await self._conn.execute("DELETE FROM artifacts WHERE id = ?", (artifact_id,))
            await self._conn.commit()
            kept = {row[0] for row in rows} - set(expired)
            skipped = await asyncio.to_thread(self._remove_files, set(expired), kept)
            return PurgeReport(expired, invalid + skipped)

    def _checked_id(self, artifact_id: str) -> ArtifactId:
        if not _ID_PATTERN.fullmatch(artifact_id):
            raise ArtifactRejectedError(
                f"artifact ID {artifact_id!r} is not art- followed by 8-64 hex characters",
                {"artifact_id": artifact_id},
            )
        return ArtifactId(artifact_id)

    async def _insert(self, record: ArtifactRecord) -> None:
        meta = record.meta
        try:
            await self._conn.execute(
                "INSERT INTO artifacts (id, kind, media_type, path, sha256, size_bytes,"
                " build_id, commit_sha, session_id, label, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.id,
                    meta.kind.value,
                    meta.media_type,
                    record.id,
                    record.sha256,
                    record.size_bytes,
                    meta.build_id,
                    meta.commit_sha,
                    meta.session_id,
                    meta.label,
                    record.created_at.isoformat(),
                ),
            )
        except sqlite3.IntegrityError as err:
            if err.sqlite_errorname == "SQLITE_CONSTRAINT_FOREIGNKEY":
                raise ArtifactRejectedError(
                    f"artifact refused: build {meta.build_id} or session {meta.session_id} "
                    "is unknown; register the build before storing evidence",
                    {"build_id": meta.build_id, "session_id": meta.session_id},
                ) from err
            raise ArtifactRejectedError(
                f"artifact {record.id} already exists or violates a table constraint "
                f"({err.sqlite_errorname}); the ID source must not repeat IDs",
                {"artifact_id": record.id},
            ) from err

    def _open_root(self) -> int:
        """Open the root as a directory descriptor after re-checking it is still safe."""
        if self._root.resolve() != self._root:
            raise ArtifactRejectedError(
                f"artifact root {self._root} is now a symlink or moved; refusing to use it",
                {"root": str(self._root)},
            )
        _require_outside_worktree(self._root)
        try:
            dir_fd = os.open(self._root, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        except OSError as err:
            raise ArtifactRejectedError(
                f"artifact root {self._root} cannot be opened: {err.strerror}",
                {"root": str(self._root)},
            ) from err
        try:
            _require_private(self._root, os.fstat(dir_fd).st_mode)
        except BaseException:
            os.close(dir_fd)
            raise
        return dir_fd

    def _write_new(self, name: str, content: bytes) -> None:
        dir_fd = self._open_root()
        try:
            try:
                fd = os.open(
                    name,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    _FILE_MODE,
                    dir_fd=dir_fd,
                )
            except FileExistsError as err:
                raise ArtifactRejectedError(
                    f"a file named {name} already exists in the artifact root; "
                    "the ID source must not repeat IDs",
                    {"artifact_id": name},
                ) from err
            try:
                with os.fdopen(fd, "wb", closefd=False) as handle:
                    handle.write(content)
                    handle.flush()
                os.fsync(fd)
            except BaseException:
                os.unlink(name, dir_fd=dir_fd)
                raise
            finally:
                os.close(fd)
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)

    def _read(self, name: str, size: int) -> bytes:
        _require_valid_name(name)
        dir_fd = self._open_root()
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=dir_fd)
        except OSError as err:
            raise ArtifactIntegrityError(
                f"artifact {name} is missing or is a symlink: {err.strerror}",
                {"artifact_id": name},
            ) from err
        finally:
            os.close(dir_fd)
        try:
            status = os.fstat(fd)
            if not stat.S_ISREG(status.st_mode) or status.st_size != size:
                raise ArtifactIntegrityError(
                    f"artifact {name} is not a regular file of the recorded size {size}",
                    {"artifact_id": name},
                )
            with os.fdopen(fd, "rb", closefd=False) as handle:
                content = handle.read(size + 1)
        finally:
            os.close(fd)
        if len(content) != size:
            raise ArtifactIntegrityError(
                f"artifact {name} changed size while being read", {"artifact_id": name}
            )
        return content

    def _unlink(self, name: str) -> None:
        _require_valid_name(name)
        dir_fd = self._open_root()
        try:
            with contextlib.suppress(FileNotFoundError):
                os.unlink(name, dir_fd=dir_fd)
        finally:
            os.close(dir_fd)

    def _remove_files(self, expired: set[ArtifactId], kept: set[str]) -> list[str]:
        """Unlink expired and row-less artifact files; return names that were skipped."""
        dir_fd = self._open_root()
        skipped: list[str] = []
        try:
            orphans = {
                name
                for name in os.listdir(dir_fd)  # noqa: PTH208  # pathlib cannot list a dir_fd
                if _ID_PATTERN.fullmatch(name) and name not in kept
            }
            for name in sorted(orphans | expired):
                try:
                    status = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
                    if not stat.S_ISREG(status.st_mode):
                        skipped.append(name)
                        continue
                    os.unlink(name, dir_fd=dir_fd)
                except FileNotFoundError:
                    continue
                except OSError:
                    skipped.append(name)
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        return skipped


def _require_valid_name(name: str) -> None:
    """Refuse any name that is not an artifact ID before it can reach a path."""
    if not _ID_PATTERN.fullmatch(name):
        raise ArtifactIntegrityError(
            f"stored artifact ID {name!r} is not a valid artifact ID; the database row is "
            "corrupt or was tampered with",
            {"artifact_id": name},
        )


def _require_private(root: Path, mode: int) -> None:
    if mode & 0o077:
        raise ArtifactRejectedError(
            f"artifact root {root} has mode {stat.S_IMODE(mode):04o}; it must not be "
            "accessible to group or others (chmod 700)",
            {"root": str(root)},
        )


def _require_outside_worktree(root: Path) -> None:
    worktree = enclosing_worktree(root)
    if worktree is not None:
        raise ArtifactRejectedError(
            f"artifact root {root} is inside the git worktree {worktree}; "
            "choose a directory outside every worktree",
            {"root": str(root), "worktree": str(worktree)},
        )
