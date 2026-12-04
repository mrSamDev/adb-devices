"""BuildProvider that writes a recorded APK instead of running a toolchain."""

from __future__ import annotations

import asyncio
import hashlib
from collections.abc import Mapping

from devicefarm.contracts.errors import DeviceFarmError
from devicefarm.contracts.models import BuildManifest, BuildOutput, BuildRequest
from devicefarm.contracts.states import Framework


class FakeBuildProvider:
    """Copies `apk` into the request's output dir, or raises the configured `failure`.

    Args:
        framework: Framework to report.
        package_id: Package the APK claims to contain.
        apk: Bytes written as `app.apk`.
        toolchain: Versions reported in the output.
        failure: Raised instead of building, e.g. `BuildTimeout` or `BuildFailed`.
    """

    def __init__(
        self,
        framework: Framework,
        package_id: str,
        apk: bytes,
        toolchain: Mapping[str, str],
        failure: DeviceFarmError | None = None,
    ) -> None:
        self._framework = framework
        self._package_id = package_id
        self._apk = apk
        self._toolchain = dict(toolchain)
        self._failure = failure

    @property
    def framework(self) -> Framework:
        return self._framework

    async def build(self, request: BuildRequest) -> BuildOutput:
        if self._failure is not None:
            raise self._failure
        apk_path = request.output_dir / "app.apk"
        log_path = request.output_dir / "build.log"
        await asyncio.to_thread(apk_path.write_bytes, self._apk)
        await asyncio.to_thread(log_path.write_text, f"fake build {request.build_id}\n")
        manifest = BuildManifest(
            build_id=request.build_id,
            commit_sha=request.commit_sha,
            framework=self._framework,
            package_id=self._package_id,
            apk_sha256=hashlib.sha256(self._apk).hexdigest(),
            toolchain=self._toolchain,
        )
        return BuildOutput(apk_path=apk_path, log_path=log_path, manifest=manifest)
