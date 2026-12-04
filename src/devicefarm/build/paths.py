"""Path confinement for worktrees, output directories and config-supplied file names."""

from __future__ import annotations

import re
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
