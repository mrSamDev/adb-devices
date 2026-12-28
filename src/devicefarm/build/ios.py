"""The `ios-simulator` build provider.

It takes an already built simulator `.app`: Xcode cannot run in the Docker sandbox, and
running `xcodebuild` on the host would give up build isolation.
"""

from __future__ import annotations

import asyncio
import shutil
from pathlib import Path
from typing import Final

from devicefarm.build.files import create_exclusive
from devicefarm.build.providers import (
    BuildRoots,
    confine,
    fresh_log_path,
    named_source,
    prepare_roots,
)
from devicefarm.contracts.errors import BuildTimeout
from devicefarm.contracts.models import BuildManifest, BuildOutput, BuildRequest
from devicefarm.contracts.states import Framework
from devicefarm.ios.bundle import PackedBundle, pack_bundle

ARCHIVE_NAME: Final = "app.zip"


def _pack(app: Path, worktree: Path, staging: Path, archive: Path) -> PackedBundle:
    shutil.rmtree(staging, ignore_errors=True)
    staging.mkdir(mode=0o700)
    try:
        return pack_bundle(app, worktree, staging, archive)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


class IosSimulatorProvider:
    """Packs the `.app` directory that `project_file` names into `app.zip`."""

    framework = Framework.IOS_SIMULATOR

    def __init__(self, roots: BuildRoots) -> None:
        self._roots = prepare_roots(roots)

    async def build(self, request: BuildRequest) -> BuildOutput:
        """Copy, validate and zip the app into `output_dir`.

        Returns:
            The build, with `apk_path` naming the zip.

        Raises:
            ConfigInvalid: `project_file` is missing, or it or a path escapes its root.
            BuildFailed: It is not a simulator `.app`, or holds a symlink or too much.
            BuildTimeout: Work exceeded `request.timeout_seconds`.
        """
        worktree, output_dir = confine(request, self._roots)
        app = named_source(request, worktree, "the simulator .app directory")
        archive = output_dir / ARCHIVE_NAME
        log = fresh_log_path(request, self._roots)
        staging = self._roots.log_root / f"{request.build_id}.verify"
        pack = asyncio.create_task(asyncio.to_thread(_pack, app, worktree, staging, archive))
        try:
            async with asyncio.timeout(request.timeout_seconds):
                packed = await asyncio.shield(pack)
                await asyncio.to_thread(
                    create_exclusive,
                    log,
                    f"ios-simulator: packed {request.project_file}\n".encode(),
                )
        except BaseException as err:
            # The packing thread cannot be cancelled; wait for it so an archive it writes
            # late is removed. An app.zip this run did not create is kept.
            await asyncio.wait({pack})
            if not pack.cancelled() and pack.exception() is None:
                archive.unlink(missing_ok=True)
            if isinstance(err, TimeoutError):
                raise BuildTimeout(
                    f"ios-simulator build {request.build_id} exceeded {request.timeout_seconds}s",
                    {"build_id": request.build_id, "timeout_seconds": request.timeout_seconds},
                ) from err
            raise
        manifest = BuildManifest(
            build_id=request.build_id,
            commit_sha=request.commit_sha,
            framework=self.framework,
            package_id=packed.info.bundle_id,
            apk_sha256=packed.sha256,
            toolchain={"sdk": packed.info.sdk},
        )
        return BuildOutput(apk_path=archive, log_path=log, manifest=manifest)
