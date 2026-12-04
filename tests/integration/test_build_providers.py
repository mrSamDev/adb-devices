import hashlib
import stat
import sys
from pathlib import Path

import pytest

from devicefarm.build.docker import ContainerLimits
from devicefarm.build.plugins import ENTRY_POINT_GROUP, discover_providers, installed_entry_points
from devicefarm.build.providers import (
    AndroidNativeProvider,
    BuildSettings,
    PrebuiltProvider,
)
from devicefarm.contracts.errors import BuildFailed, BuildTimeout, ConfigInvalid
from devicefarm.contracts.ids import BuildId
from devicefarm.contracts.models import BuildRequest
from devicefarm.contracts.states import Framework

pytestmark = pytest.mark.integration

BADGING = "package: name='com.example.sample' versionCode='7' versionName='1.0'\n"


def settings_for(tmp_path: Path, docker: str = "docker") -> BuildSettings:
    aapt2 = tmp_path / "aapt2"
    aapt2.write_text(
        f"#!{sys.executable}\nimport sys\n"
        f"sys.stdout.write('AAPT2 9.9\\n' if sys.argv[1] == 'version' else {BADGING!r})\n"
    )
    aapt2.chmod(aapt2.stat().st_mode | stat.S_IXUSR)
    for name in ("worktrees", "outputs"):
        (tmp_path / name).mkdir(exist_ok=True)
    return BuildSettings(
        worktree_root=tmp_path / "worktrees",
        output_root=tmp_path / "outputs",
        aapt2=aapt2,
        docker_bin=docker,
        gradle_image="example/gradle:pinned",
        container_user="1000:1000",
        limits=ContainerLimits(cpus=2, memory="4g", pids=256),
    )


def request_for(tmp_path: Path, **overrides: object) -> BuildRequest:
    worktree = tmp_path / "worktrees" / "repo"
    output_dir = tmp_path / "outputs" / "b1"
    worktree.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    fields: dict[str, object] = {
        "build_id": BuildId("b1"),
        "commit_sha": "c" * 40,
        "worktree": worktree,
        "output_dir": output_dir,
        "timeout_seconds": 30,
    }
    return BuildRequest.model_validate(fields | overrides)


async def test_prebuilt_produces_manifest_with_package_id_and_checksum(tmp_path: Path) -> None:
    request = request_for(tmp_path, project_file="dist/app-debug.apk")
    (request.worktree / "dist").mkdir()
    (request.worktree / "dist" / "app-debug.apk").write_bytes(b"apk")
    out = await PrebuiltProvider(settings_for(tmp_path)).build(request)
    assert out.manifest.package_id == "com.example.sample"
    assert out.manifest.framework is Framework.PREBUILT
    assert out.manifest.apk_sha256 == hashlib.sha256(b"apk").hexdigest()
    assert out.apk_path.read_bytes() == b"apk"
    assert out.apk_path.parent == request.output_dir
    assert out.manifest.toolchain == {"aapt2": "AAPT2 9.9"}


async def test_prebuilt_apk_outside_worktree_via_symlink_is_rejected(tmp_path: Path) -> None:
    request = request_for(tmp_path, project_file="evil.apk")
    secret = tmp_path / "secret.txt"
    secret.write_text("top secret")
    (request.worktree / "evil.apk").symlink_to(secret)
    with pytest.raises(ConfigInvalid):
        await PrebuiltProvider(settings_for(tmp_path)).build(request)
    assert not (request.output_dir / "app.apk").exists()


async def test_prebuilt_requires_project_file(tmp_path: Path) -> None:
    with pytest.raises(ConfigInvalid):
        await PrebuiltProvider(settings_for(tmp_path)).build(request_for(tmp_path))


async def test_prebuilt_missing_file_is_build_failed(tmp_path: Path) -> None:
    with pytest.raises(BuildFailed):
        await PrebuiltProvider(settings_for(tmp_path)).build(
            request_for(tmp_path, project_file="nope.apk")
        )


