import asyncio
import json
from dataclasses import replace
from pathlib import Path

import pytest

from devicefarm.build.docker import (
    ContainerLimits,
    ContainerSpec,
    Mount,
    docker_create_argv,
    run_container,
    validate_image,
    validate_network,
    validate_user,
)
from devicefarm.contracts.errors import BuildFailed, BuildTimeout, ConfigInvalid
from devicefarm.contracts.ids import BuildId

pytestmark = pytest.mark.integration

DIGEST = "example/image@sha256:" + "a" * 64


def make_spec(tmp_path: Path, timeout_seconds: int = 30, build_id: str = "b-1") -> ContainerSpec:
    worktree = tmp_path / "wt"
    output_dir = tmp_path / "out"
    worktree.mkdir(exist_ok=True)
    output_dir.mkdir(exist_ok=True)
    return ContainerSpec(
        name=f"devicefarm-build-{build_id}",
        build_id=BuildId(build_id),
        image=DIGEST,
        command=("build-apk",),
        mounts=(Mount(worktree, "/src", readonly=True), Mount(output_dir, "/out", readonly=False)),
        user="1000:1000",
        limits=ContainerLimits(cpus=2, memory="4g", pids=512),
        network="none",
        timeout_seconds=timeout_seconds,
    )


def calls(tmp_path: Path) -> list[list[str]]:
    return [json.loads(line) for line in (tmp_path / "docker.log").read_text().splitlines()]


def test_argv_mounts_only_given_directories_and_locks_the_container_down(tmp_path: Path) -> None:
    argv = docker_create_argv("docker", make_spec(tmp_path))
    mounts = [a for a in argv if a.startswith("--mount=")]
    assert mounts == [
        f"--mount=type=bind,src={tmp_path / 'wt'},dst=/src,readonly",
        f"--mount=type=bind,src={tmp_path / 'out'},dst=/out",
    ]
    assert not {"-v", "--privileged"} & set(argv)
    expected = {"--cap-drop=ALL", "--read-only", "--memory=4g", "--cpus=2", "--pull=never"}
    assert expected <= set(argv)
    assert "--network=none" in argv
    assert "--label=devicefarm.build=b-1" in argv
    assert argv[-2:] == [DIGEST, "build-apk"]


@pytest.mark.parametrize("bad", ["a,b", 'a"b', "a\nb"])
def test_mount_path_that_could_inject_options_is_rejected(tmp_path: Path, bad: str) -> None:
    spec = make_spec(tmp_path)
    with pytest.raises(ConfigInvalid):
        docker_create_argv("docker", replace(spec, mounts=(Mount(tmp_path / bad, "/src", True),)))


@pytest.mark.parametrize("build_id", ["../x", "a b", "-rm", "a;b", ""])
def test_build_id_unusable_as_container_name_is_rejected(tmp_path: Path, build_id: str) -> None:
    with pytest.raises(ConfigInvalid):
        docker_create_argv("docker", make_spec(tmp_path, build_id=build_id))


@pytest.mark.parametrize("memory", ["4", "4gb", "-1g", "0g", "4g --privileged"])
def test_bad_memory_limit_is_rejected(tmp_path: Path, memory: str) -> None:
    spec = make_spec(tmp_path)
    with pytest.raises(ConfigInvalid):
        docker_create_argv("docker", replace(spec, limits=ContainerLimits(1, memory, 1)))


@pytest.mark.parametrize("network", ["", "bridge", "host", "container:other", "a b", "-x"])
def test_unsafe_network_is_rejected(tmp_path: Path, network: str) -> None:
    with pytest.raises(ConfigInvalid):
        docker_create_argv("docker", replace(make_spec(tmp_path), network=network))
    with pytest.raises(ConfigInvalid):
        validate_network(network)


def test_operator_internal_network_is_emitted(tmp_path: Path) -> None:
    argv = docker_create_argv("docker", replace(make_spec(tmp_path), network="df-internal"))
    assert "--network=df-internal" in argv


def test_proxy_becomes_environment_and_bad_proxy_is_rejected(tmp_path: Path) -> None:
    spec = make_spec(tmp_path)
    argv = docker_create_argv("docker", replace(spec, https_proxy="http://proxy:3128"))
    assert "--env=HTTPS_PROXY=http://proxy:3128" in argv
    with pytest.raises(ConfigInvalid):
        docker_create_argv("docker", replace(spec, https_proxy="http://x --privileged"))


@pytest.mark.parametrize("image", ["gradle:8", "x@sha256:abc", "x@sha256:" + "A" * 64, " "])
def test_unpinned_image_is_rejected(image: str) -> None:
    with pytest.raises(ConfigInvalid):
        validate_image(image)


@pytest.mark.parametrize("user", ["0:0", "root", "1000", "0:1000", "1000:0", "1000:1000 x"])
def test_root_or_non_numeric_user_is_rejected(user: str) -> None:
    with pytest.raises(ConfigInvalid):
        validate_user(user)


async def test_successful_run_returns_output_and_always_removes_container(
    tmp_path: Path, fake_docker: Path
) -> None:
    result = await run_container(str(fake_docker), make_spec(tmp_path))
    assert result.returncode == 0
    assert b"BUILD SUCCESSFUL" in result.output
    assert (tmp_path / "out" / "app.apk").read_bytes() == b"PK-fake-apk"
    verbs = [c[0] for c in calls(tmp_path)]
    assert verbs == ["create", "start", "rm"]
    assert calls(tmp_path)[-1] == ["rm", "-f", "devicefarm-build-b-1"]


async def test_timeout_removes_the_container_by_name(
    tmp_path: Path, fake_docker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_MODE", "hang")
    with pytest.raises(BuildTimeout) as err:
        await run_container(str(fake_docker), make_spec(tmp_path, timeout_seconds=1))
    assert err.value.details["build_id"] == "b-1"
    assert [c[0] for c in calls(tmp_path)] == ["create", "start", "rm"]
    assert calls(tmp_path)[-1] == ["rm", "-f", "devicefarm-build-b-1"]


async def test_cancellation_removes_the_container_after_it_started(
    tmp_path: Path, fake_docker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_MODE", "hang")
    started = tmp_path / "started"
    monkeypatch.setenv("FAKE_DOCKER_STARTED", str(started))
    task = asyncio.create_task(run_container(str(fake_docker), make_spec(tmp_path)))
    async with asyncio.timeout(10):
        while not started.exists():  # noqa: ASYNC110  # polling a file written by a child process
            await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [c[0] for c in calls(tmp_path)] == ["create", "start", "rm"]


async def test_create_failure_is_build_failed_and_still_cleans_up(
    tmp_path: Path, fake_docker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_CREATE", "fail")
    with pytest.raises(BuildFailed):
        await run_container(str(fake_docker), make_spec(tmp_path))
    assert [c[0] for c in calls(tmp_path)] == ["create", "rm"]
