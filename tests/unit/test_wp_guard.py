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
    # `worktrees()` yields resolved paths, so the fake must be resolved too; on macOS the
    # temp dir is reached through a symlink and an unresolved fake would not match.
    other = (Path(tempfile.gettempdir()) / "df-wp02").resolve()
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


def _changed(monkeypatch: pytest.MonkeyPatch, wp: str, files: list[str]) -> None:
    monkeypatch.setattr(wp_guard, "active_wp", lambda: wp)
    monkeypatch.setattr(wp_guard, "changed_files", lambda: files)


def test_without_arguments_only_changed_files_are_checked(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # src/devicefarm/testing/fakes/ exists in the repo but is unchanged, so it is ignored.
    _changed(monkeypatch, "04", ["src/devicefarm/scheduling/leases.py", "tests/unit/t.py"])
    assert wp_guard.main([]) == 0
    assert capsys.readouterr().err == ""


def test_unowned_changed_file_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _changed(monkeypatch, "04", ["src/devicefarm/scheduling/x.py", "src/devicefarm/adb/x.py"])
    assert wp_guard.main([]) == 1
    err = capsys.readouterr().err
    assert "src/devicefarm/adb/x.py" in err
    assert "scheduling/x.py:" not in err


def test_changed_frozen_contract_fails(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _changed(monkeypatch, "04", ["src/devicefarm/contracts/models.py"])
    assert wp_guard.main([]) == 1
    assert "frozen" in capsys.readouterr().err


def test_explicit_files_are_still_checked_as_given(monkeypatch: pytest.MonkeyPatch) -> None:
    # CI passes the PR's changed files explicitly; that mode must not consult git.
    monkeypatch.setattr(wp_guard, "active_wp", lambda: "04")
    monkeypatch.setattr(wp_guard, "changed_files", lambda: pytest.fail("git consulted"))
    assert wp_guard.main(["src/devicefarm/adb/x.py"]) == 1
    assert wp_guard.main(["src/devicefarm/scheduling/x.py"]) == 0


def test_changed_files_unions_branch_staged_and_unstaged(monkeypatch: pytest.MonkeyPatch) -> None:
    outputs = {
        ("rev-parse", "--verify", "--quiet", "main"): ["abc"],
        ("diff", "--name-only", "main...HEAD"): ["a.py", "b.py"],
        ("diff", "--name-only", "--cached"): ["b.py", "c.py"],
        ("diff", "--name-only"): ["d.py"],
        ("ls-files", "--others", "--exclude-standard"): ["e.py"],
    }
    monkeypatch.setattr(wp_guard, "_git_lines", lambda *args: outputs.get(args, []))
    assert wp_guard.changed_files() == ["a.py", "b.py", "c.py", "d.py", "e.py"]


def test_changed_files_falls_back_to_origin_main(monkeypatch: pytest.MonkeyPatch) -> None:
    outputs = {
        ("rev-parse", "--verify", "--quiet", "origin/main"): ["abc"],
        ("diff", "--name-only", "origin/main...HEAD"): ["a.py"],
    }
    monkeypatch.setattr(wp_guard, "_git_lines", lambda *args: outputs.get(args, []))
    assert wp_guard.changed_files() == ["a.py"]


def test_changed_files_without_a_base_branch_fails_loudly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(wp_guard, "_git_lines", lambda *args: [])
    with pytest.raises(SystemExit, match="main"):
        wp_guard.changed_files()
