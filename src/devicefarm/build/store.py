"""Immutable, write-once storage for finished builds."""

from __future__ import annotations

import asyncio
import shutil
import stat
from pathlib import Path

from devicefarm.build.apk import sha256_file_blocking
from devicefarm.build.paths import resolve_within, validate_build_id
from devicefarm.contracts.errors import BuildFailed
from devicefarm.contracts.ids import BuildId
from devicefarm.contracts.models import BuildManifest, BuildOutput

_READ_ONLY_FILE = stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH
_READ_ONLY_DIR = _READ_ONLY_FILE | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH


class BuildStore:
    """Stores each build under `<root>/<build_id>/` and never changes it afterwards.

    Args:
        root: Storage directory. Must live outside every git worktree; the caller owns
            that guarantee because only it knows where worktrees are.
    """

    def __init__(self, root: Path) -> None:
        self._root = root

    async def publish(self, output: BuildOutput) -> BuildOutput:
        """Copy a finished build into the store, verify its checksum, and lock it.

        Returns:
            The same build with paths pointing at the stored, read-only copies.

        Raises:
            BuildFailed: This build ID is already stored, or the APK no longer matches
                `manifest.apk_sha256`.
        """
        return await asyncio.to_thread(self._publish, output)

    def _publish(self, output: BuildOutput) -> BuildOutput:
        manifest = output.manifest
        validate_build_id(manifest.build_id)
        target = resolve_within(self._root / manifest.build_id, self._root, "build_id")
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            target.mkdir()
        except FileExistsError as err:
            raise BuildFailed(
                f"build {manifest.build_id} is already stored and cannot be replaced; "
                "use a new build ID",
                {"build_id": manifest.build_id},
            ) from err
        apk = target / "app.apk"
        log = target / "build.log"
        shutil.copyfile(output.apk_path, apk)
        shutil.copyfile(output.log_path, log)
        (target / "manifest.json").write_text(manifest.model_dump_json(indent=2))
        if sha256_file_blocking(apk) != manifest.apk_sha256:
            shutil.rmtree(target)
            raise BuildFailed(
                "APK changed between validation and storage; rebuild",
                {"build_id": manifest.build_id},
            )
        for file in target.iterdir():
            file.chmod(_READ_ONLY_FILE)
        target.chmod(_READ_ONLY_DIR)
        return BuildOutput(apk_path=apk, log_path=log, manifest=manifest)

    async def load_manifest(self, build_id: BuildId) -> BuildManifest:
        """Read a stored build's manifest.

        Raises:
            BuildFailed: No build with this ID is stored.
        """
        validate_build_id(build_id)
        path = self._root / build_id / "manifest.json"
        try:
            text = await asyncio.to_thread(path.read_text)
        except FileNotFoundError as err:
            raise BuildFailed(f"no stored build {build_id}", {"build_id": build_id}) from err
        return BuildManifest.model_validate_json(text)
