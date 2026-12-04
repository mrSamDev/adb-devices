import hashlib
import os
import stat
from pathlib import Path

import pytest

from devicefarm.build.store import BuildStore
from devicefarm.contracts.errors import BuildFailed, ConfigInvalid
from devicefarm.contracts.ids import BuildId
from devicefarm.contracts.models import BuildManifest, BuildOutput
from devicefarm.contracts.states import Framework

pytestmark = pytest.mark.integration

APK = b"apk-bytes"


def make_output(tmp_path: Path, build_id: str = "b1", sha: str | None = None) -> BuildOutput:
    src = tmp_path / "scratch"
    src.mkdir(exist_ok=True)
    (src / "app.apk").write_bytes(APK)
    (src / "build.log").write_text("log")
    manifest = BuildManifest(
        build_id=BuildId(build_id),
        commit_sha="a" * 40,
        framework=Framework.PREBUILT,
        package_id="com.example.app",
        apk_sha256=sha or hashlib.sha256(APK).hexdigest(),
        toolchain={},
    )
    return BuildOutput(apk_path=src / "app.apk", log_path=src / "build.log", manifest=manifest)


async def test_publish_copies_and_locks_files(tmp_path: Path) -> None:
    store = BuildStore(tmp_path / "store", os.geteuid())
    stored = await store.publish(make_output(tmp_path))
    assert stored.apk_path == tmp_path / "store" / "b1" / "app.apk"
    assert stored.apk_path.read_bytes() == APK
    for path in (stored.apk_path, stored.log_path, stored.apk_path.parent / "manifest.json"):
        assert stat.S_IMODE(path.stat().st_mode) == 0o444
    assert stat.S_IMODE(stored.apk_path.parent.stat().st_mode) == 0o555


async def test_stored_build_cannot_be_modified(tmp_path: Path) -> None:
    store = BuildStore(tmp_path / "store", os.geteuid())
    stored = await store.publish(make_output(tmp_path))
    if os.geteuid() == 0:
        pytest.skip("root bypasses file permissions")
    with pytest.raises(PermissionError):
        stored.apk_path.write_bytes(b"tampered")
    with pytest.raises(PermissionError):
        (stored.apk_path.parent / "extra").write_bytes(b"x")


async def test_publishing_same_build_id_twice_fails_and_keeps_original(tmp_path: Path) -> None:
    store = BuildStore(tmp_path / "store", os.geteuid())
    stored = await store.publish(make_output(tmp_path))
    with pytest.raises(BuildFailed) as err:
        await store.publish(make_output(tmp_path))
    assert err.value.details["build_id"] == "b1"
    assert stored.apk_path.read_bytes() == APK


async def test_checksum_mismatch_is_rejected_and_nothing_is_left(tmp_path: Path) -> None:
    store = BuildStore(tmp_path / "store", os.geteuid())
    with pytest.raises(BuildFailed):
        await store.publish(make_output(tmp_path, sha="0" * 64))
    assert not (tmp_path / "store" / "b1").exists()


@pytest.mark.parametrize("build_id", ["../escape", "a/b", ".."])
async def test_traversing_build_id_is_rejected(tmp_path: Path, build_id: str) -> None:
    store = BuildStore(tmp_path / "store", os.geteuid())
    with pytest.raises(ConfigInvalid):
        await store.publish(make_output(tmp_path, build_id=build_id))
    with pytest.raises(ConfigInvalid):
        await store.load_manifest(BuildId(build_id))


async def test_load_manifest_round_trips(tmp_path: Path) -> None:
    store = BuildStore(tmp_path / "store", os.geteuid())
    output = make_output(tmp_path)
    await store.publish(output)
    assert await store.load_manifest(BuildId("b1")) == output.manifest


async def test_load_missing_manifest_raises(tmp_path: Path) -> None:
    with pytest.raises(BuildFailed):
        await BuildStore(tmp_path / "store", os.geteuid()).load_manifest(BuildId("nope"))


async def test_symlinked_log_is_not_copied_into_the_store(tmp_path: Path) -> None:
    secret = tmp_path / "adbkey"
    secret.write_text("PRIVATE KEY")
    output = make_output(tmp_path)
    output.log_path.unlink()
    output.log_path.symlink_to(secret)
    with pytest.raises(BuildFailed):
        await BuildStore(tmp_path / "store", os.geteuid()).publish(output)
    assert not (tmp_path / "store" / "b1").exists()


async def test_failure_midway_leaves_no_partial_directory(tmp_path: Path) -> None:
    output = make_output(tmp_path)
    output.log_path.unlink()
    with pytest.raises(BuildFailed):
        await BuildStore(tmp_path / "store", os.geteuid()).publish(output)
    assert not (tmp_path / "store" / "b1").exists()
