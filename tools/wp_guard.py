"""Work-package path guard.

Shared by the Claude Code PreToolUse hook and the pre-commit hook so both
enforce the same ownership rules from `.devicefarm-ownership.json`.

The active WP comes from the branch name `wp/NN-slug`, or the `DF_WP`
environment variable. Branches `architect/*` act as WP01. Any other branch
(e.g. main) may not edit frozen paths.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = ROOT / ".devicefarm-ownership.json"
BRANCH_RE = re.compile(r"^wp/(\d{2})-")


def load_config() -> dict:
    return json.loads(CONFIG.read_text())


def current_branch() -> str:
    try:
        out = subprocess.run(
            ["git", "branch", "--show-current"],  # noqa: S607
            cwd=ROOT,
            capture_output=True,
            text=True,
            check=False,
            timeout=5,
        )
        return out.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def active_wp() -> str | None:
    env = os.environ.get("DF_WP")
    if env:
        return env.zfill(2)
    branch = current_branch()
    if branch.startswith("architect/"):
        return "01"
    m = BRANCH_RE.match(branch)
    return m.group(1) if m else None


def _rel(path: str | Path) -> str:
    p = Path(path)
    if p.is_absolute():
        try:
            p = p.resolve().relative_to(ROOT)
        except ValueError:
            return str(p)  # outside the repo: caller decides
    return p.as_posix()


def _matches(rel: str, prefix: str) -> bool:
    return rel == prefix or (prefix.endswith("/") and rel.startswith(prefix))


def check(path: str | Path, wp: str | None = None) -> str | None:  # noqa: PLR0911  # one return per rule, in precedence order
    """Return None if editing `path` is allowed, else a human-readable reason."""
    cfg = load_config()
    wp = wp or active_wp()
    rel = _rel(path)

    if rel.startswith("/") or rel.startswith(".."):
        return None  # outside this repo; not our concern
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
            f"got '{current_branch() or 'detached'}'). Set DF_WP=NN to override."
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


def main(argv: list[str]) -> int:
    """CLI used by pre-commit: pass staged file paths."""
    failures = [(f, r) for f in argv if (r := check(f))]
    for f, reason in failures:
        print(f"[wp-guard] {f}: {reason}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
