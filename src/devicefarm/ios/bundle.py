"""Simulator `.app` bundles: validate, pack into the one file the build store keeps, unpack."""

from __future__ import annotations

import os
import plistlib
import stat
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from xml.parsers.expat import ExpatError

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from devicefarm.build.files import MAX_APK_BYTES, copy_regular, read_regular
from devicefarm.contracts.errors import BuildFailed
from devicefarm.contracts.models import PackageId

MAX_BUNDLE_ENTRIES: Final = 20_000
_MAX_PLIST_BYTES: Final = 1024 * 1024
_SIMULATOR_PLATFORM: Final = "iPhoneSimulator"


class _UrlType(BaseModel):
    model_config = ConfigDict(frozen=True, extra="ignore")

    schemes: tuple[str, ...] = Field(default=(), alias="CFBundleURLSchemes")


class BundleInfo(BaseModel):
    """The `Info.plist` keys the farm uses; the many others are Apple's or the app's own."""

    model_config = ConfigDict(frozen=True, extra="ignore")

    bundle_id: PackageId = Field(alias="CFBundleIdentifier")
    platforms: tuple[str, ...] = Field(default=(), alias="CFBundleSupportedPlatforms")
    sdk: str = Field(default="unknown", alias="DTSDKName", max_length=100)
    url_types: tuple[_UrlType, ...] = Field(default=(), alias="CFBundleURLTypes")

    @property
    def url_schemes(self) -> frozenset[str]:
        """Lower-cased URL schemes the app registers."""
        return frozenset(s.lower() for entry in self.url_types for s in entry.schemes)


def read_info(app: Path) -> BundleInfo:
    """Read `app/Info.plist`.

    Raises:
        BuildFailed: It is missing, not a plist, or has no bundle ID the farm accepts.
    """
    raw = read_regular(app / "Info.plist", _MAX_PLIST_BYTES)
    try:
        return BundleInfo.model_validate(plistlib.loads(raw))
    # `plistlib` has no single error type: malformed input surfaces as whatever its parser
    # tripped over.
    except (
        plistlib.InvalidFileException,
        ExpatError,
        ValidationError,
        ValueError,
        AttributeError,
        TypeError,
        IndexError,
        KeyError,
        OverflowError,
        RecursionError,
    ) as err:
        raise BuildFailed(
            f"{app.name}/Info.plist is not usable; it needs a CFBundleIdentifier of letters, "
            "digits, '_' and '.' (hyphens are not supported yet)",
            {"bundle": app.name},
        ) from err


@dataclass(frozen=True, slots=True)
class PackedBundle:
    """What `pack_bundle` wrote."""

    info: BundleInfo
    sha256: str


def pack_bundle(app: Path, worktree: Path, staging: Path, archive: Path) -> PackedBundle:
    """Copy `app` out of the untrusted worktree, validate the copy and zip it to `archive`.

    Raises:
        BuildFailed: `app` is not a simulator bundle, holds a symlink or special file, or is
            over the entry-count or size limit.
    """
    if app.suffix != ".app" or not app.is_dir():
        raise BuildFailed(f"{app} is not an .app directory", {"path": str(app)})
    staged = staging / app.name
    staged.mkdir(mode=0o700, parents=True)
    _copy_tree(app, worktree, staged)
    info = read_info(staged)
    if _SIMULATOR_PLATFORM not in info.platforms:
        raise BuildFailed(
            f"{app.name} is not built for the simulator; build it with `-sdk iphonesimulator`",
            {"platforms": ",".join(info.platforms)[:100]},
        )
    packed = staging / archive.name
    with zipfile.ZipFile(packed, "x", zipfile.ZIP_STORED) as bundle:
        for path in sorted(staged.rglob("*")):
            bundle.write(path, path.relative_to(staging))
    return PackedBundle(info, copy_regular(packed, archive, MAX_APK_BYTES))


def _copy_tree(app: Path, worktree: Path, staged: Path) -> None:
    entries, total = 0, 0
    for directory, folders, names in os.walk(app, onerror=_unreadable):
        here = Path(directory)
        target = staged / here.relative_to(app)
        entries += len(folders) + len(names)
        if entries > MAX_BUNDLE_ENTRIES:
            raise BuildFailed(
                f"{app.name} has more than {MAX_BUNDLE_ENTRIES} files and folders",
                {"bundle": app.name},
            )
        for folder in folders:
            if (here / folder).is_symlink():
                raise BuildFailed(f"{app.name} holds a symlink: {folder}", {"bundle": app.name})
            (target / folder).mkdir(mode=0o700)
        for name in names:
            copy_regular(here / name, target / name, MAX_APK_BYTES - total, worktree)
            total += (target / name).stat().st_size


def _unreadable(err: OSError) -> None:
    # os.walk otherwise skips the folder and the stored app is silently incomplete.
    raise BuildFailed(
        f"cannot read {err.filename} in the bundle: {err.strerror}", {"path": str(err.filename)}
    ) from err


def unpack_bundle(archive: Path, into: Path) -> Path:
    """Extract a stored build into the private directory `into` and return its `.app`.

    Raises:
        BuildFailed: The archive does not hold exactly one `.app`.
    """
    try:
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(into)
    except (OSError, zipfile.BadZipFile) as err:
        raise BuildFailed(f"{archive} is not a stored bundle", {"path": str(archive)}) from err
    entries = list(into.iterdir())
    if len(entries) != 1 or entries[0].suffix != ".app":
        raise BuildFailed(f"{archive} does not hold one .app", {"path": str(archive)})
    # The copy out of the worktree drops modes, and which files are executable cannot be told
    # from the name; the directory is private and temporary, so all of them are.
    for path in entries[0].rglob("*"):
        path.chmod(stat.S_IRWXU)
    return entries[0]
