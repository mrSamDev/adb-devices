from __future__ import annotations

import os
import plistlib
import stat
import zipfile
from collections.abc import Mapping
from pathlib import Path

import pytest

from devicefarm.contracts.errors import BuildFailed
from devicefarm.ios import bundle
from devicefarm.ios.bundle import PackedBundle, pack_bundle, read_info, unpack_bundle

pytestmark = pytest.mark.integration

INFO = {
    "CFBundleIdentifier": "com.example.app",
    "CFBundleSupportedPlatforms": ["iPhoneSimulator"],
    "DTSDKName": "iphonesimulator18.2",
    "CFBundleURLTypes": [{"CFBundleURLSchemes": ["Demo"]}],
}


def _self_nesting_plist() -> bytes:
    """A binary plist whose arrays nest far past the interpreter's recursion limit."""
    depth = 5000
    objects = [b"\xa1" + (i + 1).to_bytes(2, "big") for i in range(depth)] + [b"\xa0"]
    body, offsets = b"bplist00", []
    for obj in objects:
        offsets.append(len(body))
        body += obj
    table = b"".join(o.to_bytes(4, "big") for o in offsets)
    trailer = bytes(6) + bytes([4, 2]) + len(objects).to_bytes(8, "big") + bytes(8)
    return body + table + trailer + len(body).to_bytes(8, "big")


def make_app(tmp_path: Path, info: Mapping[str, object] = INFO) -> Path:
    app = tmp_path / "worktree" / "Demo.app"
    (app / "Frameworks").mkdir(parents=True)
    (app / "Info.plist").write_bytes(plistlib.dumps(info))
    (app / "Demo").write_bytes(b"binary")
    (app / "Frameworks" / "lib").write_bytes(b"lib")
    return app


def pack(tmp_path: Path, app: Path) -> PackedBundle:
    return pack_bundle(app, tmp_path / "worktree", tmp_path / "staging", tmp_path / "app.zip")


def test_pack_then_unpack_restores_an_executable_app(tmp_path: Path) -> None:
    packed = pack(tmp_path, make_app(tmp_path))
    assert packed.info.bundle_id == "com.example.app"
    assert packed.info.url_schemes == {"demo"}
    assert packed.info.sdk == "iphonesimulator18.2"
    assert len(packed.sha256) == 64
    into = tmp_path / "out"
    into.mkdir()
    app = unpack_bundle(tmp_path / "app.zip", into)
    assert app == into / "Demo.app"
    assert (app / "Frameworks" / "lib").read_bytes() == b"lib"
    assert stat.S_IMODE((app / "Demo").stat().st_mode) == 0o700


@pytest.mark.parametrize("kind", ["file", "folder", "app"])
def test_symlinks_are_not_followed(tmp_path: Path, kind: str) -> None:
    app = make_app(tmp_path)
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "key").write_text("k")
    if kind == "file":
        (app / "leak").symlink_to(secret / "key")
    elif kind == "folder":
        (app / "leak").symlink_to(secret)
    else:
        app = app.rename(tmp_path / "Real.app")
        link = tmp_path / "worktree" / "Demo.app"
        link.symlink_to(app)
        app = link
    with pytest.raises(BuildFailed, match="symlink"):
        pack(tmp_path, app)
    assert not (tmp_path / "app.zip").exists()


@pytest.mark.parametrize("name", ["Demo.ipa", "Missing.app"])
def test_only_an_app_directory_is_packed(tmp_path: Path, name: str) -> None:
    (tmp_path / "Demo.ipa").mkdir()
    with pytest.raises(BuildFailed, match=r"not an \.app directory"):
        pack(tmp_path, tmp_path / name)


def test_an_unreadable_folder_fails_instead_of_being_left_out(tmp_path: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root reads every folder")
    app = make_app(tmp_path)
    (app / "Frameworks").chmod(0)
    try:
        with pytest.raises(BuildFailed, match="cannot read"):
            pack(tmp_path, app)
    finally:
        (app / "Frameworks").chmod(0o700)


def test_a_device_build_is_refused(tmp_path: Path) -> None:
    app = make_app(tmp_path, {**INFO, "CFBundleSupportedPlatforms": ["iPhoneOS"]})
    with pytest.raises(BuildFailed, match="not built for the simulator"):
        pack(tmp_path, app)


@pytest.mark.parametrize(
    "raw",
    [
        b"not a plist",
        b'<?xml version="1.0"?><plist><dict>',
        plistlib.dumps(["a"]),
        plistlib.dumps({}),
        plistlib.dumps({"CFBundleIdentifier": "com.x-y"}),
        b"<plist><date>x</date></plist>",
        _self_nesting_plist(),
    ],
)
def test_bad_plists_are_refused(tmp_path: Path, raw: bytes) -> None:
    (tmp_path / "Info.plist").write_bytes(raw)
    with pytest.raises(BuildFailed, match="not usable"):
        read_info(tmp_path)


def test_entry_limit_counts_folders(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Three files and one folder.
    monkeypatch.setattr(bundle, "MAX_BUNDLE_ENTRIES", 3)
    with pytest.raises(BuildFailed, match="more than 3 files and folders"):
        pack(tmp_path, make_app(tmp_path))


def test_size_limit_is_over_the_whole_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = make_app(tmp_path)
    sizes = [p.stat().st_size for p in app.rglob("*") if p.is_file()]
    monkeypatch.setattr(bundle, "MAX_APK_BYTES", sum(sizes) - 1)
    assert max(sizes) < sum(sizes) - 1
    with pytest.raises(BuildFailed, match="at most"):
        pack(tmp_path, app)
    assert not (tmp_path / "staging" / "app.zip").exists()


@pytest.mark.parametrize("names", [[], ["a.txt"], ["A.app/x", "B.app/x"]])
def test_unpack_needs_exactly_one_app(tmp_path: Path, names: list[str]) -> None:
    archive = tmp_path / "app.zip"
    with zipfile.ZipFile(archive, "w") as out:
        for name in names:
            out.writestr(name, "x")
    into = tmp_path / "out"
    into.mkdir()
    with pytest.raises(BuildFailed, match=r"one \.app"):
        unpack_bundle(archive, into)


def test_unpack_of_garbage_fails(tmp_path: Path) -> None:
    (tmp_path / "app.zip").write_bytes(b"nope")
    with pytest.raises(BuildFailed, match="not a stored bundle"):
        unpack_bundle(tmp_path / "app.zip", tmp_path)
