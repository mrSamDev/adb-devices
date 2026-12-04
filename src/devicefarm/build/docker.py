"""Run one build command in a locked-down Docker container."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from devicefarm.build.process import ProcessResult, ProcessTimeout, run_process
from devicefarm.contracts.errors import BuildTimeout, ConfigInvalid
from devicefarm.contracts.ids import BuildId

_NAME_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_MEMORY_PATTERN: Final = re.compile(r"^[1-9][0-9]*[mg]$")
_KILL_TIMEOUT_SECONDS: Final = 30
MAX_LOG_BYTES: Final = 4 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class ContainerLimits:
    """Resource ceilings for a build container."""

    cpus: float
    memory: str
    pids: int


@dataclass(frozen=True, slots=True)
class ContainerSpec:
    """A container to run: pinned image, argv, and the only two host mounts it gets."""

    build_id: BuildId
    image: str
    command: tuple[str, ...]
    worktree: Path
    output_dir: Path
    user: str
    limits: ContainerLimits
    timeout_seconds: int


def container_name(build_id: BuildId) -> str:
    """Return the deterministic container name, so a timeout can address the container."""
    return f"devicefarm-build-{build_id}"


def _check_mount_path(path: Path, field: str) -> str:
    # `--mount` is a comma-separated option string; a comma or quote in a path would
    # let a path smuggle extra options such as a second source or `readonly=false`.
    text = str(path)
    if any(char in text for char in ',"\n'):
        raise ConfigInvalid(
            f"{field} contains a character that is unsafe in a docker mount; rename it",
            {"field": field, "path": text},
        )
    return text


def docker_run_argv(docker_bin: str, spec: ContainerSpec) -> list[str]:
    """Build the `docker run` argv.

    The container is read-only apart from tmpfs scratch space and `/out`, has no
    capabilities, and the worktree is mounted read-only. Signing keys are never mounted
    because nothing but those two mounts exists. Network stays on so Gradle can restore
    dependencies.

    Raises:
        ConfigInvalid: The build ID or a mount path would not be safe in the argv.
    """
    if not _NAME_PATTERN.fullmatch(spec.build_id):
        raise ConfigInvalid(
            "build_id is not usable as a container name; use letters, digits, '_', '.', '-'",
            {"field": "build_id", "build_id": spec.build_id},
        )
    if not _MEMORY_PATTERN.fullmatch(spec.limits.memory):
        raise ConfigInvalid(
            "memory limit must look like 4g or 512m",
            {"field": "memory", "value": spec.limits.memory},
        )
    worktree = _check_mount_path(spec.worktree, "worktree")
    output_dir = _check_mount_path(spec.output_dir, "output_dir")
    return [
        docker_bin,
        "run",
        "--rm",
        "--pull=never",
        "--name",
        container_name(spec.build_id),
        "--user",
        spec.user,
        f"--cpus={spec.limits.cpus}",
        f"--memory={spec.limits.memory}",
        f"--memory-swap={spec.limits.memory}",
        f"--pids-limit={spec.limits.pids}",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--read-only",
        "--tmpfs=/tmp:exec,size=2g",  # container-internal scratch
        "--tmpfs=/work:exec,size=4g",
        "--mount",
        f"type=bind,src={worktree},dst=/src,readonly",
        "--mount",
        f"type=bind,src={output_dir},dst=/out",
        spec.image,
        *spec.command,
    ]


async def run_container(docker_bin: str, spec: ContainerSpec) -> ProcessResult:
    """Run the container to completion.

    Killing the `docker run` client does not stop the container, so on timeout or
    cancellation the container itself is killed by name.

    Raises:
        BuildTimeout: `spec.timeout_seconds` elapsed; the container was killed.
    """
    argv = docker_run_argv(docker_bin, spec)
    try:
        return await run_process(argv, spec.timeout_seconds, MAX_LOG_BYTES)
    except ProcessTimeout as err:
        await _kill_container(docker_bin, spec.build_id)
        raise BuildTimeout(
            f"build {spec.build_id} exceeded {spec.timeout_seconds}s and its container was killed",
            {"build_id": spec.build_id, "timeout_seconds": spec.timeout_seconds},
        ) from err
    except asyncio.CancelledError:
        await _kill_container(docker_bin, spec.build_id)
        raise


async def _kill_container(docker_bin: str, build_id: BuildId) -> None:
    # A non-zero exit means the container already exited, which is the goal.
    await run_process(
        [docker_bin, "kill", container_name(build_id)], _KILL_TIMEOUT_SECONDS, 64 * 1024
    )
