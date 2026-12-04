"""Pre-commit: project-specific forbidden patterns that ruff/bandit don't express.

Usage: python tools/check_forbidden.py FILE...
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

PY_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"shell\s*=\s*True"), "shell=True is forbidden"),
    (re.compile(r"create_subprocess_shell"), "shell subprocess is forbidden"),
    (re.compile(r"except\s*(Exception)?\s*:\s*\n\s*pass\b"), "swallowed exception"),
    (
        re.compile(r"except\s+(asyncio\.)?CancelledError\s*:\s*\n\s*(pass|return)\b"),
        "CancelledError swallowed",
    ),
    (re.compile(r"\bTODO\b(?!\(WP-\d{2}\))"), "TODO must reference a WP: TODO(WP-NN)"),
    (re.compile(r"#\s*type:\s*ignore(?!\[)"), "type: ignore needs an error code"),
    (re.compile(r"\btime\.sleep\("), "blocking sleep; use the Clock / asyncio"),
]
SRC_ONLY_RULES: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"\b(def|async def)\s+\w*(raw|adb)_?(shell|command|exec)\w*\s*\("),
        "no tool/endpoint may accept raw shell/ADB commands",
    ),
    (
        re.compile(r"\b(com\.mysewnet|com\.creativate|SM-A3[56]6[A-Z0-9]+)\b"),
        "hardcoded package ID / device model; use config",
    ),
]
REPORT_RULES: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"(?im)^.*hardware.*\b(passed|verified|\[x\])"),
        "agents may not report hardware tests as passed; use 'not run'",
    ),
]
EXEMPT_PREFIXES = ("tools/", ".claude/hooks/")


def scan(path: Path) -> list[str]:
    rel = path.as_posix()
    if rel.startswith(EXEMPT_PREFIXES):
        return []
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []
    rules: list[tuple[re.Pattern[str], str]] = []
    if path.suffix == ".py":
        rules += PY_RULES
        if rel.startswith("src/"):
            rules += SRC_ONLY_RULES
    if re.match(r"docs/reports/WP-\d{2}\.md$", rel):
        rules += REPORT_RULES
    errors = []
    for rx, why in rules:
        for m in rx.finditer(text):
            line = text.count("\n", 0, m.start()) + 1
            errors.append(f"{rel}:{line}: {why}")
    return errors


def main(argv: list[str]) -> int:
    errors = [e for f in argv for e in scan(Path(f))]
    for e in errors:
        print(e, file=sys.stderr)
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
