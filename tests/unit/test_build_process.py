import asyncio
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


async def read_until_every_writer_exits(fd: int) -> bytes:
    """Read a FIFO to EOF, which only happens once every process holding it open is dead.

    Unlike polling /proc or `os.kill(pid, 0)`, this needs no sleep, works on macOS, and does not
    race with a SIGKILL that has been sent but not yet delivered.
    """
    loop = asyncio.get_running_loop()
    readable = asyncio.Event()
    received = bytearray()
    loop.add_reader(fd, readable.set)
    try:
        async with asyncio.timeout(10):
            while True:
                await readable.wait()
                readable.clear()
                try:
                    chunk = os.read(fd, 64)
                except BlockingIOError:
                    continue
                if not chunk:
                    return bytes(received)
                received += chunk
    finally:
        loop.remove_reader(fd)


async def test_timeout_kills_grandchildren_too(tmp_path: Path) -> None:
    fifo = tmp_path / "grandchild.fifo"
    os.mkfifo(fifo)
    reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    # The grandchild holds the FIFO's write end for as long as it lives.
    grandchild = (
        "import os, sys, threading\n"
        "fd = os.open(sys.argv[1], os.O_WRONLY)\n"
        "os.write(fd, b'up')\n"
        "threading.Event().wait()\n"
    )
    script = (
        "import subprocess, sys, threading\n"
        f"subprocess.Popen([sys.executable, '-c', {grandchild!r}, {str(fifo)!r}])\n"
        "threading.Event().wait()\n"
    )
    try:
        with pytest.raises(ProcessTimeout):
            await run_process([sys.executable, "-c", script], 2, 1000)
        assert await read_until_every_writer_exits(reader) == b"up"
    finally:
        os.close(reader)
