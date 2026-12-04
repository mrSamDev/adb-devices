from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.unit


def _owned_dirs() -> list[str]:
    config = json.loads((ROOT / ".devicefarm-ownership.json").read_text())
    owned = [p for spec in config["wps"].values() for p in spec["owns"]]
    owned += config["always_allowed"] + config["frozen"]
    return sorted({p for p in owned if p.endswith("/")})


def _ignored(paths: list[str]) -> list[str]:
    git = shutil.which("git")
    assert git is not None
    out = subprocess.run(  # noqa: S603  # fixed git argv in a test
        [git, "check-ignore", "--no-index", "--verbose", "--stdin"],
        cwd=ROOT,
        input="\n".join(paths),
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    return out.stdout.splitlines()


def test_no_owned_directory_is_gitignored() -> None:
    dirs = _owned_dirs()
    assert "src/devicefarm/artifacts/" in dirs
    probes = [f"{d}probe.py" for d in dirs] + [f"{d}sub/probe.py" for d in dirs]
    assert _ignored(probes) == []


def test_root_level_outputs_are_still_ignored() -> None:
    # Sanity check that check-ignore works here, so the empty result above means something.
    hits = _ignored(["artifacts/x.png", "build/x", "dist/x.whl", "samples/a/build/x.apk"])
    assert len(hits) == 4
