"""The `prebuilt` and `android-native` build providers, and what every provider shares.

A build ID must be unique across builds; the farm enforces that upstream, and
`BuildStore` refuses to overwrite a published ID. A failed native build leaves its
files in `output_dir`, so a retry needs a fresh build ID (and so a fresh directory);
a stale host log for the same ID is replaced.
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Final

from devicefarm.build.apk import parse_badging
from devicefarm.build.docker import (
    ContainerLimits,
    ContainerSpec,
    Mount,
    require_internal_network,
    run_container,
    validate_image,
    validate_network,
    validate_user,
)
from devicefarm.build.files import (
    MAX_APK_BYTES,
    copy_regular,
    create_exclusive,
    read_regular,
    require_exact_files,
)
from devicefarm.build.paths import (
    ensure_disjoint,
    require_private_root,
    resolve_within,
    validate_build_id,
)
from devicefarm.contracts.errors import BuildFailed, BuildTimeout, ConfigInvalid
from devicefarm.contracts.models import BuildManifest, BuildOutput, BuildRequest
from devicefarm.contracts.states import Framework

APK_NAME = "app.apk"
TOOLCHAIN_NAME = "toolchain.txt"
_AAPT2_TIMEOUT_SECONDS = 60
MAX_TOOLCHAIN_BYTES = 64 * 1024
MAX_TOOLCHAIN_ENTRIES = 16
_TOOLCHAIN_KEY: Final = re.compile(r"^[A-Za-z][A-Za-z0-9_.-]{0,31}$")


@dataclass(frozen=True, slots=True)
class BuildRoots:
    """The directories every provider is confined to.

    `worktree_root` and `output_root` are the only places a request may point at, and an
    output directory must be `output_root/<build_id>`. `log_root` holds build logs and
    staging copies and is never mounted into a container. `output_root` and `log_root`
    must not be inside a git worktree or inside each other.
    """

    worktree_root: Path
    output_root: Path
    log_root: Path


@dataclass(frozen=True, slots=True)
class BuildSettings(BuildRoots):
    """Host configuration shared by the providers that build or inspect in containers.

    `gradle_network` is `none` unless the operator created an `--internal` Docker network
    fronted by an egress proxy (see `docker/gradle/README.md`); `enabled_plugins` names the
    entry points allowed to load.
    `gradle_cache_root`, when set, is mounted read-write into every Gradle build as its
    `GRADLE_USER_HOME`, so dependencies and the build cache survive between builds. Every
    build that uses it can alter what later builds resolve, so it must not be shared
    with repositories that are not mutually trusted. It must be private and disjoint from
    the other roots.
    """

    docker_bin: str
    gradle_image: str
    container_user: str
    limits: ContainerLimits
    gradle_network: str = "none"
    https_proxy: str | None = None
    gradle_cache_root: Path | None = None
    enabled_plugins: frozenset[str] = frozenset({"prebuilt", "android-native"})

    def __post_init__(self) -> None:
        validate_image(self.gradle_image)
        validate_user(self.container_user)
        validate_network(self.gradle_network)


def prepare_roots[R: BuildRoots](roots: R) -> R:
    """Resolve the roots once and require them to be private and disjoint."""
    resolved = replace(
        roots,
        worktree_root=roots.worktree_root.resolve(),
        output_root=roots.output_root.resolve(),
        log_root=roots.log_root.resolve(),
    )
    uid = os.geteuid()
    for root in (resolved.worktree_root, resolved.output_root, resolved.log_root):
        require_private_root(root, uid)
    ensure_disjoint(resolved.output_root, resolved.log_root)
    ensure_disjoint(resolved.worktree_root, resolved.log_root)
    ensure_disjoint(resolved.worktree_root, resolved.output_root)
    return resolved


def _prepare(settings: BuildSettings) -> BuildSettings:
    """`prepare_roots`, plus the same requirements for the Gradle cache."""
    resolved = prepare_roots(settings)
    uid = os.geteuid()
    if resolved.gradle_cache_root is not None:
        cache = resolved.gradle_cache_root.resolve()
        require_private_root(cache, uid)
        for root in (resolved.worktree_root, resolved.output_root, resolved.log_root):
            ensure_disjoint(cache, root)
        resolved = replace(resolved, gradle_cache_root=cache)
    return resolved


def confine(request: BuildRequest, roots: BuildRoots) -> tuple[Path, Path]:
    """Return the request's resolved worktree and output directory.

    Raises:
        ConfigInvalid: The build ID is unsafe, or a path is missing or outside its root.
    """
    validate_build_id(request.build_id)
    worktree = resolve_within(request.worktree, roots.worktree_root, "worktree")
    output_dir = resolve_within(request.output_dir, roots.output_root, "output_dir")
    ensure_disjoint(worktree, output_dir)
    # Exactly one directory per build: a shared or nested output_dir would let one build
    # read or overwrite another build's files through the container mount.
    if output_dir.parent != roots.output_root or output_dir.name != request.build_id:
        raise ConfigInvalid(
            f"output_dir must be {roots.output_root / request.build_id}",
            {"field": "output_dir", "output_dir": str(output_dir)},
        )
    if not worktree.is_dir():
        raise ConfigInvalid(f"worktree {worktree} is not a directory", {"field": "worktree"})
    if not output_dir.is_dir():
        raise ConfigInvalid(f"output_dir {output_dir} is not a directory", {"field": "output_dir"})
    return worktree, output_dir


def _log_path(request: BuildRequest, roots: BuildRoots) -> Path:
    return roots.log_root / f"{request.build_id}.log"


def fresh_log_path(request: BuildRequest, roots: BuildRoots) -> Path:
    """Return the log path with any stale file from an earlier attempt removed.

    `log_root` is never mounted, so a stale entry is ours; unlinking a symlink removes
    the link, not its target.
    """
    log = _log_path(request, roots)
    try:
        log.unlink(missing_ok=True)
    except (IsADirectoryError, PermissionError) as err:
        raise BuildFailed(
            f"log path {log} is a directory or not removable; remove it", {"path": str(log)}
        ) from err
    return log


def named_source(request: BuildRequest, worktree: Path, what: str) -> Path:
    """Return the worktree path `project_file` names, for providers that build nothing.

    The path is returned unresolved so that the copy can refuse symlinks along it.

    Raises:
        ConfigInvalid: `project_file` is missing, not relative, or leaves the worktree.
    """
    if request.project_file is None:
        raise ConfigInvalid(
            f"this provider needs build.project_file pointing at {what}",
            {"field": "project_file"},
        )
    relative = Path(request.project_file)
    if ".." in relative.parts or relative.is_absolute():
        raise ConfigInvalid(
            "project_file must be a relative path without '..'", {"field": "project_file"}
        )
    resolve_within(worktree / relative, worktree, "project_file")
    return worktree / relative


async def _aapt2(
    request: BuildRequest, settings: BuildSettings, output_dir: Path, args: tuple[str, ...]
) -> str:
    """Run aapt2 inside the image, with no network and `/out` read-only.

    The APK came from an untrusted build, so it is parsed by aapt2 in a sandbox, not on
    the host.
    """
    spec = ContainerSpec(
        name=f"devicefarm-aapt2-{request.build_id}",
        build_id=request.build_id,
        image=settings.gradle_image,
        command=("aapt2", *args),
        mounts=(Mount(output_dir, "/out", readonly=True),),
        user=settings.container_user,
        limits=settings.limits,
        network="none",
        timeout_seconds=_AAPT2_TIMEOUT_SECONDS,
    )
    run = await run_container(settings.docker_bin, spec)
    if run.returncode != 0:
        raise BuildFailed(
            f"aapt2 {args[0]} failed on the APK; it is not a valid APK",
            {"build_id": request.build_id, "exit_code": run.returncode},
        )
    return run.output.decode("utf-8", errors="replace")


def _stage_apk(apk: Path, staging: Path) -> str:
    """Copy `apk` through one verified descriptor into a private dir; return its SHA-256.

    aapt2 reads the staged copy and the manifest hash is of the same bytes, so neither can
    be changed by whatever touches `apk` afterwards.
    """
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(mode=0o700)
    return copy_regular(apk, staging / APK_NAME, MAX_APK_BYTES)


async def _manifest(
    request: BuildRequest,
    framework: Framework,
    apk: Path,
    settings: BuildSettings,
    toolchain: dict[str, str],
) -> BuildManifest:
    staging = settings.log_root / f"{request.build_id}.verify"
    try:
        sha256 = await asyncio.to_thread(_stage_apk, apk, staging)
        badging = await _aapt2(request, settings, staging, ("dump", "badging", "/out/app.apk"))
        version = await _aapt2(request, settings, staging, ("version",))
    finally:
        await asyncio.to_thread(shutil.rmtree, staging, True)
    return BuildManifest(
        build_id=request.build_id,
        commit_sha=request.commit_sha,
        framework=framework,
        package_id=parse_badging(badging).package_id,
        apk_sha256=sha256,
        toolchain={**toolchain, "aapt2": (version.splitlines() or [""])[0].strip()[:100]},
    )


class PrebuiltProvider:
    """Uses an APK already in the worktree; `project_file` names it."""

    framework = Framework.PREBUILT

    def __init__(self, settings: BuildSettings) -> None:
        self._settings = _prepare(settings)

    async def build(self, request: BuildRequest) -> BuildOutput:
        """Copy the named APK to `output_dir` and validate it.

        Raises:
            ConfigInvalid: `project_file` is missing, or it or a path escapes its root.
            BuildFailed: The file is not a valid APK, or is a symlink, FIFO or hardlink.
            BuildTimeout: Work exceeded `request.timeout_seconds`.
        """
        worktree, output_dir = confine(request, self._settings)
        source = named_source(request, worktree, "the APK")
        apk = output_dir / APK_NAME
        log = fresh_log_path(request, self._settings)
        copy = asyncio.create_task(
            asyncio.to_thread(copy_regular, source, apk, MAX_APK_BYTES, worktree)
        )
        try:
            async with asyncio.timeout(request.timeout_seconds):
                await asyncio.shield(copy)
                await asyncio.to_thread(
                    create_exclusive, log, f"prebuilt: copied {request.project_file}\n".encode()
                )
                manifest = await _manifest(request, self.framework, apk, self._settings, {})
        except BaseException as err:
            # The copy thread cannot be cancelled; wait for it so an APK it writes after a
            # timeout or cancel is removed. An app.apk this run did not create is kept.
            await asyncio.wait({copy})
            if not copy.cancelled() and copy.exception() is None:
                apk.unlink(missing_ok=True)
            if isinstance(err, TimeoutError):
                raise BuildTimeout(
                    f"prebuilt build {request.build_id} exceeded {request.timeout_seconds}s",
                    {"build_id": request.build_id, "timeout_seconds": request.timeout_seconds},
                ) from err
            raise
        return BuildOutput(apk_path=apk, log_path=log, manifest=manifest)


class AndroidNativeProvider:
    """Builds a Gradle project in the pinned Gradle container.

    The image must provide a `build-apk <project-dir>` entry command that copies the
    read-only `/src` into scratch space, runs Gradle, and writes `app.apk` and
    `toolchain.txt` (`name=version` lines) to `/out`. See `docker/gradle/`.
    """

    framework = Framework.ANDROID_NATIVE

    def __init__(self, settings: BuildSettings) -> None:
        self._settings = _prepare(settings)

    async def build(self, request: BuildRequest) -> BuildOutput:
        """Run the container, then validate and describe the APK it left in `output_dir`.

        Raises:
            ConfigInvalid: A path escapes its root or `output_dir` is not empty.
            BuildFailed: Gradle failed or produced no valid APK.
            BuildTimeout: The container exceeded `request.timeout_seconds` and was killed.
        """
        worktree, output_dir = confine(request, self._settings)
        if self._settings.gradle_network != "none":
            await require_internal_network(self._settings.docker_bin, self._settings.gradle_network)
        if await asyncio.to_thread(lambda: any(output_dir.iterdir())):
            raise ConfigInvalid(
                f"output_dir {output_dir} must be empty before a build",
                {"field": "output_dir"},
            )
        project = resolve_within(worktree / (request.project_file or "."), worktree, "project_file")
        cache = self._settings.gradle_cache_root
        spec = ContainerSpec(
            name=f"devicefarm-build-{request.build_id}",
            build_id=request.build_id,
            image=self._settings.gradle_image,
            command=("build-apk", f"/src/{project.relative_to(worktree)}"),
            mounts=(
                Mount(worktree, "/src", readonly=True),
                Mount(output_dir, "/out", readonly=False),
                *((Mount(cache, "/gradle-cache", readonly=False),) if cache else ()),
            ),
            user=self._settings.container_user,
            limits=self._settings.limits,
            network=self._settings.gradle_network,
            timeout_seconds=request.timeout_seconds,
            https_proxy=self._settings.https_proxy,
        )
        run = await run_container(self._settings.docker_bin, spec)
        log = fresh_log_path(request, self._settings)
        await asyncio.to_thread(create_exclusive, log, run.output)
        if run.returncode != 0:
            raise BuildFailed(
                f"build {request.build_id} failed with exit code {run.returncode}; see {log}",
                {"build_id": request.build_id, "exit_code": run.returncode},
            )
        await asyncio.to_thread(
            require_exact_files, output_dir, (APK_NAME, TOOLCHAIN_NAME), MAX_APK_BYTES
        )
        toolchain = _parse_toolchain(
            await asyncio.to_thread(read_regular, output_dir / TOOLCHAIN_NAME, MAX_TOOLCHAIN_BYTES)
        )
        manifest = await _manifest(
            request, self.framework, output_dir / APK_NAME, self._settings, toolchain
        )
        return BuildOutput(apk_path=output_dir / APK_NAME, log_path=log, manifest=manifest)


def _parse_toolchain(raw: bytes) -> dict[str, str]:
    lines = raw.decode("utf-8", errors="replace").splitlines()
    pairs = [line.partition("=") for line in lines if line.strip()]
    if len(pairs) > MAX_TOOLCHAIN_ENTRIES:
        raise BuildFailed(f"{TOOLCHAIN_NAME} has more than {MAX_TOOLCHAIN_ENTRIES} entries")
    toolchain: dict[str, str] = {}
    for name, _, value in pairs:
        if not _TOOLCHAIN_KEY.fullmatch(name.strip()):
            raise BuildFailed(
                f"{TOOLCHAIN_NAME} has an invalid key {name.strip()[:40]!r}",
                {"field": "toolchain"},
            )
        toolchain[name.strip()] = value.strip()[:100]
    return toolchain


def create_prebuilt(settings: BuildSettings) -> PrebuiltProvider:
    """Entry-point factory for the `prebuilt` provider."""
    return PrebuiltProvider(settings)


def create_android_native(settings: BuildSettings) -> AndroidNativeProvider:
    """Entry-point factory for the `android-native` provider."""
    return AndroidNativeProvider(settings)
