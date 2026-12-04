import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest

from devicefarm.build.docker import (
    ContainerLimits,
    ContainerSpec,
    docker_run_argv,
    run_container,
)
from devicefarm.contracts.errors import BuildTimeout, ConfigInvalid
from devicefarm.contracts.ids import BuildId

pytestmark = pytest.mark.integration


def make_spec(tmp_path: Path, timeout_seconds: int = 30, build_id: str = "b-1") -> ContainerSpec:
    worktree = tmp_path / "wt"
    output_dir = tmp_path / "out"
    worktree.mkdir(exist_ok=True)
    output_dir.mkdir(exist_ok=True)
    return ContainerSpec(
        build_id=BuildId(build_id),
        image="example/image:pinned",
        command=("build-apk",),
        worktree=worktree,
        output_dir=output_dir,
        user="1000:1000",
        limits=ContainerLimits(cpus=2, memory="4g", pids=512),
        timeout_seconds=timeout_seconds,
    )


def calls(tmp_path: Path) -> list[list[str]]:
    return [json.loads(line) for line in (tmp_path / "docker.log").read_text().splitlines()]


def test_argv_mounts_only_worktree_readonly_and_output(tmp_path: Path) -> None:
    argv = docker_run_argv("docker", make_spec(tmp_path))
    mounts = [argv[i + 1] for i, arg in enumerate(argv) if arg == "--mount"]
    assert mounts == [
        f"type=bind,src={tmp_path / 'wt'},dst=/src,readonly",
        f"type=bind,src={tmp_path / 'out'},dst=/out",
    ]
    assert "-v" not in argv
    assert "--privileged" not in argv
    assert {"--cap-drop=ALL", "--read-only", "--memory=4g", "--cpus=2", "--pull=never"} <= set(argv)
    assert argv[-2:] == ["example/image:pinned", "build-apk"]


@pytest.mark.parametrize("bad", ["a,b", 'a"b', "a\nb"])
def test_mount_path_that_could_inject_options_is_rejected(tmp_path: Path, bad: str) -> None:
    spec = make_spec(tmp_path)
    with pytest.raises(ConfigInvalid):
        docker_run_argv("docker", replace(spec, worktree=tmp_path / bad))


@pytest.mark.parametrize("build_id", ["../x", "a b", "-rm", "a;b", ""])
def test_build_id_unusable_as_container_name_is_rejected(tmp_path: Path, build_id: str) -> None:
    with pytest.raises(ConfigInvalid):
        docker_run_argv("docker", make_spec(tmp_path, build_id=build_id))


@pytest.mark.parametrize("memory", ["4", "4gb", "-1g", "0g", "4g --privileged"])
def test_bad_memory_limit_is_rejected(tmp_path: Path, memory: str) -> None:
    spec = make_spec(tmp_path)
    with pytest.raises(ConfigInvalid):
        docker_run_argv("docker", replace(spec, limits=ContainerLimits(1, memory, 1)))


async def test_successful_run_returns_output_and_writes_to_out(
    tmp_path: Path, fake_docker: Path
) -> None:
    result = await run_container(str(fake_docker), make_spec(tmp_path))
    assert result.returncode == 0
    assert b"BUILD SUCCESSFUL" in result.output
    assert (tmp_path / "out" / "app.apk").read_bytes() == b"PK-fake-apk"


async def test_timeout_kills_the_container_by_name(
    tmp_path: Path, fake_docker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_MODE", "hang")
    with pytest.raises(BuildTimeout) as err:
        await run_container(str(fake_docker), make_spec(tmp_path, timeout_seconds=1))
    assert err.value.details["build_id"] == "b-1"
    assert calls(tmp_path)[-1] == ["kill", "devicefarm-build-b-1"]


async def test_cancellation_kills_the_container_by_name(
    tmp_path: Path, fake_docker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_MODE", "hang")
    task = asyncio.create_task(run_container(str(fake_docker), make_spec(tmp_path)))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert calls(tmp_path)[-1] == ["kill", "devicefarm-build-b-1"]
