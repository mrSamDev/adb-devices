import os
from pathlib import Path

import pytest

from devicefarm.build.paths import ensure_disjoint, require_private_root, resolve_within
from devicefarm.contracts.errors import ConfigInvalid

pytestmark = pytest.mark.unit


def test_path_inside_root_is_resolved(tmp_path: Path) -> None:
    (tmp_path / "wt").mkdir()
    assert resolve_within(tmp_path / "wt" / ".." / "wt", tmp_path, "worktree") == tmp_path / "wt"


def test_path_outside_root_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(ConfigInvalid) as err:
        resolve_within(tmp_path / "other", root, "worktree")
    assert err.value.details["field"] == "worktree"


def test_dotdot_escape_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    with pytest.raises(ConfigInvalid):
        resolve_within(root / ".." / "x", root, "worktree")


def test_symlink_escaping_root_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (root / "link").symlink_to(outside)
    with pytest.raises(ConfigInvalid):
        resolve_within(root / "link", root, "worktree")


def test_root_prefix_sibling_is_rejected(tmp_path: Path) -> None:
    (tmp_path / "root").mkdir()
    (tmp_path / "root-evil").mkdir()
    with pytest.raises(ConfigInvalid):
        resolve_within(tmp_path / "root-evil", tmp_path / "root", "worktree")


@pytest.mark.parametrize("inner_first", [True, False])
def test_overlapping_worktree_and_output_rejected(tmp_path: Path, inner_first: bool) -> None:
    outer, inner = tmp_path, tmp_path / "in"
    first, second = (inner, outer) if inner_first else (outer, inner)
    with pytest.raises(ConfigInvalid):
        ensure_disjoint(first, second)


def test_disjoint_paths_pass(tmp_path: Path) -> None:
    ensure_disjoint(tmp_path / "a", tmp_path / "b")


def test_private_root_owned_by_caller_passes(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    require_private_root(tmp_path, os.geteuid())


def test_root_owned_by_someone_else_is_rejected(tmp_path: Path) -> None:
    tmp_path.chmod(0o700)
    with pytest.raises(ConfigInvalid):
        require_private_root(tmp_path, os.geteuid() + 1)


def test_group_writable_ancestor_is_rejected(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    root = parent / "root"
    root.mkdir(parents=True)
    root.chmod(0o700)
    parent.chmod(0o770)
    with pytest.raises(ConfigInvalid) as err:
        require_private_root(root, os.geteuid())
    assert err.value.details["directory"] == str(parent)


def test_sticky_world_writable_root_itself_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    root.chmod(0o1777)
    with pytest.raises(ConfigInvalid) as err:
        require_private_root(root, os.geteuid())
    assert err.value.details["directory"] == str(root)


def test_sticky_world_writable_ancestor_is_allowed(tmp_path: Path) -> None:
    parent = tmp_path / "parent"
    root = parent / "root"
    root.mkdir(parents=True)
    root.chmod(0o700)
    parent.chmod(0o1777)
    require_private_root(root, os.geteuid())
