"""BuildProvider that writes a recorded APK instead of running a toolchain."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

from devicefarm.contracts.errors import DeviceFarmError
from devicefarm.contracts.models import BuildOutput, BuildRequest
from devicefarm.contracts.states import Framework


class FakeBuildProvider:
    """Copies `apk` into the request's output dir, or raises the configured `failure`.

    Args:
        framework: Framework to report.
        apk: Bytes written as `app.apk`.
        toolchain: Versions reported in the output.
        failure: Raised instead of building, e.g. `BuildTimeout` or `BuildFailed`.
    """

    def __init__(
        self,
        framework: Framework,
        apk: bytes,
        toolchain: Mapping[str, str],
        failure: DeviceFarmError | None = None,
    ) -> None:
        self._framework = framework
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
        return BuildOutput(apk_path=apk_path, log_path=log_path, toolchain=self._toolchain)
