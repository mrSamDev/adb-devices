"""Bounded subprocess execution for the build framework.

TODO(WP-03): `adb/runner.py` is the project's designated subprocess entry point and
was not on main when this was written. Merge the two once it lands.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from collections.abc import Sequence
from dataclasses import dataclass
from typing import cast


class ProcessTimeout(Exception):  # noqa: N818  # internal signal, converted to BuildTimeout
    """The process outlived its timeout and its process group was killed."""


@dataclass(frozen=True, slots=True)
class ProcessResult:
    """Exit status and combined stdout/stderr of a finished process.

    The output keeps its first `max_output_bytes`, not the tail.
    """

    returncode: int
    output: bytes


async def _drain(stream: asyncio.StreamReader, limit: int) -> bytes:
    """Read to EOF but keep only the first `limit` bytes, so a chatty child cannot block."""
    kept = bytearray()
    while chunk := await stream.read(65536):
        kept += chunk[: max(0, limit - len(kept))]
    return bytes(kept)


async def run_process(
    argv: Sequence[str], timeout_seconds: float, max_output_bytes: int
) -> ProcessResult:
    """Run `argv` (never a shell) in its own process group with a hard timeout.

    The whole group is killed on timeout or cancellation, so grandchildren die too.

    Raises:
        ProcessTimeout: `timeout_seconds` elapsed.
    """
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=True,
    )
    stdout = cast(asyncio.StreamReader, proc.stdout)  # PIPE was requested above
    try:
        async with asyncio.timeout(timeout_seconds):
            output = await _drain(stdout, max_output_bytes)
            returncode = await proc.wait()
    except TimeoutError as err:
        raise ProcessTimeout(f"{argv[0]} exceeded {timeout_seconds}s") from err
    finally:
        if proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()
    return ProcessResult(returncode=returncode, output=output)
