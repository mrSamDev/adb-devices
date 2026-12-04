import asyncio
import json
import os
from dataclasses import replace
from pathlib import Path

import pytest

from devicefarm.build.docker import (
    ContainerLimits,
    ContainerSpec,
    Mount,
    docker_create_argv,
    require_internal_network,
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


def live_containers(tmp_path: Path) -> list[str]:
    """Containers the fake daemon still holds: the observable end state."""
    return sorted(p.name for p in (tmp_path / "containers").glob("*"))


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
    with pytest.raises(ConfigInvalid):
        ContainerLimits(1, memory, 1)


@pytest.mark.parametrize(("cpus", "pids"), [(0, 1), (-1, 1), (65, 1), (1, 0), (1, -5), (1, 99999)])
def test_non_positive_or_huge_cpu_and_pid_limits_are_rejected(cpus: float, pids: int) -> None:
    with pytest.raises(ConfigInvalid):
        ContainerLimits(cpus, "1g", pids)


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
    with pytest.raises(ConfigInvalid):
        docker_create_argv("docker", replace(spec, https_proxy="http://proxy"))
    for bad_port in ("0", "65536", "99999"):
        with pytest.raises(ConfigInvalid):
            docker_create_argv("docker", replace(spec, https_proxy=f"http://proxy:{bad_port}"))
    docker_create_argv("docker", replace(spec, https_proxy="http://proxy:65535"))


@pytest.mark.parametrize(
    "image",
    ["gradle:8", "x@sha256:abc", "x@sha256:" + "A" * 64, " ", "--privileged@sha256:" + "a" * 64],
)
def test_unpinned_image_is_rejected(image: str) -> None:
    with pytest.raises(ConfigInvalid):
        validate_image(image)


@pytest.mark.parametrize("user", ["0:0", "root", "1000", "0:1000", "1000:0", "1000:1000 x"])
def test_root_or_non_numeric_user_is_rejected(user: str) -> None:
    with pytest.raises(ConfigInvalid):
        validate_user(user)


async def test_successful_run_returns_output_and_leaves_no_container(
    tmp_path: Path, fake_docker: Path
) -> None:
    result = await run_container(str(fake_docker), make_spec(tmp_path))
    assert result.returncode == 0
    assert b"BUILD SUCCESSFUL" in result.output
    assert (tmp_path / "out" / "app.apk").read_bytes() == b"PK-fake-apk"
    assert live_containers(tmp_path) == []


async def test_timeout_raises_build_timeout_and_leaves_no_container(
    tmp_path: Path, fake_docker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_MODE", "hang")
    with pytest.raises(BuildTimeout) as err:
        await run_container(str(fake_docker), make_spec(tmp_path, timeout_seconds=1))
    assert err.value.details["build_id"] == "b-1"
    assert live_containers(tmp_path) == []


async def test_cancellation_leaves_no_container(
    tmp_path: Path, fake_docker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = tmp_path / "started"
    os.mkfifo(started)
    monkeypatch.setenv("FAKE_DOCKER_MODE", "hang")
    monkeypatch.setenv("FAKE_DOCKER_STARTED", str(started))
    task = asyncio.create_task(run_container(str(fake_docker), make_spec(tmp_path)))
    # Blocks in a worker thread until the fake container's `start` writes to the FIFO,
    # so the cancel provably lands while the container is running.
    assert await asyncio.to_thread(started.read_text) == "up"
    assert live_containers(tmp_path) == ["devicefarm-build-b-1"]
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert live_containers(tmp_path) == []


async def test_create_failure_is_build_failed(
    tmp_path: Path, fake_docker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_CREATE", "fail")
    with pytest.raises(BuildFailed) as err:
        await run_container(str(fake_docker), make_spec(tmp_path))
    assert err.value.details["exit_code"] == 125
    assert live_containers(tmp_path) == []


async def test_create_timeout_is_a_farm_error_not_a_process_error(
    tmp_path: Path, fake_docker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_CREATE", "hang")
    monkeypatch.setattr("devicefarm.build.docker._CREATE_TIMEOUT_SECONDS", 1)
    with pytest.raises(BuildFailed, match="create timed out"):
        await run_container(str(fake_docker), make_spec(tmp_path))


@pytest.mark.parametrize("rm_mode", ["fail", "hang"])
async def test_failed_removal_after_a_good_run_fails_the_build(
    tmp_path: Path, fake_docker: Path, monkeypatch: pytest.MonkeyPatch, rm_mode: str
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_RM", rm_mode)
    monkeypatch.setattr("devicefarm.build.docker._REMOVE_TIMEOUT_SECONDS", 1)
    with pytest.raises(BuildFailed) as err:
        await run_container(str(fake_docker), make_spec(tmp_path))
    assert err.value.details["container"] == "devicefarm-build-b-1"


async def test_failed_removal_does_not_hide_the_build_timeout(
    tmp_path: Path, fake_docker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_MODE", "hang")
    monkeypatch.setenv("FAKE_DOCKER_RM", "hang")
    monkeypatch.setattr("devicefarm.build.docker._REMOVE_TIMEOUT_SECONDS", 1)
    with pytest.raises(BuildTimeout):
        await run_container(str(fake_docker), make_spec(tmp_path, timeout_seconds=1))


@pytest.mark.parametrize(
    ("fake_state", "accepted"), [("true", True), ("false", False), ("missing", False)]
)
async def test_only_an_internal_network_is_accepted(
    tmp_path: Path,
    fake_docker: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_state: str,
    accepted: bool,
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_NETWORK", fake_state)
    if accepted:
        await require_internal_network(str(fake_docker), "df-internal")
        return
    with pytest.raises(ConfigInvalid) as err:
        await require_internal_network(str(fake_docker), "df-internal")
    assert err.value.details["network"] == "df-internal"
