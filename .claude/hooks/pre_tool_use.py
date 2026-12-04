#!/usr/bin/env python3
"""Claude Code PreToolUse hook.

Blocks (exit 2, message to the agent):
  * Edit/Write outside the active work package's owned paths or in contracts/.
  * Edit/Write of files that would introduce shell=True, os.system, raw-ADB tools.
  * Bash commands that are destructive or bypass the safety rails
    (git push --force, --no-verify, rm -rf outside tmp, writing to .git, adb shell
    typed directly against a phone from an agent session).
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "tools"))
import wp_guard

FORBIDDEN_CONTENT = [
    (
        re.compile(r"shell\s*=\s*True"),
        "shell=True is forbidden; use adb/runner.py (create_subprocess_exec)",
    ),
    (re.compile(r"\bos\.(system|popen)\("), "os.system/os.popen are forbidden"),
    (
        re.compile(r"create_subprocess_shell|subprocess\.getoutput"),
        "shell-based subprocess APIs are forbidden",
    ),
    (re.compile(r"\b(eval|exec)\("), "eval/exec are forbidden"),
]
BASH_BLOCK = [
    (re.compile(r"git\s+push\b.*(--force|-f\b)"), "force-push is not allowed"),
    (re.compile(r"--no-verify|--no-gpg-sign"), "do not bypass pre-commit hooks"),
    (
        re.compile(r"git\s+(reset\s+--hard|clean\s+-[a-z]*f)"),
        "destructive git command; ask the Integrator",
    ),
    (re.compile(r"\brm\s+-[a-z]*r[a-z]*f?\s+(/|~|\$HOME|\.\.?)(\s|$)"), "dangerous rm"),
    (
        re.compile(r"\bgit\s+merge\b|\bgh\s+pr\s+merge\b"),
        "agents never merge; the Integrator merges",
    ),
    (
        re.compile(r"pytest\b.*-m\s+[\"']?hardware"),
        "hardware tests are human-only; mark them 'not run'",
    ),
    (re.compile(r"\bcurl\b.*\|\s*(ba)?sh"), "never pipe downloads to a shell"),
    (
        re.compile(r"\badb\b[^|;&]*\b(shell|exec-out|push|pull|reboot|root)\b"),
        "agents must not drive adb directly; go through the farm",
    ),
]


def deny(msg: str) -> None:
    print(f"BLOCKED: {msg}", file=sys.stderr)
    sys.exit(2)


def main() -> None:
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return
    tool = event.get("tool_name", "")
    inp = event.get("tool_input", {}) or {}

    if tool in {"Edit", "Write", "MultiEdit", "NotebookEdit"}:
        path = inp.get("file_path") or inp.get("notebook_path") or ""
        if reason := wp_guard.check(path):
            deny(reason)
        guard_dirs = (
            str(wp_guard.ROOT / "tools") + "/",
            str(wp_guard.ROOT / ".claude/hooks") + "/",
        )
        if path.endswith(".py") and not path.startswith(guard_dirs):
            text = inp.get("content") or inp.get("new_string") or ""
            text += "".join(e.get("new_string", "") for e in inp.get("edits", []))
            for rx, why in FORBIDDEN_CONTENT:
                if rx.search(text):
                    deny(why)
    elif tool == "Bash":
        cmd = inp.get("command", "")
        for rx, why in BASH_BLOCK:
            if rx.search(cmd):
                deny(why)


if __name__ == "__main__":
    main()
