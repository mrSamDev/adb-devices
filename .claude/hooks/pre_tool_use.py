#!/usr/bin/env python3
"""Claude Code PreToolUse hook.

Blocks (exit 2, message to the agent):
  * Edit/Write outside the active work package's owned paths, in contracts/, in
    another worktree, or outside this worktree (temp dirs excepted).
  * Edit/Write of files that would introduce shell=True, os.system, eval/exec.
  * Bash commands that are destructive, bypass hooks (-n, --no-verify, SKIP=,
    core.hooksPath, DF_WP=), or drive a phone with adb directly.

Fails closed: malformed input or any error in the hook blocks the call.

These guards are advisory. An agent with a shell can get around local hooks; the
CI ownership check on the PR diff is the real control.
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
HOOK_BYPASS = "do not bypass hooks"
ADB_DEVICE_VERBS = (
    "shell|exec-out|exec-in|push|pull|install(?:-multiple)?|uninstall|reboot|root|unroot"
    "|remount|tcpip|usb|forward|reverse|sideload|disable-verity|enable-verity|emu"
)
BASH_BLOCK = [
    (re.compile(r"git\s+push\b.*(--force|-f\b)"), "force-push is not allowed"),
    (re.compile(r"--no-verify|--no-gpg-sign"), HOOK_BYPASS),
    (
        re.compile(r"\bgit\b[^;&|\n]*\bcommit\b[^;&|\n]*\s-[a-zA-Z]*n[a-zA-Z]*(?=\s|$)"),
        f"{HOOK_BYPASS}: git commit -n skips pre-commit",
    ),
    (re.compile(r"\bSKIP="), f"{HOOK_BYPASS}: SKIP= disables pre-commit hooks"),
    (re.compile(r"core\.hookspath", re.IGNORECASE), f"{HOOK_BYPASS}: core.hooksPath"),
    (re.compile(r"\bDF_WP="), f"{HOOK_BYPASS}: DF_WP= would change the active WP"),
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
        # adb only in command position (start, after ; & | ( ` or $( ), optionally with
        # a path and global options, so `grep "adb shell"` or a commit message pass.
        re.compile(
            r"(?:^|[;&|(`]|\$\()\s*(?:\S*/)?adb(?:\s+-[a-zA-Z]+(?:\s+(?!-)\S+)?)*\s+"
            rf"(?:{ADB_DEVICE_VERBS})\b"
        ),
        "agents must not drive adb directly; go through the farm",
    ),
]
EDIT_TOOLS = frozenset({"Edit", "Write", "MultiEdit", "NotebookEdit"})


def _str_field(mapping: dict[str, object], key: str) -> str:
    value = mapping.get(key, "")
    if not isinstance(value, str):
        raise TypeError(f"tool_input.{key} must be a string, got {type(value).__name__}")
    return value


def edit_violation(inp: dict[str, object]) -> str | None:
    path = _str_field(inp, "file_path") or _str_field(inp, "notebook_path")
    if not path:
        raise ValueError("edit event has no file_path")
    if reason := wp_guard.check(path):
        return reason
    guard_dirs = (
        str(wp_guard.ROOT / "tools") + "/",
        str(wp_guard.ROOT / ".claude/hooks") + "/",
    )
    if not path.endswith(".py") or path.startswith(guard_dirs):
        return None
    edits = inp.get("edits", [])
    if not isinstance(edits, list) or not all(isinstance(e, dict) for e in edits):
        raise TypeError("tool_input.edits must be a list of objects")
    text = _str_field(inp, "content") or _str_field(inp, "new_string")
    text += "".join(_str_field(e, "new_string") for e in edits)
    return next((why for rx, why in FORBIDDEN_CONTENT if rx.search(text)), None)


def bash_violation(command: str) -> str | None:
    return next((why for rx, why in BASH_BLOCK if rx.search(command)), None)


def review(event: object) -> str | None:
    if not isinstance(event, dict):
        raise TypeError("hook event must be a JSON object")
    tool = event.get("tool_name", "")
    inp = event.get("tool_input", {})
    if not isinstance(inp, dict):
        raise TypeError("tool_input must be a JSON object")
    if tool in EDIT_TOOLS:
        return edit_violation(inp)
    if tool == "Bash":
        return bash_violation(_str_field(inp, "command"))
    return None


def deny(msg: str) -> None:
    print(f"BLOCKED: {msg}", file=sys.stderr)
    sys.exit(2)


def main() -> None:
    try:
        reason = review(json.load(sys.stdin))
    except Exception as err:  # noqa: BLE001  # any hook failure must block, not allow
        deny(f"hook error, failing closed: {err!r}")
        return
    if reason:
        deny(reason)
    sys.exit(0)


if __name__ == "__main__":
    main()
