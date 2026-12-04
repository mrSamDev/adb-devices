"""Run one build command in a locked-down Docker container."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import structlog

from devicefarm.build.files import MAX_LOG_BYTES
from devicefarm.build.paths import validate_build_id
from devicefarm.build.process import ProcessResult, ProcessTimeout, run_process
from devicefarm.contracts.errors import BuildFailed, BuildTimeout, ConfigInvalid
from devicefarm.contracts.ids import BuildId

_MEMORY_PATTERN: Final = re.compile(r"^[1-9][0-9]*[mg]$")
_NETWORK_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_FORBIDDEN_NETWORKS: Final = frozenset({"bridge", "host"})
_PROXY_PATTERN: Final = re.compile(r"^https?://[A-Za-z0-9.-]+:[0-9]{1,5}$")
_IMAGE_PATTERN: Final = re.compile(r"^[^@\s-][^@\s]*@sha256:[0-9a-f]{64}$")
_USER_PATTERN: Final = re.compile(r"^[1-9][0-9]*:[1-9][0-9]*$")
_CREATE_TIMEOUT_SECONDS: Final = 60
_REMOVE_TIMEOUT_SECONDS: Final = 30
MAX_CPUS: Final = 64
MAX_PORT: Final = 65535
MAX_PIDS: Final = 32768

logger = structlog.get_logger()


@dataclass(frozen=True, slots=True)
class ContainerLimits:
    """Resource ceilings for a build container."""

    cpus: float
    memory: str
    pids: int

    def __post_init__(self) -> None:
        if not 0 < self.cpus <= MAX_CPUS:
            raise ConfigInvalid(
                f"cpus must be above 0 and at most {MAX_CPUS}",
                {"field": "cpus", "value": self.cpus},
            )
        if not 0 < self.pids <= MAX_PIDS:
            raise ConfigInvalid(
                f"pids must be above 0 and at most {MAX_PIDS}",
                {"field": "pids", "value": self.pids},
            )
        if not _MEMORY_PATTERN.fullmatch(self.memory):
            raise ConfigInvalid(
                "memory limit must look like 4g or 512m",
                {"field": "memory", "value": self.memory[:50]},
            )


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
    environment: list[str] = []
    if spec.https_proxy is not None:
        port = spec.https_proxy.rpartition(":")[2]
        if not _PROXY_PATTERN.fullmatch(spec.https_proxy) or not 1 <= int(port) <= MAX_PORT:
            raise ConfigInvalid(
                "https_proxy must look like http://host:port with a port from 1 to 65535",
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
    shielded `docker rm -f` by name, which also covers cancellation. If the run itself
    failed, a failed removal is logged and the original error wins; if the run succeeded,
    a failed removal fails the build because a container is still alive.

    Raises:
        BuildFailed: The container could not be created or could not be removed.
        BuildTimeout: `spec.timeout_seconds` elapsed; the container was removed.
    """
    # TODO(WP-14): sweep containers labelled devicefarm.build left by a crashed farm, and
    # one left when cancellation lands while `docker create` is still in flight.
    try:
        result = await _create_and_start(docker_bin, spec)
    except BaseException:
        leftover = await asyncio.shield(_remove_container(docker_bin, spec))
        if leftover is not None:
            logger.warning(
                "container_remove_failed", build_id=spec.build_id, container=spec.name, why=leftover
            )
        raise
    leftover = await asyncio.shield(_remove_container(docker_bin, spec))
    if leftover is not None:
        raise BuildFailed(
            f"container {spec.name} for build {spec.build_id} could not be removed ({leftover}); "
            f"run `docker rm -f {spec.name}`",
            {"build_id": spec.build_id, "container": spec.name},
        )
    return result


async def _create_and_start(docker_bin: str, spec: ContainerSpec) -> ProcessResult:
    try:
        created = await run_process(
            docker_create_argv(docker_bin, spec), _CREATE_TIMEOUT_SECONDS, 64 * 1024
        )
    except ProcessTimeout as err:
        raise BuildFailed(
            f"docker create timed out for build {spec.build_id}; check the docker daemon",
            {"build_id": spec.build_id},
        ) from err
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
            f"build {spec.build_id} exceeded {spec.timeout_seconds}s and its container was removed",
            {"build_id": spec.build_id, "timeout_seconds": spec.timeout_seconds},
        ) from err


async def _remove_container(docker_bin: str, spec: ContainerSpec) -> str | None:
    """Return why the container may still exist, or None when it is gone."""
    try:
        removed = await run_process(
            [docker_bin, "rm", "-f", spec.name], _REMOVE_TIMEOUT_SECONDS, 64 * 1024
        )
    except ProcessTimeout:
        return "docker rm timed out"
    # `docker rm -f` of a name that does not exist exits non-zero with this message;
    # that is the goal state, not a failure. Wording unverified: needs hardware.
    if removed.returncode != 0 and b"No such container" not in removed.output:
        return f"docker rm exited {removed.returncode}"
    return None


async def require_internal_network(docker_bin: str, network: str) -> None:
    """Require `network` to be a Docker network created with `--internal`.

    A bridge network with outbound routes would defeat the egress allowlist.

    Raises:
        ConfigInvalid: The network does not exist, cannot be inspected, or is not internal.
    """
    validate_network(network)
    try:
        inspected = await run_process(
            [docker_bin, "network", "inspect", "--format={{.Internal}}", network],
            _CREATE_TIMEOUT_SECONDS,
            4096,
        )
    except ProcessTimeout as err:
        raise ConfigInvalid(
            f"docker network inspect timed out for {network!r}; check the docker daemon",
            {"field": "network", "network": network},
        ) from err
    if inspected.returncode != 0 or inspected.output.strip() != b"true":
        raise ConfigInvalid(
            f"docker network {network!r} must exist and be created with --internal; "
            "see docker/gradle/README.md",
            {"field": "network", "network": network},
        )
