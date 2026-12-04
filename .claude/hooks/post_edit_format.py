#!/usr/bin/env python3
"""Claude Code PostToolUse hook: auto-format edited Python files with ruff (best effort)."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys


def main() -> None:
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return
    path = (event.get("tool_input") or {}).get("file_path", "")
    if not path.endswith(".py") or not shutil.which("uv"):
        return
    for args in (["ruff", "format", path], ["ruff", "check", "--fix", "--quiet", path]):
        subprocess.run(  # noqa: S603 - fixed argv, no shell
            ["uv", "run", "--quiet", *args],  # noqa: S607
            check=False,
            capture_output=True,
            timeout=60,
        )


if __name__ == "__main__":
    main()
