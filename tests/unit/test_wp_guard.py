from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import wp_guard

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "path",
    [
        "src/devicefarm/adb/../contracts/errors.py",
        "src/devicefarm/adb/./../scheduling/x.py",
        str(wp_guard.ROOT / "src/devicefarm/adb/../contracts/errors.py"),
    ],
)
def test_traversal_out_of_owned_paths_is_denied(path: str) -> None:
    assert wp_guard.check(path, "03") is not None


def test_owned_path_is_allowed_relative_and_absolute() -> None:
    assert wp_guard.check("src/devicefarm/adb/client.py", "03") is None
    assert wp_guard.check(str(wp_guard.ROOT / "src/devicefarm/adb/client.py"), "03") is None


def test_paths_outside_the_repo_are_denied_even_for_wp01() -> None:
    reason = wp_guard.check("/home/someone/other-checkout/src/x.py", "01")
    assert reason is not None
    assert "outside this worktree" in reason


def test_other_worktrees_are_denied(monkeypatch: pytest.MonkeyPatch) -> None:
    other = Path(tempfile.gettempdir()) / "df-wp02"
    monkeypatch.setattr(wp_guard, "worktrees", lambda: [wp_guard.ROOT, other])
    reason = wp_guard.check(str(other / "src/devicefarm/adb/x.py"), "01")
    assert reason is not None
    assert "another worktree" in reason


def test_temp_dir_is_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wp_guard, "worktrees", lambda: [wp_guard.ROOT])
    scratch = Path(tempfile.gettempdir()) / "claude-1000" / "scratchpad" / "notes.txt"
    assert wp_guard.check(str(scratch), "03") is None


def test_df_wp_cannot_override_the_branch_wp(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(wp_guard, "current_branch", lambda: "wp/03-discovery")
    monkeypatch.setenv("DF_WP", "01")
    assert wp_guard.active_wp() == "03"


def test_df_wp_applies_only_without_a_wp_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    # CI checks out a detached HEAD and passes the PR branch's WP in DF_WP.
    monkeypatch.setattr(wp_guard, "current_branch", lambda: "")
    monkeypatch.setenv("DF_WP", "4")
    assert wp_guard.active_wp() == "04"
    monkeypatch.setattr(wp_guard, "current_branch", lambda: "architect/bootstrap")
    assert wp_guard.active_wp() == "01"


def test_git_dir_is_denied() -> None:
    assert wp_guard.check(".git/hooks/pre-commit", "01") is not None
