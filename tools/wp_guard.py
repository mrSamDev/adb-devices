"""Work-package path guard.

Shared by the Claude Code PreToolUse hook and the pre-commit hook so both
enforce the same ownership rules from `.devicefarm-ownership.json`.

The active WP comes from the branch name `wp/NN-slug`; `architect/*` acts as WP01.
`DF_WP` is used only when the branch names no WP (CI's detached HEAD). Paths are
resolved before matching; paths outside this worktree are denied except temp dirs.

This is advisory: an agent with a shell can bypass local hooks. The CI ownership
check on the PR diff is the real control.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / ".devicefarm-ownership.json"
BRANCH_RE = re.compile(r"^wp/(\d{2})-")
TEMP_ROOT = Path(tempfile.gettempdir()).resolve()


def load_config() -> dict:
    return json.loads(CONFIG.read_text())


def current_branch() -> str:
    lines = _git_lines("branch", "--show-current")
    return lines[0].strip() if lines else ""


def _git_lines(*args: str) -> list[str]:
    try:
        out = subprocess.run(  # noqa: S603  # fixed git argv, no shell
            ["git", *args],  # noqa: S607
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return []
    return out.stdout.splitlines()


def worktrees() -> list[Path]:
    """Every checkout of this repository, from `git worktree list --porcelain`."""
    prefix = "worktree "
    return [
        Path(line.removeprefix(prefix)).resolve()
        for line in _git_lines("worktree", "list", "--porcelain")
        if line.startswith(prefix)
    ]


def active_wp() -> str | None:
    """WP from the branch; DF_WP is honoured only when the branch names none.

    CI checks out a detached HEAD, so it passes the PR branch's WP in DF_WP. A local
    session on a WP branch cannot use DF_WP to borrow another WP's paths.
    """
    branch = current_branch()
    if branch.startswith("architect/"):
        return "01"
    m = BRANCH_RE.match(branch)
    if m:
        return m.group(1)
    env = os.environ.get("DF_WP")
    return env.zfill(2) if env else None


def _outside_root_reason(resolved: Path) -> str | None:
    for tree in worktrees():
        if tree != ROOT and resolved.is_relative_to(tree):
            return f"{resolved} is in another worktree ({tree}); edit only this one."
    if resolved.is_relative_to(TEMP_ROOT):
        return None
    return f"{resolved} is outside this worktree ({ROOT}) and not a temp/scratchpad path."


def _matches(rel: str, prefix: str) -> bool:
    return rel == prefix or (prefix.endswith("/") and rel.startswith(prefix))


def check(path: str | Path, wp: str | None = None) -> str | None:  # noqa: PLR0911  # one return per rule, in precedence order
    """Return None if editing `path` is allowed, else a human-readable reason."""
    cfg = load_config()
    wp = wp or active_wp()
    # Resolve so `adb/../contracts/x.py` and symlinks are judged by where they land.
    resolved = (ROOT / Path(path)).resolve()
    if not resolved.is_relative_to(ROOT):
        return _outside_root_reason(resolved)
    rel = resolved.relative_to(ROOT).as_posix()
    if rel.startswith(".git/"):
        return "never edit .git/ directly"

    for frozen in cfg["frozen"]:
        if _matches(rel, frozen) and wp not in cfg["frozen_unless_wp"]:
            return (
                f"{rel} is frozen (contracts). Write a contract-change request in "
                "your WP report and stop; the Architect changes it in a separate PR."
            )

    if wp is None:
        return (
            f"No active work package (branch must be wp/NN-slug or architect/*; "
            f"got '{current_branch() or 'detached'}'). Ask the Integrator."
        )
    if wp in cfg["unrestricted_wps"]:
        return None
    if wp in cfg["external_wps"]:
        return f"WP{wp} lives in another repo; nothing here may be edited."

    spec = cfg["wps"].get(wp)
    if spec is None:
        return f"Unknown work package WP{wp}"

    allowed = [a.replace("{NN}", wp) for a in cfg["always_allowed"]]
    if any(_matches(rel, a) for a in allowed):
        return None
    if any(_matches(rel, e) for e in spec.get("excludes", [])):
        return f"{rel} is excluded from WP{wp} (owned by another WP)."
    if any(_matches(rel, o) for o in spec["owns"]):
        return None
    return (
        f"{rel} is outside WP{wp} ({spec['name']}) owned paths: "
        f"{', '.join(spec['owns']) or 'none'}. Stop and ask the Integrator."
    )


BASE_REFS = ("main", "origin/main")


def changed_files() -> list[str]:
    """Files this branch changes: committed since main, staged, unstaged, untracked.

    `pre-commit run --all-files` must stay passable on a WP branch, so files the
    branch never touched are not judged against its ownership.
    """
    base = next(
        (ref for ref in BASE_REFS if _git_lines("rev-parse", "--verify", "--quiet", ref)), None
    )
    if base is None:
        raise SystemExit("[wp-guard] neither main nor origin/main exists; fetch main and retry")
    names = [
        *_git_lines("diff", "--name-only", f"{base}...HEAD"),
        *_git_lines("diff", "--name-only", "--cached"),
        *_git_lines("diff", "--name-only"),
        *_git_lines("ls-files", "--others", "--exclude-standard"),
    ]
    return list(dict.fromkeys(names))


def main(argv: list[str]) -> int:
    """Check `argv` (CI passes the PR diff), or with no arguments this branch's changes."""
    files = argv or changed_files()
    failures = [(f, r) for f in files if (r := check(f))]
    for f, reason in failures:
        print(f"[wp-guard] {f}: {reason}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
