"""The `prebuilt` and `android-native` build providers."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from pathlib import Path

from devicefarm.build.apk import parse_badging, sha256_file
from devicefarm.build.docker import (
    ContainerLimits,
    ContainerSpec,
    Mount,
    run_container,
    validate_image,
    validate_network,
    validate_user,
)
from devicefarm.build.files import copy_regular, create_exclusive, read_regular, require_exact_files
from devicefarm.build.paths import (
    ensure_disjoint,
    require_private_root,
    resolve_within,
    validate_build_id,
)
from devicefarm.contracts.errors import BuildFailed, ConfigInvalid
from devicefarm.contracts.models import BuildManifest, BuildOutput, BuildRequest
from devicefarm.contracts.states import Framework

APK_NAME = "app.apk"
TOOLCHAIN_NAME = "toolchain.txt"
_AAPT2_TIMEOUT_SECONDS = 60
MAX_APK_BYTES = 1024 * 1024 * 1024
MAX_TOOLCHAIN_BYTES = 64 * 1024


@dataclass(frozen=True, slots=True)
class BuildSettings:
    """Host configuration shared by every provider.

    `worktree_root` and `output_root` are the only places a request may point at;
    `output_root` must not be inside a git worktree. `gradle_network` is `none` unless
    the operator created an `--internal` Docker network fronted by an egress proxy (see
    `docker/gradle/README.md`); `enabled_plugins` names the entry points allowed to load.
    """

    worktree_root: Path
    output_root: Path
    docker_bin: str
    gradle_image: str
    container_user: str
    limits: ContainerLimits
    gradle_network: str = "none"
    https_proxy: str | None = None
    enabled_plugins: frozenset[str] = frozenset({"prebuilt", "android-native"})

    def __post_init__(self) -> None:
        validate_image(self.gradle_image)
        validate_user(self.container_user)
        validate_network(self.gradle_network)


def _confine(request: BuildRequest, settings: BuildSettings) -> tuple[Path, Path]:
    validate_build_id(request.build_id)
    worktree = resolve_within(request.worktree, settings.worktree_root, "worktree")
    output_dir = resolve_within(request.output_dir, settings.output_root, "output_dir")
    ensure_disjoint(worktree, output_dir)
    if not worktree.is_dir():
        raise ConfigInvalid(f"worktree {worktree} is not a directory", {"field": "worktree"})
    if not output_dir.is_dir():
        raise ConfigInvalid(f"output_dir {output_dir} is not a directory", {"field": "output_dir"})
    return worktree, output_dir


def _log_path(request: BuildRequest, settings: BuildSettings) -> Path:
    # Outside output_dir: the container owns that directory and could plant a symlink here.
    return settings.output_root.resolve() / f"{request.build_id}.log"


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


async def _manifest(
    request: BuildRequest,
    framework: Framework,
    apk: Path,
    settings: BuildSettings,
    toolchain: dict[str, str],
) -> BuildManifest:
    output_dir = apk.parent
    badging = await _aapt2(request, settings, output_dir, ("dump", "badging", f"/out/{apk.name}"))
    version = await _aapt2(request, settings, output_dir, ("version",))
    return BuildManifest(
        build_id=request.build_id,
        commit_sha=request.commit_sha,
        framework=framework,
        package_id=parse_badging(badging).package_id,
        apk_sha256=await sha256_file(apk),
        toolchain={**toolchain, "aapt2": (version.splitlines() or [""])[0].strip()[:100]},
    )


class PrebuiltProvider:
    """Uses an APK already in the worktree; `project_file` names it."""

    framework = Framework.PREBUILT

    def __init__(self, settings: BuildSettings) -> None:
        self._settings = settings

    async def build(self, request: BuildRequest) -> BuildOutput:
        """Copy the named APK to `output_dir` and validate it.

        Raises:
            ConfigInvalid: `project_file` is missing, or it or a path escapes its root.
            BuildFailed: The file is not a valid APK.
        """
        worktree, output_dir = _confine(request, self._settings)
        if request.project_file is None:
            raise ConfigInvalid(
                "the prebuilt provider needs build.project_file pointing at the APK",
                {"field": "project_file"},
            )
        if ".." in Path(request.project_file).parts or Path(request.project_file).is_absolute():
            raise ConfigInvalid(
                "project_file must be a relative path without '..'", {"field": "project_file"}
            )
        resolve_within(worktree / request.project_file, worktree, "project_file")
        apk = output_dir / APK_NAME
        log = _log_path(request, self._settings)
        try:
            await asyncio.to_thread(
                copy_regular, worktree / request.project_file, apk, MAX_APK_BYTES, worktree
            )
            await asyncio.to_thread(
                create_exclusive, log, f"prebuilt: copied {request.project_file}\n".encode()
            )
            manifest = await _manifest(request, self.framework, apk, self._settings, {})
        except BaseException:
            apk.unlink(missing_ok=True)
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
        self._settings = settings

    async def build(self, request: BuildRequest) -> BuildOutput:
        """Run the container, then validate and describe the APK it left in `output_dir`.

        Raises:
            ConfigInvalid: A path escapes its root or `output_dir` is not empty.
            BuildFailed: Gradle failed or produced no valid APK.
            BuildTimeout: The container exceeded `request.timeout_seconds` and was killed.
        """
        worktree, output_dir = _confine(request, self._settings)
        if await asyncio.to_thread(lambda: any(output_dir.iterdir())):
            raise ConfigInvalid(
                f"output_dir {output_dir} must be empty before a build",
                {"field": "output_dir"},
            )
        project = resolve_within(worktree / (request.project_file or "."), worktree, "project_file")
        spec = ContainerSpec(
            name=f"devicefarm-build-{request.build_id}",
            build_id=request.build_id,
            image=self._settings.gradle_image,
            command=("build-apk", f"/src/{project.relative_to(worktree)}"),
            mounts=(
                Mount(worktree, "/src", readonly=True),
                Mount(output_dir, "/out", readonly=False),
            ),
            user=self._settings.container_user,
            limits=self._settings.limits,
            network=self._settings.gradle_network,
            timeout_seconds=request.timeout_seconds,
            https_proxy=self._settings.https_proxy,
        )
        run = await run_container(self._settings.docker_bin, spec)
        log = _log_path(request, self._settings)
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
    pairs = (line.partition("=") for line in lines if line.strip())
    return {name.strip(): value.strip()[:100] for name, _, value in pairs}


def create_prebuilt(settings: BuildSettings) -> PrebuiltProvider:
    """Entry-point factory for the `prebuilt` provider."""
    _check_roots(settings)
    return PrebuiltProvider(settings)


def create_android_native(settings: BuildSettings) -> AndroidNativeProvider:
    """Entry-point factory for the `android-native` provider."""
    _check_roots(settings)
    return AndroidNativeProvider(settings)


def _check_roots(settings: BuildSettings) -> None:
    uid = os.geteuid()
    require_private_root(settings.worktree_root, uid)
    require_private_root(settings.output_root, uid)
