from __future__ import annotations

import asyncio
import os
import stat
import sys
from pathlib import Path

import pytest

from devicefarm.adb.runner import AdbCommand, AdbOperation, SubprocessRunner
from devicefarm.contracts.errors import AdbCommandFailed, AdbTimeout
from devicefarm.contracts.ids import AdbSerial

pytestmark = pytest.mark.integration

TIMEOUT_AFTER_SPAWN = 5


def runner_for(path: Path, **kwargs: int) -> SubprocessRunner:
    return SubprocessRunner(path, environ={"PATH": os.environ["PATH"]}, **kwargs)


def is_running(pid: int) -> bool:
    """True unless the process is gone or an unreaped zombie (killed but not yet collected).

    `/proc` exists only on Linux; elsewhere signal 0 is the liveness probe, so the check
    still means something on a developer's Mac.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    try:
        state = Path(f"/proc/{pid}/stat").read_text().rpartition(")")[2].split()[0]
    except FileNotFoundError:
        return True
    return state != "Z"


async def dies_soon(pid: int) -> bool:
    """SIGKILL is delivered asynchronously, so allow the kernel a bounded moment to act."""
    for _ in range(200):
        if not is_running(pid):
            return True
        await asyncio.sleep(0.01)  # real kernel state, not the fake clock
    return False


def script(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "fake-adb"
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


async def test_passes_argv_without_a_shell(tmp_path: Path) -> None:
    runner = runner_for(script(tmp_path, 'for a in "$@"; do echo "[$a]"; done\n'))
    out = await runner.run(
        AdbCommand(
            AdbOperation.SHELL,
            ("echo", "a;b $(c) `d`"),
            serial=AdbSerial("S1"),
            timeout_seconds=5,
        )
    )
    assert out.decode().splitlines() == ["[-s]", "[S1]", "[shell]", "[echo]", "[a;b $(c) `d`]"]


async def test_nonzero_exit_raises_with_stderr_and_operation(tmp_path: Path) -> None:
    runner = runner_for(script(tmp_path, "echo 'device offline' >&2\nexit 1\n"))
    with pytest.raises(AdbCommandFailed) as err:
        await runner.run(AdbCommand(AdbOperation.DEVICES, ("-l",), timeout_seconds=5))
    assert "device offline" in err.value.message
    assert err.value.details["operation"] == "devices"
    assert err.value.details["exit_code"] == 1


async def test_timeout_kills_the_whole_process_group(tmp_path: Path) -> None:
    pid_file = tmp_path / "child.pid"
    # The timeout runs from spawn, so it must outlast a script start on a loaded host or the
    # pid is never written. The rename publishes the pid whole; `>` is visible while empty.
    body = f"sleep 60 &\necho $! > {pid_file}.tmp\nmv {pid_file}.tmp {pid_file}\nwait\n"
    runner = runner_for(script(tmp_path, body))
    with pytest.raises(AdbTimeout) as err:
        await runner.run(AdbCommand(AdbOperation.DEVICES, timeout_seconds=TIMEOUT_AFTER_SPAWN))
    assert err.value.details["operation"] == "devices"
    assert pid_file.exists(), "adb timed out before the script started; raise the timeout"
    assert await dies_soon(int(pid_file.read_text()))


async def test_cancellation_kills_the_process_group(tmp_path: Path) -> None:
    fifo = tmp_path / "child.pid"
    os.mkfifo(fifo)
    runner = runner_for(script(tmp_path, f"sleep 60 &\necho $! > {fifo}\nwait\n"))
    task = asyncio.create_task(runner.run(AdbCommand(AdbOperation.DEVICES, timeout_seconds=30)))
    child = int(await asyncio.to_thread(fifo.read_text))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await dies_soon(child)


async def test_stdout_over_the_limit_fails_and_stops_the_process(tmp_path: Path) -> None:
    runner = runner_for(script(tmp_path, "yes\n"), max_stdout_bytes=1000)
    with pytest.raises(AdbCommandFailed) as err:
        await runner.run(AdbCommand(AdbOperation.DEVICES, timeout_seconds=5))
    assert "1000" in err.value.message


async def test_a_command_can_raise_its_own_stdout_limit(tmp_path: Path) -> None:
    """logcat reads a log buffer that is legitimately larger than the default limit."""
    runner = runner_for(script(tmp_path, "printf 'x%.0s' $(seq 1 5000)\n"), max_stdout_bytes=1000)
    raised = AdbCommand(AdbOperation.LOGCAT, (), None, 5, max_stdout_bytes=10_000)
    assert len(await runner.run(raised)) == 5000


async def test_a_command_limit_does_not_raise_another_commands_limit(tmp_path: Path) -> None:
    """The override is per command: one wide read must not loosen the next one."""
    runner = runner_for(script(tmp_path, "printf 'x%.0s' $(seq 1 5000)\n"), max_stdout_bytes=1000)
    wide = AdbCommand(AdbOperation.LOGCAT, (), None, 5, max_stdout_bytes=10_000)
    assert len(await runner.run(wide)) == 5000
    with pytest.raises(AdbCommandFailed):
        await runner.run(AdbCommand(AdbOperation.DEVICES, timeout_seconds=5))


async def test_stderr_in_errors_is_truncated(tmp_path: Path) -> None:
    runner = runner_for(
        script(tmp_path, "head -c 100000 /dev/zero | tr '\\0' x >&2\nexit 2\n"), max_stderr_bytes=64
    )
    with pytest.raises(AdbCommandFailed) as err:
        await runner.run(AdbCommand(AdbOperation.DEVICES, timeout_seconds=5))
    assert len(err.value.message) < 400


@pytest.mark.parametrize("serial", ["-e", "", "a b", "x;y", "a\nb"])
async def test_rejects_serials_that_are_not_plain_identifiers(tmp_path: Path, serial: str) -> None:
    marker = tmp_path / "ran"
    runner = runner_for(script(tmp_path, f"touch {marker}\n"))
    with pytest.raises(AdbCommandFailed) as err:
        await runner.run(
            AdbCommand(AdbOperation.SHELL, ("true",), serial=AdbSerial(serial), timeout_seconds=5)
        )
    assert "serial" in err.value.details
    assert not marker.exists()


async def test_missing_adb_binary_is_a_typed_error(tmp_path: Path) -> None:
    runner = runner_for(tmp_path / "nope")
    with pytest.raises(AdbCommandFailed) as err:
        await runner.run(AdbCommand(AdbOperation.DEVICES, timeout_seconds=5))
    assert "nope" in err.value.message


def test_allowlist_has_no_raw_passthrough() -> None:
    assert {op.value for op in AdbOperation} == {
        "devices",
        "connect",
        "disconnect",
        "shell",
        "exec-out",
        "install",
        "uninstall",
        "logcat",
    }


async def test_child_in_another_session_holding_stdout_cannot_hang_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("devicefarm.adb.runner.REAP_TIMEOUT_SECONDS", 0.3)
    pid_file = tmp_path / "escaped.pid"
    body = f"setsid sh -c 'echo $$ > {pid_file}; exec sleep 60' &\nsleep 60\n"
    runner = runner_for(script(tmp_path, body))
    try:
        async with asyncio.timeout(5):
            with pytest.raises(AdbTimeout):
                await runner.run(AdbCommand(AdbOperation.DEVICES, timeout_seconds=1))
    finally:
        if pid_file.exists():
            os.kill(int(pid_file.read_text()), 9)


@pytest.mark.parametrize(
    "command",
    [
        AdbCommand(AdbOperation.SHELL, ("input", "text", "a\x00z"), AdbSerial("S1")),
        AdbCommand(AdbOperation.CONNECT, ("10.0.0.5\x00:1",)),
        AdbCommand(AdbOperation.SHELL, ("true",), AdbSerial("S\x001")),
    ],
)
async def test_nul_bytes_in_any_argument_are_rejected_before_spawn(
    tmp_path: Path, command: AdbCommand
) -> None:
    marker = tmp_path / "ran"
    runner = runner_for(script(tmp_path, f"touch {marker}\n"))
    with pytest.raises(AdbCommandFailed) as err:
        await runner.run(command)
    assert "NUL" in err.value.message
    assert not marker.exists()


async def test_child_gets_only_path_home_and_android_variables(tmp_path: Path) -> None:
    runner = SubprocessRunner(
        script(tmp_path, "env\n"),
        environ={
            "PATH": os.environ["PATH"],
            "HOME": "/home/farm",
            "ANDROID_ADB_SERVER_PORT": "5038",
            "DEVICEFARM_API_TOKEN": "hunter2",
            "AWS_SECRET_ACCESS_KEY": "hunter2",
        },
    )
    out = await runner.run(AdbCommand(AdbOperation.DEVICES, timeout_seconds=5))
    names = {line.partition("=")[0] for line in out.decode().splitlines()}
    assert {"PATH", "HOME", "ANDROID_ADB_SERVER_PORT"} <= names
    assert "hunter2" not in out.decode()


async def test_stderr_in_errors_has_control_characters_removed(tmp_path: Path) -> None:
    runner = runner_for(
        script(tmp_path, "printf 'bad\\033[31m\\nIGNORE PREVIOUS\\n' >&2\nexit 1\n")
    )
    with pytest.raises(AdbCommandFailed) as err:
        await runner.run(AdbCommand(AdbOperation.DEVICES, timeout_seconds=5))
    assert "\x1b" not in err.value.message
    assert "\n" not in err.value.message


async def test_runner_environment_is_an_explicit_allowlist(tmp_path: Path) -> None:
    runner = SubprocessRunner(
        script(tmp_path, "env\n"),
        environ={
            "PATH": os.environ["PATH"],
            "ANDROID_HOME": "/sdk",
            "ANDROID_SDK_ROOT": "/sdk",
            "ANDROID_USER_HOME": "/u",
            "ANDROID_ADB_SERVER_ADDRESS": "127.0.0.1",
            "ANDROID_ADB_SERVER_PORT": "5038",
            "ANDROID_SERIAL": "SYNTH",
            "ANDROID_KEYSTORE_PASSWORD": "hunter2",
        },
    )
    out = await runner.run(AdbCommand(AdbOperation.DEVICES, timeout_seconds=5))
    names = {line.partition("=")[0] for line in out.decode().splitlines()}
    assert "ANDROID_SERIAL" not in names
    assert "ANDROID_KEYSTORE_PASSWORD" not in names
    assert {
        "ANDROID_HOME",
        "ANDROID_SDK_ROOT",
        "ANDROID_USER_HOME",
        "ANDROID_ADB_SERVER_ADDRESS",
        "ANDROID_ADB_SERVER_PORT",
    } <= names


async def test_a_vanished_process_group_does_not_mask_the_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real_killpg = os.killpg

    def killpg_then_lose_the_race(pgid: int, sig: int) -> None:
        real_killpg(pgid, sig)
        raise ProcessLookupError

    monkeypatch.setattr("devicefarm.adb.runner.os.killpg", killpg_then_lose_the_race)
    runner = runner_for(script(tmp_path, "sleep 60\n"))
    with pytest.raises(AdbTimeout):
        await runner.run(AdbCommand(AdbOperation.DEVICES, timeout_seconds=0.5))


async def test_asyncio_still_exposes_the_pipe_transport_the_runner_closes() -> None:
    process = await asyncio.create_subprocess_exec(sys.executable, "-c", "pass")
    try:
        assert callable(process._transport.close)  # type: ignore[attr-defined]  # what the runner relies on
    finally:
        await process.wait()
