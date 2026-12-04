"""APK validation: package identity from `aapt2 dump badging`, and the SHA-256."""

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from pydantic import TypeAdapter, ValidationError

from devicefarm.build.process import ProcessTimeout, run_process
from devicefarm.contracts.errors import BuildFailed
from devicefarm.contracts.models import PackageId

_PACKAGE_LINE: Final = re.compile(r"^package: (?P<attrs>.+)$", re.MULTILINE)
_ATTRIBUTE: Final = re.compile(r"(?P<key>[A-Za-z]+)='(?P<value>[^']*)'")
_AAPT2_TIMEOUT_SECONDS: Final = 60
_AAPT2_MAX_OUTPUT_BYTES: Final = 1024 * 1024
_PACKAGE_ID: Final = TypeAdapter(PackageId)


@dataclass(frozen=True, slots=True)
class ApkIdentity:
    """Fields of the `package:` line that the farm records."""

    package_id: str
    version_code: int
    version_name: str | None


def parse_badging(text: str) -> ApkIdentity:
    """Parse the `package:` line of `aapt2 dump badging` output.

    Raises:
        BuildFailed: There is no `package:` line, or its name or versionCode is missing
            or invalid.
    """
    line = _PACKAGE_LINE.search(text)
    if line is None:
        raise BuildFailed("aapt2 output has no 'package:' line; the file is not a valid APK")
    attrs = {m["key"]: m["value"] for m in _ATTRIBUTE.finditer(line["attrs"])}
    name = attrs.get("name", "")
    try:
        package_id = _PACKAGE_ID.validate_python(name)
    except ValidationError as err:
        raise BuildFailed("APK declares an invalid package ID", {"package_id": name[:100]}) from err
    if not attrs.get("versionCode", "").isdecimal():
        raise BuildFailed("APK has no numeric versionCode", {"package_id": package_id})
    return ApkIdentity(
        package_id=package_id,
        version_code=int(attrs["versionCode"]),
        version_name=attrs.get("versionName"),
    )


async def dump_badging(aapt2: Path, apk: Path) -> ApkIdentity:
    """Run `aapt2 dump badging` on `apk` and parse its identity.

    Raises:
        BuildFailed: aapt2 rejected the file, timed out, or reported an invalid identity.
    """
    try:
        result = await run_process(
            [str(aapt2), "dump", "badging", str(apk)],
            _AAPT2_TIMEOUT_SECONDS,
            _AAPT2_MAX_OUTPUT_BYTES,
        )
    except ProcessTimeout as err:
        raise BuildFailed("aapt2 timed out reading the APK", {"apk": str(apk)}) from err
    if result.returncode != 0:
        raise BuildFailed(
            "aapt2 could not read the APK; it is not a valid APK",
            {"apk": str(apk), "exit_code": result.returncode},
        )
    return parse_badging(result.output.decode("utf-8", errors="replace"))


async def aapt2_version(aapt2: Path) -> str:
    """Return the first line of `aapt2 version`, recorded in the manifest toolchain."""
    result = await run_process([str(aapt2), "version"], _AAPT2_TIMEOUT_SECONDS, 4096)
    first_line = result.output.decode("utf-8", errors="replace").splitlines()
    if result.returncode != 0 or not first_line:
        raise BuildFailed("aapt2 version failed; check the aapt2 path", {"aapt2": str(aapt2)})
    return first_line[0].strip()


def sha256_file_blocking(path: Path) -> str:
    """Hex SHA-256 of `path`; for code already running in a worker thread."""
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


async def sha256_file(path: Path) -> str:
    """Return the hex SHA-256 of `path`, hashed off the event loop."""
    return await asyncio.to_thread(sha256_file_blocking, path)
