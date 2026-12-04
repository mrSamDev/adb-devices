"""Path confinement for worktrees, output directories and config-supplied file names."""

from __future__ import annotations

import re
import stat
from pathlib import Path
from typing import Final

from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.contracts.ids import BuildId

_BUILD_ID: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def resolve_within(path: Path, allowed_root: Path, what: str) -> Path:
    """Resolve `path` (following symlinks) and require it to stay under `allowed_root`.

    Resolving first is what rejects a symlink inside the root that points outside it;
    a purely lexical check would accept it.

    Args:
        path: Candidate path, absolute or relative to the current directory.
        allowed_root: Directory the result must live under.
        what: Name of the value for the error message, e.g. "worktree".

    Raises:
        ConfigInvalid: The resolved path is outside `allowed_root`.
    """
    resolved = path.resolve()
    root = allowed_root.resolve()
    if not resolved.is_relative_to(root):
        raise ConfigInvalid(
            f"{what} resolves outside the allowed root; use a path under {root}",
            {"field": what, "path": str(path), "resolved": str(resolved), "root": str(root)},
        )
    return resolved


def ensure_disjoint(worktree: Path, output_dir: Path) -> None:
    """Require resolved `worktree` and `output_dir` not to contain one another.

    Artifacts must never land inside a worktree, and a worktree inside the output
    directory would let a build write into its own source mount.

    Raises:
        ConfigInvalid: One path is the same as, or inside, the other.
    """
    if worktree.is_relative_to(output_dir) or output_dir.is_relative_to(worktree):
        raise ConfigInvalid(
            "output_dir and worktree must not overlap; pick an output dir outside the worktree",
            {"worktree": str(worktree), "output_dir": str(output_dir)},
        )


def validate_build_id(build_id: BuildId) -> None:
    """Require a build ID that is safe as a directory name and a container name.

    Raises:
        ConfigInvalid: The ID contains a path separator, whitespace or other unsafe text.
    """
    if not _BUILD_ID.fullmatch(build_id):
        raise ConfigInvalid(
            "build_id must be letters, digits, '_', '.', '-' and start with a letter or digit",
            {"field": "build_id", "build_id": build_id[:100]},
        )


def require_private_root(path: Path, owner_uid: int) -> None:
    """Require `path` to be private to `owner_uid` and its ancestors not to be swappable.

    The root itself must not be group/other-writable at all, sticky or not. Ancestors
    may be sticky world-writable (`/tmp`), because the sticky bit stops other users
    renaming our entries there; any other group/other-writable ancestor would let them
    replace a path component between our check and our use.

    Raises:
        ConfigInvalid: `path` is not owned by `owner_uid` or is writable by others, or an
            ancestor is writable by others (and not sticky) or owned by another non-root
            user.
    """
    resolved = path.resolve()
    if resolved.stat().st_uid != owner_uid:
        raise ConfigInvalid(
            f"{resolved} must be owned by the farm user (uid {owner_uid}); chown it",
            {"path": str(resolved), "directory": str(resolved)},
        )
    for directory in (resolved, *resolved.parents):
        info = directory.stat()
        writable_by_others = info.st_mode & (stat.S_IWGRP | stat.S_IWOTH)
        exempt = directory != resolved and info.st_mode & stat.S_ISVTX
        if writable_by_others and not exempt:
            raise ConfigInvalid(
                f"{directory} is group/other-writable; run chmod go-w on it",
                {"path": str(resolved), "directory": str(directory)},
            )
        if info.st_uid not in (owner_uid, 0):
            raise ConfigInvalid(
                f"{directory} is owned by another user; fix ownership of {resolved}",
                {"path": str(resolved), "directory": str(directory)},
            )
