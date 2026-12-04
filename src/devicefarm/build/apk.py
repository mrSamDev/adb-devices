"""APK validation: package identity from `aapt2 dump badging`, and the SHA-256."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

from pydantic import TypeAdapter, ValidationError

from devicefarm.contracts.errors import BuildFailed
from devicefarm.contracts.models import PackageId

_PACKAGE_LINE: Final = re.compile(r"^package: (?P<attrs>.+)$", re.MULTILINE)
_ATTRIBUTE: Final = re.compile(r"(?P<key>[A-Za-z]+)='(?P<value>[^']*)'")
_MAX_VERSION_NAME: Final = 100
_PACKAGE_ID: Final = TypeAdapter(PackageId)


@dataclass(frozen=True, slots=True)
class ApkIdentity:
    """Fields of the `package:` line that the farm records."""

    package_id: str
    version_code: int
    version_name: str | None


def parse_badging(text: str) -> ApkIdentity:
    """Parse the `package:` line of `aapt2 dump badging` output.

    The text comes from an untrusted APK, so `versionName` is length-capped.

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
        version_name=attrs["versionName"][:_MAX_VERSION_NAME] if "versionName" in attrs else None,
    )
