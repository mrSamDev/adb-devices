"""Run one build command in a locked-down Docker container."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import structlog

from devicefarm.build.paths import validate_build_id
from devicefarm.build.process import ProcessResult, ProcessTimeout, run_process
from devicefarm.contracts.errors import BuildFailed, BuildTimeout, ConfigInvalid
from devicefarm.contracts.ids import BuildId

_MEMORY_PATTERN: Final = re.compile(r"^[1-9][0-9]*[mg]$")
_NETWORK_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_FORBIDDEN_NETWORKS: Final = frozenset({"bridge", "host"})
_PROXY_PATTERN: Final = re.compile(r"^https?://[A-Za-z0-9.-]+(:[0-9]{1,5})?$")
_IMAGE_PATTERN: Final = re.compile(r"^[^@\s]+@sha256:[0-9a-f]{64}$")
_USER_PATTERN: Final = re.compile(r"^[1-9][0-9]*:[1-9][0-9]*$")
_CREATE_TIMEOUT_SECONDS: Final = 60
_REMOVE_TIMEOUT_SECONDS: Final = 30
MAX_LOG_BYTES: Final = 4 * 1024 * 1024

logger = structlog.get_logger()


@dataclass(frozen=True, slots=True)
class ContainerLimits:
    """Resource ceilings for a build container."""

    cpus: float
    memory: str
    pids: int


@dataclass(frozen=True, slots=True)
class Mount:
    """One host directory bind-mounted into the container."""

    source: Path
    target: str
    readonly: bool


@dataclass(frozen=True, slots=True)
class ContainerSpec:
    """A container to run: pinned image, argv, its mounts and its network.

    `network` is mandatory: `none` for anything that must not reach out, otherwise the
    name of an operator-created internal network.
    """

    name: str
    build_id: BuildId
    image: str
    command: tuple[str, ...]
    mounts: tuple[Mount, ...]
    user: str
    limits: ContainerLimits
    network: str
    timeout_seconds: int
    https_proxy: str | None = None


def validate_image(image: str) -> None:
    """Require an image pinned by sha256 digest, so a tag cannot be repointed.

    Raises:
        ConfigInvalid: `image` has no `@sha256:<64 hex>` digest.
    """
    if not _IMAGE_PATTERN.fullmatch(image):
        raise ConfigInvalid(
            "image must be pinned like name@sha256:<64 hex digits>",
            {"field": "image", "image": image[:200]},
        )


def validate_user(user: str) -> None:
    """Require a numeric non-root `uid:gid`.

    Raises:
        ConfigInvalid: `user` is not `uid:gid` with both numbers above zero.
    """
    if not _USER_PATTERN.fullmatch(user):
        raise ConfigInvalid(
            "container user must be numeric uid:gid and not root, e.g. 1000:1000",
            {"field": "user", "user": user[:50]},
        )


def validate_network(network: str) -> None:
    """Reject the empty name, host-reaching modes and anything that is not a plain name.

    Raises:
        ConfigInvalid: `network` is empty, `bridge`, `host`, `container:*` or has odd characters.
    """
    if network in _FORBIDDEN_NETWORKS or not _NETWORK_PATTERN.fullmatch(network):
        raise ConfigInvalid(
            "network must be 'none' or the name of an operator-created internal network",
            {"field": "network", "network": network[:100]},
        )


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


def _mount_option(mount: Mount) -> str:
    source = _check_mount_path(mount.source, mount.target)
    suffix = ",readonly" if mount.readonly else ""
    return f"--mount=type=bind,src={source},dst={mount.target}{suffix}"


def docker_create_argv(docker_bin: str, spec: ContainerSpec) -> list[str]:
    """Build the `docker create` argv.

    The container is read-only apart from tmpfs scratch space, has no capabilities, and
    only the mounts in `spec`. No signing keys are mounted because nothing else is.

    Raises:
        ConfigInvalid: The build ID, memory, network, proxy or a mount path is unsafe.
    """
    validate_build_id(spec.build_id)
    validate_network(spec.network)
    validate_user(spec.user)
    if not _MEMORY_PATTERN.fullmatch(spec.limits.memory):
        raise ConfigInvalid(
            "memory limit must look like 4g or 512m",
            {"field": "memory", "value": spec.limits.memory},
        )
    environment: list[str] = []
    if spec.https_proxy is not None:
        if not _PROXY_PATTERN.fullmatch(spec.https_proxy):
            raise ConfigInvalid(
                "https_proxy must look like http://host:port",
                {"field": "https_proxy", "value": spec.https_proxy[:100]},
            )
        environment.append(f"--env=HTTPS_PROXY={spec.https_proxy}")
    return [
        docker_bin,
        "create",
        f"--name={spec.name}",
        f"--label=devicefarm.build={spec.build_id}",
        "--pull=never",
        f"--network={spec.network}",
        f"--user={spec.user}",
        f"--cpus={spec.limits.cpus}",
        f"--memory={spec.limits.memory}",
        f"--memory-swap={spec.limits.memory}",
        f"--pids-limit={spec.limits.pids}",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--read-only",
        "--tmpfs=/tmp:exec,size=2g",  # container-internal scratch
        "--tmpfs=/work:exec,size=4g",
        *environment,
        *(_mount_option(mount) for mount in spec.mounts),
        spec.image,
        *spec.command,
    ]


async def run_container(docker_bin: str, spec: ContainerSpec) -> ProcessResult:
    """Create, start and attach to the container, then always remove it.

    Killing the `docker start` client does not stop the container, so cleanup is a
    shielded `docker rm -f` by name, which also covers cancellation.

    Raises:
        BuildFailed: The container could not be created.
        BuildTimeout: `spec.timeout_seconds` elapsed; the container was removed.
    """
    # TODO(WP-14): sweep containers labelled devicefarm.build left by a crashed farm.
    try:
        created = await run_process(
            docker_create_argv(docker_bin, spec), _CREATE_TIMEOUT_SECONDS, 64 * 1024
        )
        if created.returncode != 0:
            raise BuildFailed(
                f"docker could not create the container for build {spec.build_id}",
                {"build_id": spec.build_id, "exit_code": created.returncode},
            )
        try:
            return await run_process(
                [docker_bin, "start", "-a", spec.name], spec.timeout_seconds, MAX_LOG_BYTES
            )
        except ProcessTimeout as err:
            raise BuildTimeout(
                f"build {spec.build_id} exceeded {spec.timeout_seconds}s and its container "
                "was removed",
                {"build_id": spec.build_id, "timeout_seconds": spec.timeout_seconds},
            ) from err
    finally:
        await asyncio.shield(_remove_container(docker_bin, spec))


async def _remove_container(docker_bin: str, spec: ContainerSpec) -> None:
    # A non-zero exit means the container is already gone, which is the goal. A hung
    # docker daemon must not replace the real error, so only the timeout is logged.
    try:
        await run_process([docker_bin, "rm", "-f", spec.name], _REMOVE_TIMEOUT_SECONDS, 64 * 1024)
    except ProcessTimeout:
        logger.warning("container_remove_timed_out", build_id=spec.build_id, container=spec.name)
