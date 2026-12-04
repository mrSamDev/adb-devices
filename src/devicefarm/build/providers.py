"""The `prebuilt` and `android-native` build providers."""

from __future__ import annotations

import asyncio
import shutil
from dataclasses import dataclass
from pathlib import Path

from devicefarm.build.apk import aapt2_version, dump_badging, sha256_file
from devicefarm.build.docker import ContainerLimits, ContainerSpec, run_container
from devicefarm.build.paths import ensure_disjoint, resolve_within, validate_build_id
from devicefarm.contracts.errors import BuildFailed, ConfigInvalid
from devicefarm.contracts.models import BuildManifest, BuildOutput, BuildRequest
from devicefarm.contracts.states import Framework

APK_NAME = "app.apk"
LOG_NAME = "build.log"
TOOLCHAIN_NAME = "toolchain.txt"


@dataclass(frozen=True, slots=True)
class BuildSettings:
    """Host configuration shared by every provider.

    `worktree_root` and `output_root` are the only places a request may point at;
    `output_root` must not be inside a git worktree.
    """

    worktree_root: Path
    output_root: Path
    aapt2: Path
    docker_bin: str
    gradle_image: str
    container_user: str
    limits: ContainerLimits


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


async def _manifest(
    request: BuildRequest,
    framework: Framework,
    apk: Path,
    settings: BuildSettings,
    toolchain: dict[str, str],
) -> BuildManifest:
    identity = await dump_badging(settings.aapt2, apk)
    return BuildManifest(
        build_id=request.build_id,
        commit_sha=request.commit_sha,
        framework=framework,
        package_id=identity.package_id,
        apk_sha256=await sha256_file(apk),
        toolchain={**toolchain, "aapt2": await aapt2_version(settings.aapt2)},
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
        source = resolve_within(worktree / request.project_file, worktree, "project_file")
        if not source.is_file():
            raise BuildFailed(f"prebuilt APK {source} does not exist", {"field": "project_file"})
        apk = output_dir / APK_NAME
        log = output_dir / LOG_NAME
        await asyncio.to_thread(shutil.copyfile, source, apk)
        await asyncio.to_thread(log.write_text, f"prebuilt: copied {request.project_file}\n")
        manifest = await _manifest(request, self.framework, apk, self._settings, {})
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
            build_id=request.build_id,
            image=self._settings.gradle_image,
            command=("build-apk", f"/src/{project.relative_to(worktree)}"),
            worktree=worktree,
            output_dir=output_dir,
            user=self._settings.container_user,
            limits=self._settings.limits,
            timeout_seconds=request.timeout_seconds,
        )
        run = await run_container(self._settings.docker_bin, spec)
        log = output_dir / LOG_NAME
        await asyncio.to_thread(log.write_bytes, run.output)
        if run.returncode != 0:
            raise BuildFailed(
                f"build {request.build_id} failed with exit code {run.returncode}; see {log}",
                {"build_id": request.build_id, "exit_code": run.returncode},
            )
        apk = output_dir / APK_NAME
        if apk.is_symlink() or not apk.is_file():
            raise BuildFailed(
                f"build {request.build_id} produced no regular {APK_NAME}; see {log}",
                {"build_id": request.build_id},
            )
        toolchain = await asyncio.to_thread(_read_toolchain, output_dir / TOOLCHAIN_NAME)
        manifest = await _manifest(request, self.framework, apk, self._settings, toolchain)
        return BuildOutput(apk_path=apk, log_path=log, manifest=manifest)


def _read_toolchain(path: Path) -> dict[str, str]:
    if not path.is_file() or path.is_symlink():
        raise BuildFailed(f"build wrote no {TOOLCHAIN_NAME}; the image is not a devicefarm image")
    pairs = (line.partition("=") for line in path.read_text().splitlines() if line.strip())
    return {name.strip(): value.strip() for name, _, value in pairs}


def create_prebuilt(settings: BuildSettings) -> PrebuiltProvider:
    """Entry-point factory for the `prebuilt` provider."""
    return PrebuiltProvider(settings)


def create_android_native(settings: BuildSettings) -> AndroidNativeProvider:
    """Entry-point factory for the `android-native` provider."""
    return AndroidNativeProvider(settings)
