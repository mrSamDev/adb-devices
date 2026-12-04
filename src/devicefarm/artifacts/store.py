"""SQLite-backed ArtifactStore writing content to a directory outside any git worktree.

Evidence must survive `git clean` and branch switches and must never be committed, so the
store refuses a root that sits inside a worktree. Files are named by artifact ID only;
no caller-supplied string becomes part of a path.
"""

from __future__ import annotations

import asyncio
import hashlib
import itertools
import os
import sqlite3
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import ClassVar

import aiosqlite

from devicefarm.contracts.errors import ArtifactNotFound, DeviceFarmError
from devicefarm.contracts.ids import ArtifactId, BuildId, SessionId
from devicefarm.contracts.models import ArtifactMeta, ArtifactRecord
from devicefarm.contracts.protocols import Clock
from devicefarm.contracts.states import ArtifactKind

# Kinds absent from the mapping are kept until removed by hand.
type RetentionPolicy = Mapping[ArtifactKind, timedelta]


class ArtifactRejectedError(DeviceFarmError):
    """The store refused the root or the artifact (unknown build or session, unsafe path)."""

    code: ClassVar[str] = "artifact_rejected"


class ArtifactIntegrityError(DeviceFarmError):
    """Stored content is missing, escaped the root, or no longer matches its checksum."""

    code: ClassVar[str] = "artifact_integrity"


def _enclosing_worktree(path: Path) -> Path | None:
    for candidate in (path, *path.parents):
        if (candidate / ".git").exists():
            return candidate
    return None


class SqliteArtifactStore:
    """Immutable evidence store: one file per artifact plus a row in `artifacts`.

    Args:
        conn: Migrated database connection.
        root: Directory for content; created if absent. Must not be inside a git worktree.
        clock: Source of `created_at` and of retention decisions.
        retention: How long each kind is kept.
    """

    def __init__(
        self, conn: aiosqlite.Connection, root: Path, clock: Clock, retention: RetentionPolicy
    ) -> None:
        resolved = root.resolve()
        worktree = _enclosing_worktree(resolved)
        if worktree is not None:
            raise ArtifactRejectedError(
                f"artifact root {resolved} is inside the git worktree {worktree}; "
                "choose a directory outside every worktree",
                {"root": str(resolved), "worktree": str(worktree)},
            )
        resolved.mkdir(parents=True, exist_ok=True)
        self._conn = conn
        self._root = resolved
        self._clock = clock
        self._retention = retention
        self._sequence = itertools.count(1)

    async def put(self, content: bytes, meta: ArtifactMeta) -> ArtifactRecord:
        """Store `content`; the row and file are committed together or not at all.

        Raises:
            ArtifactRejectedError: `meta` names a build or session that is not registered.
        """
        created_at = self._clock.now()
        artifact_id = ArtifactId(f"art-{created_at:%Y%m%dT%H%M%S}-{next(self._sequence):05d}")
        record = ArtifactRecord(
            id=artifact_id,
            meta=meta,
            sha256=hashlib.sha256(content).hexdigest(),
            size_bytes=len(content),
            created_at=created_at,
        )
        try:
            await self._conn.execute(
                "INSERT INTO artifacts (id, kind, media_type, path, sha256, size_bytes,"
                " build_id, commit_sha, session_id, label, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    artifact_id,
                    meta.kind.value,
                    meta.media_type,
                    artifact_id,
                    record.sha256,
                    record.size_bytes,
                    meta.build_id,
                    meta.commit_sha,
                    meta.session_id,
                    meta.label,
                    created_at.isoformat(),
                ),
            )
            await asyncio.to_thread(_write_new, self._root / artifact_id, content)
            await self._conn.commit()
        except sqlite3.IntegrityError as err:
            await self._conn.rollback()
            raise ArtifactRejectedError(
                f"artifact refused: build {meta.build_id} or session {meta.session_id} "
                "is unknown; register the build before storing evidence",
                {"build_id": meta.build_id, "session_id": meta.session_id},
            ) from err
        except BaseException:
            await self._conn.rollback()
            (self._root / artifact_id).unlink(missing_ok=True)
            raise
        return record

    async def get(self, artifact_id: ArtifactId) -> bytes:
        """Return content after re-verifying its checksum and location.

        Raises:
            ArtifactNotFound: No such artifact.
            ArtifactIntegrityError: Content changed or its path leaves the root.
        """
        record = await self.record(artifact_id)
        path = await self._path_of(artifact_id)
        content = await asyncio.to_thread(path.read_bytes)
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

    async def purge_expired(self) -> list[ArtifactId]:
        """Delete artifacts older than their kind's retention; return the removed IDs."""
        now = self._clock.now()
        async with self._conn.execute("SELECT id, kind, created_at FROM artifacts") as cur:
            rows = await cur.fetchall()
        expired = [
            ArtifactId(artifact_id)
            for artifact_id, kind, created in rows
            if (keep := self._retention.get(ArtifactKind(kind))) is not None
            and datetime.fromisoformat(created) + keep <= now
        ]
        for artifact_id in expired:
            await self._conn.execute("DELETE FROM artifacts WHERE id = ?", (artifact_id,))
        await self._conn.commit()
        for artifact_id in expired:
            await asyncio.to_thread((self._root / artifact_id).unlink, missing_ok=True)
        return expired

    async def _path_of(self, artifact_id: ArtifactId) -> Path:
        async with self._conn.execute(
            "SELECT path FROM artifacts WHERE id = ?", (artifact_id,)
        ) as cur:
            row = await cur.fetchone()
        if row is None:
            raise ArtifactNotFound(
                f"artifact {artifact_id} does not exist", {"artifact_id": artifact_id}
            )
        stored = self._root / str(row[0])
        # resolve() follows symlinks, so a link out of the root fails is_relative_to.
        if not stored.resolve().is_relative_to(self._root) or stored.is_symlink():
            raise ArtifactIntegrityError(
                f"artifact {artifact_id} resolves outside the artifact root",
                {"artifact_id": artifact_id},
            )
        return stored


def _write_new(path: Path, content: bytes) -> None:
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(content)
