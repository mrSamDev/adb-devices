"""The only place a process is started.

Every adb call is an argv list built from an allowlisted `AdbOperation`; nothing here
accepts a shell string or an arbitrary adb subcommand.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from asyncio.subprocess import PIPE
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final, Protocol

import structlog

from devicefarm.adb.parsers import ADB_SERIAL, sanitize_text
from devicefarm.contracts.errors import AdbCommandFailed, AdbTimeout
from devicefarm.contracts.ids import AdbSerial

_log = structlog.get_logger()

# Screencaps and logcat dumps are the largest legitimate outputs.
DEFAULT_MAX_STDOUT_BYTES: Final = 32 * 1024 * 1024
DEFAULT_MAX_STDERR_BYTES: Final = 64 * 1024
REAP_TIMEOUT_SECONDS: Final = 2.0
_ERROR_STDERR_CHARS: Final = 300
# Explicit, so ANDROID_SERIAL (retargets every command) and signing/keystore variables
# in the farm's environment never reach adb.
_ENV_ALLOWED: Final = frozenset(
    {
        "PATH",
        "HOME",
        "ANDROID_ADB_SERVER_PORT",
        "ANDROID_ADB_SERVER_ADDRESS",
        "ANDROID_HOME",
        "ANDROID_SDK_ROOT",
        "ANDROID_USER_HOME",
    }
)
_READ_CHUNK_BYTES: Final = 64 * 1024


class AdbOperation(StrEnum):
    """The adb subcommands the farm may run, and no others."""

    DEVICES = "devices"
    CONNECT = "connect"
    DISCONNECT = "disconnect"
    SHELL = "shell"
    EXEC_OUT = "exec-out"
    INSTALL = "install"
    UNINSTALL = "uninstall"
    LOGCAT = "logcat"


@dataclass(frozen=True, slots=True)
class AdbCommand:
    """One adb invocation. `args` are passed verbatim as argv elements after the operation."""

    operation: AdbOperation
    args: tuple[str, ...] = ()
    serial: AdbSerial | None = None
    timeout_seconds: float = 30.0
    max_stdout_bytes: int | None = None
    """Overrides the runner's limit for this command; None keeps the runner's own.

    Only for a command whose output is legitimately unbounded (a log buffer). Everything
    else must stay bounded, because a truncated listing or XML parse would silently read
    as valid input.
    """


class CommandRunner(Protocol):
    """Runs an `AdbCommand` and returns its stdout."""

    async def run(self, command: AdbCommand) -> bytes:
        """Run `command`.

        Raises:
            AdbCommandFailed: Non-zero exit, oversized output, or adb could not start.
            AdbTimeout: The command exceeded its timeout and was killed.
        """
        ...


class _OutputTooLarge(Exception):  # noqa: N818  # internal signal, never leaves this module
    pass


class SubprocessRunner:
    """Runs adb via `create_subprocess_exec` in its own process group.

    Args:
        adb_path: The adb executable.
        max_stdout_bytes: Larger output fails the command and kills the process.
        max_stderr_bytes: Stderr beyond this is discarded.
        environ: Source for the child's environment; only PATH, HOME and a fixed list of
            ANDROID_* variables are passed on, so tokens and credentials in the farm's
            environment never reach adb.
    """

    def __init__(
        self,
        adb_path: Path,
        environ: Mapping[str, str],
        max_stdout_bytes: int = DEFAULT_MAX_STDOUT_BYTES,
        max_stderr_bytes: int = DEFAULT_MAX_STDERR_BYTES,
    ) -> None:
        self._adb_path = adb_path
        self._env = {key: value for key, value in environ.items() if key in _ENV_ALLOWED}
        self._max_stdout_bytes = max_stdout_bytes
        self._max_stderr_bytes = max_stderr_bytes

    async def run(self, command: AdbCommand) -> bytes:
        """Run `command` with its timeout; see `CommandRunner.run` for the errors."""
        argv = self._argv(command)
        details = {"operation": command.operation.value, "serial": command.serial}
        try:
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=PIPE,
                stderr=PIPE,
                start_new_session=True,
                env=self._env,
            )
        except OSError as err:
            raise AdbCommandFailed(
                f"cannot start adb at {self._adb_path}: {err.strerror}; check the adb path",
                details,
            ) from err
        try:
            async with asyncio.timeout(command.timeout_seconds):
                stdout, stderr = await self._collect(process, command, details)
        except TimeoutError as err:
            raise AdbTimeout(
                f"adb {command.operation.value} timed out after {command.timeout_seconds}s",
                details,
            ) from err
        finally:
            await _kill_group(process)
        if process.returncode != 0:
            tail = sanitize_text(stderr.decode(errors="replace").strip(), _ERROR_STDERR_CHARS)
            raise AdbCommandFailed(
                f"adb {command.operation.value} exited {process.returncode}: {tail}",
                {**details, "exit_code": process.returncode},
            )
        return stdout

    def _argv(self, command: AdbCommand) -> list[str]:
        if any("\x00" in item for item in (*command.args, command.serial or "")):
            raise AdbCommandFailed(
                "adb arguments must not contain NUL bytes",
                {"operation": command.operation.value, "serial": command.serial},
            )
        argv = [str(self._adb_path)]
        if command.serial is not None:
            if not ADB_SERIAL.fullmatch(command.serial):
                raise AdbCommandFailed(
                    "adb serial must start with a letter or digit and contain only "
                    "letters, digits and . _ : -",
                    {"operation": command.operation.value, "serial": command.serial},
                )
            argv += ["-s", command.serial]
        return [*argv, command.operation.value, *command.args]

    async def _collect(
        self,
        process: asyncio.subprocess.Process,
        command: AdbCommand,
        details: dict[str, str | None],
    ) -> tuple[bytes, bytes]:
        if process.stdout is None or process.stderr is None:
            raise AdbCommandFailed("adb process has no output pipes", details)
        bound = command.max_stdout_bytes or self._max_stdout_bytes
        too_large = False
        try:
            async with asyncio.TaskGroup() as group:
                out = group.create_task(_read_bounded(process.stdout, bound))
                err = group.create_task(_read_truncated(process.stderr, self._max_stderr_bytes))
        except* _OutputTooLarge:
            too_large = True
        if too_large:
            raise AdbCommandFailed(
                f"adb {command.operation.value} output exceeded {bound} bytes",
                details,
            )
        await process.wait()
        return out.result(), err.result()


async def _read_bounded(stream: asyncio.StreamReader, limit: int) -> bytes:
    kept = bytearray()
    while chunk := await stream.read(_READ_CHUNK_BYTES):
        if len(kept) + len(chunk) > limit:
            raise _OutputTooLarge
        kept += chunk
    return bytes(kept)


async def _read_truncated(stream: asyncio.StreamReader, limit: int) -> bytes:
    """Keep the first `limit` bytes but keep draining, so adb never blocks on a full pipe."""
    kept = bytearray()
    while chunk := await stream.read(_READ_CHUNK_BYTES):
        kept += chunk[: max(limit - len(kept), 0)]
    return bytes(kept)


async def _kill_group(process: asyncio.subprocess.Process) -> None:
    """Kill the group, reap it, and always close the pipes.

    The pipes are drained because asyncio's `wait()` only returns once both pipes hit EOF,
    and a reader that was cancelled leaves its pipe paused. A descendant that left the
    group (its own session) can hold a pipe open forever, so the drain is bounded and the
    transport is closed regardless.
    """
    try:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):  # group already gone
                os.killpg(process.pid, signal.SIGKILL)
            try:
                async with asyncio.timeout(REAP_TIMEOUT_SECONDS):
                    async with asyncio.TaskGroup() as group:
                        group.create_task(process.wait())
                        for stream in (process.stdout, process.stderr):
                            if stream is not None:
                                group.create_task(_read_truncated(stream, 0))
            except TimeoutError:
                _log.warning("adb_pipe_held_open", pid=process.pid)
    finally:
        # asyncio has no public call that closes a subprocess's pipe transports.
        process._transport.close()  # type: ignore[attr-defined]  # private, see above
