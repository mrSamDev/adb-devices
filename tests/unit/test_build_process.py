import os
import sys
from pathlib import Path

import pytest

from devicefarm.build.process import ProcessTimeout, run_process

pytestmark = pytest.mark.integration


async def test_captures_output_and_exit_code() -> None:
    result = await run_process(
        [
            sys.executable,
            "-c",
            "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)",
        ],
        10,
        1000,
    )
    assert result.returncode == 3
    assert set(result.output.split()) == {b"out", b"err"}


async def test_output_is_bounded_without_blocking_the_child() -> None:
    result = await run_process([sys.executable, "-c", "print('x' * 1_000_000)"], 10, 100)
    assert result.returncode == 0
    assert result.output == b"x" * 100


async def test_timeout_kills_grandchildren_too(tmp_path: Path) -> None:
    pidfile = tmp_path / "grandchild.pid"
    script = (
        "import subprocess, sys, threading\n"
        "wait = 'import threading; threading.Event().wait()'\n"
        "p = subprocess.Popen([sys.executable, '-c', wait])\n"
        f"open({str(pidfile)!r}, 'w').write(str(p.pid))\n"
        "threading.Event().wait()\n"
    )
    with pytest.raises(ProcessTimeout):
        await run_process([sys.executable, "-c", script], 1, 1000)
    grandchild = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(grandchild, 0)
