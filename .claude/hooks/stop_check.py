#!/usr/bin/env python3
"""Claude Code Stop hook: a builder may not finish without a WP report.

Skips when not on a wp/NN-* branch, or when stop_hook_active is set (avoids loops).
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tools"))
import wp_guard  # noqa: E402


def main() -> None:
    try:
        event = json.load(sys.stdin)
    except json.JSONDecodeError:
        return
    if event.get("stop_hook_active"):
        return
    wp = wp_guard.active_wp()
    if wp is None or wp in {"00", "01", "13"}:
        return
    report = ROOT / "docs" / "reports" / f"WP-{wp}.md"
    if not report.exists():
        return  # still working; the report is required only at PR time (see /finish-wp)
    text = report.read_text()
    for section in (
        "## Built",
        "## Faked",
        "## Open issues",
        "## Contract requests",
        "## Hardware status",
    ):
        if section not in text:
            print(f"docs/reports/WP-{wp}.md is missing section '{section}'", file=sys.stderr)
            sys.exit(2)


if __name__ == "__main__":
    main()
