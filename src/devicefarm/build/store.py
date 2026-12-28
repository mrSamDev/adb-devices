"""Immutable, write-once storage for finished builds."""

from __future__ import annotations

import asyncio
import shutil
import stat
from pathlib import Path

from devicefarm.build.files import MAX_APK_BYTES, MAX_LOG_BYTES, copy_regular
from devicefarm.build.paths import require_private_root, resolve_within, validate_build_id
from devicefarm.contracts.errors import BuildFailed
from devicefarm.contracts.ids import BuildId
from devicefarm.contracts.models import BuildManifest, BuildOutput

_READ_ONLY_FILE = stat.S_IRUSR | stat.S_IRGRP | stat.S_IROTH
_READ_ONLY_DIR = _READ_ONLY_FILE | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH


def _verify_checksum(copied_sha256: str, manifest: BuildManifest) -> None:
    if copied_sha256 != manifest.apk_sha256:
        raise BuildFailed(
            "APK changed between validation and storage; rebuild",
            {"build_id": manifest.build_id},
        )


class BuildStore:
    """Stores each build under `<root>/<build_id>/` and never changes it afterwards.

    Args:
        root: Storage directory, created 0700 if missing. Must live outside every git
            worktree; the caller owns that guarantee because only it knows where
            worktrees are.
        owner_uid: The farm user; the root and its ancestors must be private to it.

    Raises:
        ConfigInvalid: The root is not private to `owner_uid`.
    """

    def __init__(self, root: Path, owner_uid: int) -> None:
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        require_private_root(root, owner_uid)
        self._root = root.resolve()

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
        try:
            target.mkdir()
        except FileExistsError as err:
            raise BuildFailed(
                f"build {manifest.build_id} is already stored and cannot be replaced; "
                "use a new build ID",
                {"build_id": manifest.build_id},
            ) from err
        # The suffix tells the platform adapter what it holds (`.apk`, or a zipped `.app`).
        apk = target / f"app{output.apk_path.suffix}"
        log = target / "build.log"
        try:
            copied_sha256 = copy_regular(output.apk_path, apk, MAX_APK_BYTES)
            copy_regular(output.log_path, log, MAX_LOG_BYTES)
            (target / "manifest.json").write_text(manifest.model_dump_json(indent=2))
            _verify_checksum(copied_sha256, manifest)
        except BaseException:
            shutil.rmtree(target)
            raise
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
