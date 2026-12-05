"""Saved paths: the `nav_paths` table and the YAML files under `navigation.paths_dir`.

Both hold the same document (`SavedPath`), so a path saved to the database can be written
out as a file and a path checked into the repo can be imported, with no second format.
`nav_paths` already carries `UNIQUE (package_id, name)`; the store relies on that
constraint rather than reading before writing, so two callers saving the same name cannot
both succeed.
"""

from __future__ import annotations

import asyncio
import sqlite3
import uuid
from pathlib import Path
from typing import ClassVar, Final

import aiosqlite
import yaml
from pydantic import ValidationError

from devicefarm.contracts.errors import DeviceFarmError
from devicefarm.contracts.models import PackageId
from devicefarm.contracts.protocols import Clock
from devicefarm.navigation.paths import SavedPath, dump_steps, load_steps

# A repo file is untrusted; the document's own bounds are inside it, this one stops the read.
MAX_PATH_YAML_BYTES: Final = 64_000


class NavPathAlreadyExistsError(DeviceFarmError):
    """A saved path with this name exists for this package."""

    code: ClassVar[str] = "nav_path_already_exists"


class NavPathNotFoundError(DeviceFarmError):
    """No saved path with this name for this package."""

    code: ClassVar[str] = "nav_path_not_found"


class SavedPathStore:
    """Reads and writes saved paths for one package at a time."""

    def __init__(self, conn: aiosqlite.Connection, clock: Clock) -> None:
        self._conn = conn
        self._clock = clock

    async def save(self, path: SavedPath) -> None:
        """Insert `path` as a new row.

        Raises:
            NavPathAlreadyExistsError: `(package_id, name)` is taken; delete it first.
        """
        try:
            await self._conn.execute(
                "INSERT INTO nav_paths (id, package_id, name, steps_json, created_at) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    f"path-{uuid.uuid4().hex}",
                    path.package_id,
                    path.name,
                    dump_steps(path.steps),
                    self._clock.now().isoformat(),
                ),
            )
        except sqlite3.IntegrityError as err:
            await self._conn.rollback()
            raise NavPathAlreadyExistsError(
                f"saved path {path.name!r} already exists for {path.package_id}; "
                "delete it before saving a new one",
                {"name": path.name, "package_id": path.package_id},
            ) from err
        await self._conn.commit()

    async def load(self, package_id: PackageId, name: str) -> SavedPath:
        """Return the stored path.

        Raises:
            NavPathNotFoundError: No such name for this package.
            ValidationError: The stored steps are not a document this version understands.
        """
        async with self._conn.execute(
            "SELECT steps_json FROM nav_paths WHERE package_id = ? AND name = ?",
            (package_id, name),
        ) as cursor:
            row = await cursor.fetchone()
        if row is None:
            raise NavPathNotFoundError(
                f"no saved path {name!r} for {package_id}; call list or save one first",
                {"name": name, "package_id": package_id},
            )
        return load_steps(row[0], name=name, package_id=package_id)

    async def list(self, package_id: PackageId) -> list[str]:
        """Return the saved names for `package_id`, sorted."""
        async with self._conn.execute(
            "SELECT name FROM nav_paths WHERE package_id = ? ORDER BY name", (package_id,)
        ) as cursor:
            return [row[0] async for row in cursor]

    async def delete(self, package_id: PackageId, name: str) -> None:
        """Remove the row.

        Raises:
            NavPathNotFoundError: No such name for this package.
        """
        cursor = await self._conn.execute(
            "DELETE FROM nav_paths WHERE package_id = ? AND name = ?", (package_id, name)
        )
        await self._conn.commit()
        if cursor.rowcount != 1:
            raise NavPathNotFoundError(
                f"no saved path {name!r} for {package_id}",
                {"name": name, "package_id": package_id},
            )


def read_path_file(file: Path) -> SavedPath:
    """Parse one saved-path YAML file.

    Raises:
        ValueError: The file is over `MAX_PATH_YAML_BYTES` or is not a saved path.
    """
    size = file.stat().st_size
    if size > MAX_PATH_YAML_BYTES:
        raise ValueError(
            f"{file.name} is {size} bytes, over the {MAX_PATH_YAML_BYTES}-byte limit for a "
            "saved path"
        )
    try:
        return SavedPath.model_validate(yaml.safe_load(file.read_text(encoding="utf-8")))
    except (yaml.YAMLError, ValidationError) as err:
        raise ValueError(f"{file.name} is not a saved path: {err}") from err


def write_path_file(file: Path, path: SavedPath) -> None:
    """Write `path` as YAML; the caller has already checked `file` is inside the paths dir."""
    file.write_text(
        yaml.safe_dump(path.model_dump(mode="json"), sort_keys=False, allow_unicode=False),
        encoding="utf-8",
    )


async def read_path_file_async(file: Path) -> SavedPath:
    """`read_path_file` off the event loop; reading a repo file is blocking I/O."""
    return await asyncio.to_thread(read_path_file, file)
