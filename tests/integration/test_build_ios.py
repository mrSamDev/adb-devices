import asyncio
import hashlib
import os
import plistlib
import threading
import zipfile
from pathlib import Path

import pytest

from devicefarm.build.ios import IosSimulatorProvider
from devicefarm.build.providers import BuildRoots
from devicefarm.build.store import BuildStore
from devicefarm.contracts.errors import BuildFailed, BuildTimeout, ConfigInvalid
from devicefarm.contracts.ids import BuildId
from devicefarm.contracts.models import BuildRequest
from devicefarm.contracts.states import Framework

pytestmark = pytest.mark.integration


def roots_for(tmp_path: Path) -> BuildRoots:
    for name in ("worktrees", "outputs", "logs"):
        (tmp_path / name).mkdir(exist_ok=True)
        (tmp_path / name).chmod(0o700)
    return BuildRoots(tmp_path / "worktrees", tmp_path / "outputs", tmp_path / "logs")


def request_for(
    tmp_path: Path, project_file: str | None = "build/Demo.app", timeout_seconds: int = 30
) -> BuildRequest:
    worktree = tmp_path / "worktrees" / "repo"
    output_dir = tmp_path / "outputs" / "b1"
    worktree.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    return BuildRequest(
        build_id=BuildId("b1"),
        commit_sha="c" * 40,
        worktree=worktree,
        output_dir=output_dir,
        project_file=project_file,
        timeout_seconds=timeout_seconds,
    )


def make_app(app: Path, platform: str = "iPhoneSimulator") -> Path:
    app.mkdir(parents=True)
    info = {
        "CFBundleIdentifier": "com.example.demo",
        "CFBundleSupportedPlatforms": [platform],
        "DTSDKName": "iphonesimulator18.1",
    }
    (app / "Info.plist").write_bytes(plistlib.dumps(info))
    (app / "Demo").write_bytes(b"binary")
    return app


async def test_app_is_packed_and_described_by_its_manifest(tmp_path: Path) -> None:
    provider = IosSimulatorProvider(roots_for(tmp_path))
    request = request_for(tmp_path)
    make_app(request.worktree / "build" / "Demo.app")

    out = await provider.build(request)

    assert out.apk_path == request.output_dir / "app.zip"
    with zipfile.ZipFile(out.apk_path) as archive:
        assert archive.read("Demo.app/Demo") == b"binary"
    assert out.manifest.framework is Framework.IOS_SIMULATOR
    assert out.manifest.package_id == "com.example.demo"
    assert out.manifest.commit_sha == "c" * 40
    assert out.manifest.apk_sha256 == hashlib.sha256(out.apk_path.read_bytes()).hexdigest()
    assert out.manifest.toolchain == {"sdk": "iphonesimulator18.1"}
    assert out.log_path.read_text() == "ios-simulator: packed build/Demo.app\n"
    assert sorted(p.name for p in (tmp_path / "logs").iterdir()) == ["b1.log"]


async def test_published_build_keeps_the_zip_name(tmp_path: Path) -> None:
    provider = IosSimulatorProvider(roots_for(tmp_path))
    request = request_for(tmp_path)
    make_app(request.worktree / "build" / "Demo.app")
    store = BuildStore(tmp_path / "store", os.geteuid())

    stored = await store.publish(await provider.build(request))

    assert stored.apk_path == tmp_path / "store" / "b1" / "app.zip"
    assert zipfile.is_zipfile(stored.apk_path)


@pytest.mark.parametrize("project_file", [None, "../Demo.app", "/abs/Demo.app"])
async def test_unusable_project_file_is_rejected(tmp_path: Path, project_file: str | None) -> None:
    provider = IosSimulatorProvider(roots_for(tmp_path))
    with pytest.raises(ConfigInvalid) as err:
        await provider.build(request_for(tmp_path, project_file))
    assert err.value.details["field"] == "project_file"


async def test_app_symlinked_out_of_the_worktree_is_rejected(tmp_path: Path) -> None:
    provider = IosSimulatorProvider(roots_for(tmp_path))
    request = request_for(tmp_path, "Demo.app")
    (request.worktree / "Demo.app").symlink_to(make_app(tmp_path / "elsewhere" / "Demo.app"))
    with pytest.raises(ConfigInvalid):
        await provider.build(request)
    assert not (request.output_dir / "app.zip").exists()


async def test_app_reached_through_a_symlink_inside_the_worktree_is_rejected(
    tmp_path: Path,
) -> None:
    provider = IosSimulatorProvider(roots_for(tmp_path))
    request = request_for(tmp_path, "Alias.app")
    (request.worktree / "Alias.app").symlink_to(make_app(request.worktree / "Demo.app"))
    with pytest.raises(BuildFailed):
        await provider.build(request)
    assert not (request.output_dir / "app.zip").exists()


async def test_device_build_is_rejected_and_leaves_nothing(tmp_path: Path) -> None:
    provider = IosSimulatorProvider(roots_for(tmp_path))
    request = request_for(tmp_path)
    make_app(request.worktree / "build" / "Demo.app", platform="iPhoneOS")
    with pytest.raises(BuildFailed):
        await provider.build(request)
    assert list(request.output_dir.iterdir()) == []
    assert list((tmp_path / "logs").iterdir()) == []


async def test_existing_archive_is_not_overwritten_or_removed(tmp_path: Path) -> None:
    provider = IosSimulatorProvider(roots_for(tmp_path))
    request = request_for(tmp_path)
    make_app(request.worktree / "build" / "Demo.app")
    (request.output_dir / "app.zip").write_bytes(b"earlier")
    with pytest.raises(BuildFailed):
        await provider.build(request)
    assert (request.output_dir / "app.zip").read_bytes() == b"earlier"


@pytest.mark.parametrize("interrupt", ["timeout", "cancel"])
async def test_interrupted_build_waits_for_the_packer_and_removes_its_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interrupt: str
) -> None:
    provider = IosSimulatorProvider(roots_for(tmp_path))
    request = request_for(tmp_path, timeout_seconds=1 if interrupt == "timeout" else 30)
    make_app(request.worktree / "build" / "Demo.app")
    started = threading.Event()
    release = threading.Event()

    def slow_pack(app: Path, worktree: Path, staging: Path, archive: Path) -> None:
        started.set()
        release.wait()
        archive.write_bytes(b"late")

    monkeypatch.setattr("devicefarm.build.ios.pack_bundle", slow_pack)
    task = asyncio.create_task(provider.build(request))
    await asyncio.to_thread(started.wait)
    if interrupt == "cancel":
        task.cancel()
    else:
        # The deadline is asyncio's own, so no injected Clock can advance it.
        await asyncio.wait({task}, timeout=1.2)
    assert not task.done()
    release.set()

    with pytest.raises(BuildTimeout if interrupt == "timeout" else asyncio.CancelledError):
        await task
    assert list(request.output_dir.iterdir()) == []


@pytest.mark.parametrize("root", ["worktrees", "outputs", "logs"])
def test_root_writable_by_others_is_rejected(tmp_path: Path, root: str) -> None:
    roots = roots_for(tmp_path)
    (tmp_path / root).chmod(0o777)
    with pytest.raises(ConfigInvalid):
        IosSimulatorProvider(roots)


def test_overlapping_roots_are_rejected(tmp_path: Path) -> None:
    roots = roots_for(tmp_path)
    with pytest.raises(ConfigInvalid):
        IosSimulatorProvider(BuildRoots(roots.worktree_root, roots.log_root, roots.log_root))