async def test_worktree_outside_allowed_root_is_rejected(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    request = request_for(tmp_path, project_file="a.apk").model_copy(update={"worktree": elsewhere})
    with pytest.raises(ConfigInvalid) as err:
        await PrebuiltProvider(settings).build(request)
    assert err.value.details["field"] == "worktree"


async def test_output_dir_symlinked_out_of_root_is_rejected(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    request = request_for(tmp_path, project_file="a.apk")
    link = settings.output_root / "link"
    link.symlink_to(tmp_path)
    with pytest.raises(ConfigInvalid) as err:
        await PrebuiltProvider(settings).build(request.model_copy(update={"output_dir": link}))
    assert err.value.details["field"] == "output_dir"


async def test_android_native_builds_in_container_and_writes_manifest(
    tmp_path: Path, fake_docker: Path
) -> None:
    provider = AndroidNativeProvider(settings_for(tmp_path, str(fake_docker)))
    request = request_for(tmp_path)
    out = await provider.build(request)
    assert out.manifest.framework is Framework.ANDROID_NATIVE
    assert out.manifest.package_id == "com.example.sample"
    assert out.manifest.toolchain == {"gradle": "8.9", "jdk": "17.0.12", "aapt2": "AAPT2 9.9"}
    assert "BUILD SUCCESSFUL" in out.log_path.read_text()


async def test_android_native_failure_keeps_log_and_raises(
    tmp_path: Path, fake_docker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_MODE", "fail")
    request = request_for(tmp_path)
    with pytest.raises(BuildFailed) as err:
        await AndroidNativeProvider(settings_for(tmp_path, str(fake_docker))).build(request)
    assert err.value.details["exit_code"] == 1
    assert "gradle exploded" in (request.output_dir.parent / "b1.log").read_text()


async def test_android_native_timeout_raises_build_timeout(
    tmp_path: Path, fake_docker: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_MODE", "hang")
    request = request_for(tmp_path, timeout_seconds=1)
    with pytest.raises(BuildTimeout):
        await AndroidNativeProvider(settings_for(tmp_path, str(fake_docker))).build(request)


async def test_android_native_rejects_nonempty_output_dir(tmp_path: Path) -> None:
    request = request_for(tmp_path)
    (request.output_dir / "stale.apk").write_bytes(b"old")
    with pytest.raises(ConfigInvalid):
        await AndroidNativeProvider(settings_for(tmp_path)).build(request)


async def test_android_native_project_file_escaping_worktree_is_rejected(tmp_path: Path) -> None:
    request = request_for(tmp_path, project_file="../../..")
    with pytest.raises(ConfigInvalid) as err:
        await AndroidNativeProvider(settings_for(tmp_path)).build(request)
    assert err.value.details["field"] == "project_file"


def test_installed_entry_points_register_both_providers(tmp_path: Path) -> None:
    providers = discover_providers(settings_for(tmp_path), installed_entry_points())
    assert set(providers) == {Framework.PREBUILT, Framework.ANDROID_NATIVE}
    assert ENTRY_POINT_GROUP == "devicefarm.build_providers"


def test_duplicate_framework_plugins_are_rejected(tmp_path: Path) -> None:
    entries = installed_entry_points()
    prebuilt = next(e for e in entries if e.name == "prebuilt")
    with pytest.raises(ConfigInvalid):
        discover_providers(settings_for(tmp_path), [prebuilt, prebuilt])


@pytest.mark.parametrize(
    "plant",
    ["log_symlink", "apk_symlink", "apk_hardlink", "toolchain_symlink", "extra_file"],
)
async def test_hostile_container_output_is_rejected_and_never_written_through(
    tmp_path: Path, fake_docker: Path, monkeypatch: pytest.MonkeyPatch, plant: str
) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("precious")
    monkeypatch.setenv("FAKE_DOCKER_PLANT", plant)
    monkeypatch.setenv("FAKE_DOCKER_TARGET", str(victim))
    with pytest.raises(BuildFailed):
        await AndroidNativeProvider(settings_for(tmp_path, str(fake_docker))).build(
            request_for(tmp_path)
        )
    assert victim.read_text() == "precious"


async def test_existing_host_log_is_never_overwritten(tmp_path: Path, fake_docker: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("precious")
    request = request_for(tmp_path)
    (request.output_dir.parent / "b1.log").symlink_to(victim)
    with pytest.raises(BuildFailed):
        await AndroidNativeProvider(settings_for(tmp_path, str(fake_docker))).build(request)
    assert victim.read_text() == "precious"


async def test_prebuilt_path_through_symlinked_directory_is_refused(tmp_path: Path) -> None:
    request = request_for(tmp_path, project_file="dist/a.apk")
    (request.worktree / "real").mkdir()
    (request.worktree / "real" / "a.apk").write_bytes(b"apk")
    (request.worktree / "dist").symlink_to(request.worktree / "real")
    with pytest.raises(BuildFailed):
        await PrebuiltProvider(settings_for(tmp_path)).build(request)
    assert not (request.output_dir / "app.apk").exists()


async def test_prebuilt_failure_after_copy_removes_the_copied_apk(tmp_path: Path) -> None:
    request = request_for(tmp_path, project_file="a.apk")
    (request.worktree / "a.apk").write_bytes(b"apk")
    (request.output_dir.parent / "b1.log").write_text("already here")
    with pytest.raises(BuildFailed):
        await PrebuiltProvider(settings_for(tmp_path)).build(request)
    assert not (request.output_dir / "app.apk").exists()
