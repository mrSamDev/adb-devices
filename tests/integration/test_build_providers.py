import asyncio
import hashlib
import json
import os
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from devicefarm.build.docker import ContainerLimits
from devicefarm.build.plugins import ENTRY_POINT_GROUP, discover_providers, installed_entry_points
from devicefarm.build.providers import (
    AndroidNativeProvider,
    BuildSettings,
    PrebuiltProvider,
    create_android_native,
)
from devicefarm.contracts.errors import BuildFailed, BuildTimeout, ConfigInvalid
from devicefarm.contracts.ids import BuildId
from devicefarm.contracts.models import BuildRequest
from devicefarm.contracts.states import Framework

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("fake_docker")]

BADGING = "package: name='com.example.sample' versionCode='7' versionName='1.0'\n"


DIGEST = "example/gradle@sha256:" + "b" * 64


def settings_for(tmp_path: Path, docker: str | None = None, **overrides: object) -> BuildSettings:
    for name in ("worktrees", "outputs", "logs"):
        (tmp_path / name).mkdir(exist_ok=True)
        (tmp_path / name).chmod(0o700)
    fields: dict[str, object] = {
        "worktree_root": tmp_path / "worktrees",
        "output_root": tmp_path / "outputs",
        "log_root": tmp_path / "logs",
        "docker_bin": docker or str(tmp_path / "bin" / "docker"),
        "gradle_image": DIGEST,
        "container_user": "1000:1000",
        "limits": ContainerLimits(cpus=2, memory="4g", pids=256),
    }
    return BuildSettings(**(fields | overrides))  # type: ignore[arg-type]  # test override dict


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
    assert "gradle exploded" in (tmp_path / "logs" / "b1.log").read_text()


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


async def test_stale_log_symlink_is_replaced_not_written_through(tmp_path: Path) -> None:
    victim = tmp_path / "victim.txt"
    victim.write_text("precious")
    request = request_for(tmp_path)
    settings = settings_for(tmp_path)
    (tmp_path / "logs" / "b1.log").symlink_to(victim)
    out = await AndroidNativeProvider(settings).build(request)
    assert victim.read_text() == "precious"
    assert not out.log_path.is_symlink()
    assert "BUILD SUCCESSFUL" in out.log_path.read_text()


async def test_prebuilt_path_through_symlinked_directory_is_refused(tmp_path: Path) -> None:
    request = request_for(tmp_path, project_file="dist/a.apk")
    (request.worktree / "real").mkdir()
    (request.worktree / "real" / "a.apk").write_bytes(b"apk")
    (request.worktree / "dist").symlink_to(request.worktree / "real")
    with pytest.raises(BuildFailed):
        await PrebuiltProvider(settings_for(tmp_path)).build(request)
    assert not (request.output_dir / "app.apk").exists()


async def test_prebuilt_keeps_an_app_apk_it_did_not_create(tmp_path: Path) -> None:
    request = request_for(tmp_path, project_file="a.apk")
    (request.worktree / "a.apk").write_bytes(b"new")
    (request.output_dir / "app.apk").write_bytes(b"someone else's")
    with pytest.raises(BuildFailed):
        await PrebuiltProvider(settings_for(tmp_path)).build(request)
    assert (request.output_dir / "app.apk").read_bytes() == b"someone else's"


async def test_prebuilt_retry_after_failure_works_with_a_leftover_log(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = request_for(tmp_path, project_file="a.apk")
    (request.worktree / "a.apk").write_bytes(b"apk")
    monkeypatch.setenv("FAKE_DOCKER_AAPT2", "fail")
    with pytest.raises(BuildFailed):
        await PrebuiltProvider(settings_for(tmp_path)).build(request)
    assert (tmp_path / "logs" / "b1.log").exists()
    assert not (request.output_dir / "app.apk").exists()
    monkeypatch.setenv("FAKE_DOCKER_AAPT2", "ok")
    out = await PrebuiltProvider(settings_for(tmp_path)).build(request)
    assert out.manifest.package_id == "com.example.sample"


async def test_prebuilt_fifo_source_is_rejected_without_hanging(tmp_path: Path) -> None:
    request = request_for(tmp_path, project_file="pipe.apk")
    os.mkfifo(request.worktree / "pipe.apk")
    with pytest.raises(BuildFailed):
        await PrebuiltProvider(settings_for(tmp_path)).build(request)
    assert not (request.output_dir / "app.apk").exists()


async def test_prebuilt_hardlinked_source_is_rejected(tmp_path: Path) -> None:
    request = request_for(tmp_path, project_file="a.apk")
    (request.worktree / "a.apk").write_bytes(b"apk")
    os.link(request.worktree / "a.apk", request.worktree / "b.apk")
    with pytest.raises(BuildFailed):
        await PrebuiltProvider(settings_for(tmp_path)).build(request)


async def test_prebuilt_work_is_bounded_by_the_request_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_MODE", "hang")
    request = request_for(tmp_path, project_file="a.apk", timeout_seconds=1)
    (request.worktree / "a.apk").write_bytes(b"apk")
    monkeypatch.setenv("FAKE_DOCKER_CREATE", "hang")
    monkeypatch.setattr("devicefarm.build.docker._CREATE_TIMEOUT_SECONDS", 30)
    with pytest.raises(BuildTimeout):
        await PrebuiltProvider(settings_for(tmp_path)).build(request)
    assert not (request.output_dir / "app.apk").exists()


async def test_output_dir_equal_to_output_root_is_rejected(tmp_path: Path) -> None:
    request = request_for(tmp_path)
    with pytest.raises(ConfigInvalid) as err:
        await AndroidNativeProvider(settings_for(tmp_path)).build(
            request.model_copy(update={"output_dir": tmp_path / "outputs"})
        )
    assert err.value.details["field"] == "output_dir"


async def test_output_dir_nested_under_another_build_is_rejected(tmp_path: Path) -> None:
    request = request_for(tmp_path)
    nested = request.output_dir / "b1"
    nested.mkdir()
    with pytest.raises(ConfigInvalid):
        await AndroidNativeProvider(settings_for(tmp_path)).build(
            request.model_copy(update={"output_dir": nested})
        )


async def test_output_dir_named_for_another_build_is_rejected(tmp_path: Path) -> None:
    request = request_for(tmp_path)
    other = tmp_path / "outputs" / "someone-else"
    other.mkdir()
    with pytest.raises(ConfigInvalid):
        await AndroidNativeProvider(settings_for(tmp_path)).build(
            request.model_copy(update={"output_dir": other})
        )


def test_log_root_inside_output_root_is_rejected(tmp_path: Path) -> None:
    settings = settings_for(tmp_path)
    inside = settings.output_root / "logs"
    inside.mkdir()
    inside.chmod(0o700)
    with pytest.raises(ConfigInvalid):
        AndroidNativeProvider(replace(settings, log_root=inside))


async def test_non_internal_network_fails_before_any_container_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_NETWORK", "false")
    settings = settings_for(tmp_path, gradle_network="df-internal")
    request = request_for(tmp_path)
    with pytest.raises(ConfigInvalid):
        await AndroidNativeProvider(settings).build(request)
    assert list(request.output_dir.iterdir()) == []
    assert not (tmp_path / "containers").exists() or not list((tmp_path / "containers").iterdir())


@pytest.mark.parametrize(
    "toolchain",
    ["bad key=1\n", "1abc=1\n", "a=1\n" * 17, "=x\n"],
    ids=["space", "digit-first", "too-many", "empty-key"],
)
async def test_hostile_toolchain_file_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, toolchain: str
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_TOOLCHAIN", toolchain)
    with pytest.raises(BuildFailed):
        await AndroidNativeProvider(settings_for(tmp_path)).build(request_for(tmp_path))


async def test_aapt2_runs_in_a_networkless_readonly_container(tmp_path: Path) -> None:
    request = request_for(tmp_path, project_file="a.apk")
    (request.worktree / "a.apk").write_bytes(b"apk")
    await PrebuiltProvider(settings_for(tmp_path)).build(request)
    creates = [json.loads(c) for c in (tmp_path / "docker.log").read_text().splitlines()]
    aapt = [c for c in creates if c[0] == "create" and "aapt2" in c]
    assert len(aapt) == 2
    for argv in aapt:
        assert {"--network=none", "--read-only", "--cap-drop=ALL"} <= set(argv)
        assert f"--mount=type=bind,src={tmp_path / 'logs' / 'b1.verify'},dst=/out,readonly" in argv
        assert not any("dst=/src" in a for a in argv)
        assert not any(str(request.output_dir) in a for a in argv)


async def test_invalid_apk_per_aapt2_fails_and_removes_the_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FAKE_DOCKER_AAPT2", "fail")
    request = request_for(tmp_path, project_file="a.apk")
    (request.worktree / "a.apk").write_bytes(b"not an apk")
    with pytest.raises(BuildFailed):
        await PrebuiltProvider(settings_for(tmp_path)).build(request)
    assert not (request.output_dir / "app.apk").exists()


async def test_native_build_uses_the_operator_network_and_proxy(tmp_path: Path) -> None:
    settings = settings_for(
        tmp_path, gradle_network="df-internal", https_proxy="http://egress:3128"
    )
    await AndroidNativeProvider(settings).build(request_for(tmp_path))
    log = [json.loads(c) for c in (tmp_path / "docker.log").read_text().splitlines()]
    build = next(c for c in log if c[0] == "create" and "build-apk" in c)
    assert "--network=df-internal" in build
    assert "--env=HTTPS_PROXY=http://egress:3128" in build


async def test_native_build_has_no_network_by_default(tmp_path: Path) -> None:
    await AndroidNativeProvider(settings_for(tmp_path)).build(request_for(tmp_path))
    log = [json.loads(c) for c in (tmp_path / "docker.log").read_text().splitlines()]
    build = next(c for c in log if c[0] == "create" and "build-apk" in c)
    assert "--network=none" in build


async def test_native_build_mounts_the_gradle_cache_read_write(tmp_path: Path) -> None:
    cache = tmp_path / "gradle-cache"
    cache.mkdir(mode=0o700)
    settings = settings_for(tmp_path, gradle_cache_root=cache)
    await AndroidNativeProvider(settings).build(request_for(tmp_path))
    log = [json.loads(c) for c in (tmp_path / "docker.log").read_text().splitlines()]
    build = next(c for c in log if c[0] == "create" and "build-apk" in c)
    assert f"--mount=type=bind,src={cache},dst=/gradle-cache" in build


async def test_native_build_has_no_gradle_cache_mount_by_default(tmp_path: Path) -> None:
    await AndroidNativeProvider(settings_for(tmp_path)).build(request_for(tmp_path))
    log = [json.loads(c) for c in (tmp_path / "docker.log").read_text().splitlines()]
    build = next(c for c in log if c[0] == "create" and "build-apk" in c)
    assert not any("dst=/gradle-cache" in arg for arg in build)


async def test_aapt2_container_never_sees_the_gradle_cache(tmp_path: Path) -> None:
    cache = tmp_path / "gradle-cache"
    cache.mkdir(mode=0o700)
    await AndroidNativeProvider(settings_for(tmp_path, gradle_cache_root=cache)).build(
        request_for(tmp_path)
    )
    log = [json.loads(c) for c in (tmp_path / "docker.log").read_text().splitlines()]
    aapt = [c for c in log if c[0] == "create" and "aapt2" in c]
    assert aapt
    assert not any("gradle-cache" in arg for argv in aapt for arg in argv)


@pytest.mark.parametrize("where", ["worktrees", "outputs", "logs"])
def test_gradle_cache_inside_another_root_is_rejected(tmp_path: Path, where: str) -> None:
    settings = settings_for(tmp_path)
    cache = tmp_path / where / "cache"
    cache.mkdir(mode=0o700)
    with pytest.raises(ConfigInvalid):
        AndroidNativeProvider(replace(settings, gradle_cache_root=cache))


def test_gradle_cache_writable_by_others_is_rejected(tmp_path: Path) -> None:
    cache = tmp_path / "gradle-cache"
    cache.mkdir()
    cache.chmod(0o777)
    with pytest.raises(ConfigInvalid):
        AndroidNativeProvider(settings_for(tmp_path, gradle_cache_root=cache))


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("gradle_image", "gradle:8"),
        ("container_user", "0:0"),
        ("gradle_network", "host"),
        ("gradle_network", "bridge"),
        ("gradle_network", "container:x"),
        ("gradle_network", ""),
    ],
)
def test_unsafe_settings_are_rejected_at_construction(
    tmp_path: Path, field: str, value: str
) -> None:
    with pytest.raises(ConfigInvalid):
        settings_for(tmp_path, **{field: value})


async def test_oversized_output_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("devicefarm.build.providers.MAX_APK_BYTES", 5)
    with pytest.raises(BuildFailed):
        await AndroidNativeProvider(settings_for(tmp_path)).build(request_for(tmp_path))


class _FakeEntry:
    def __init__(self, name: str, loaded: object) -> None:
        self.name = name
        self._loaded = loaded

    def load(self) -> object:
        if isinstance(self._loaded, BaseException):
            raise self._loaded
        return self._loaded


def test_plugin_not_in_allowlist_is_never_loaded(tmp_path: Path) -> None:
    boom = _FakeEntry("evil", ImportError("must not be imported"))
    providers = discover_providers(settings_for(tmp_path), [boom])  # type: ignore[list-item]  # duck-typed entry
    assert providers == {}


@pytest.mark.parametrize(
    "loaded",
    [ImportError("no module"), AttributeError("no attr"), 42, lambda _s: object()],
    ids=["import", "attribute", "not-callable", "not-a-provider"],
)
def test_broken_plugin_raises_config_invalid_naming_it(tmp_path: Path, loaded: object) -> None:
    settings = settings_for(tmp_path, enabled_plugins=frozenset({"weird"}))
    with pytest.raises(ConfigInvalid) as err:
        discover_providers(settings, [_FakeEntry("weird", loaded)])  # type: ignore[list-item]  # duck-typed entry
    assert err.value.details["plugin"] == "weird"


@pytest.mark.parametrize("mode", [0o770, 0o707])
def test_factory_rejects_roots_other_users_can_write(tmp_path: Path, mode: int) -> None:
    settings = settings_for(tmp_path)
    settings.output_root.chmod(mode)
    with pytest.raises(ConfigInvalid) as err:
        create_android_native(settings)
    assert err.value.details["directory"] == str(settings.output_root)


@pytest.mark.parametrize("project_file", ["", "."])
async def test_prebuilt_project_file_naming_the_worktree_is_a_typed_error(
    tmp_path: Path, project_file: str
) -> None:
    with pytest.raises(BuildFailed):
        await PrebuiltProvider(settings_for(tmp_path)).build(
            request_for(tmp_path, project_file=project_file)
        )


async def test_log_path_that_is_a_directory_is_a_typed_error(tmp_path: Path) -> None:
    request = request_for(tmp_path)
    settings = settings_for(tmp_path)
    (tmp_path / "logs" / "b1.log").mkdir()
    with pytest.raises(BuildFailed):
        await AndroidNativeProvider(settings).build(request)


async def test_prebuilt_cancel_waits_for_the_copy_thread_and_removes_its_apk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    request = request_for(tmp_path, project_file="a.apk")
    (request.worktree / "a.apk").write_bytes(b"apk")
    settings = settings_for(tmp_path)
    started = threading.Event()
    release = threading.Event()

    def slow_copy(source: Path, target: Path, *_: object) -> str:
        started.set()
        release.wait()
        target.write_bytes(b"late")
        return "0" * 64

    monkeypatch.setattr("devicefarm.build.providers.copy_regular", slow_copy)
    task = asyncio.create_task(PrebuiltProvider(settings).build(request))
    await asyncio.to_thread(started.wait)
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not (request.output_dir / "app.apk").exists()


async def test_prebuilt_stamps_the_requested_commit_without_verifying_it(tmp_path: Path) -> None:
    """Documents a gap, not desired behaviour.

    See docs/contract-requests/2026-12-build-provenance.md.

    Nothing reads the worktree's HEAD or checks it is clean, so `commit_sha` in the manifest
    is whatever the caller asked for. This test pins the current behaviour so that adding
    verification makes it fail, rather than letting the gap pass unnoticed. `framework`
    distinguishes the provider, but no field distinguishes "built from this commit" from
    "found at this path".
    """
    request = request_for(tmp_path, project_file="dist/app-debug.apk")
    (request.worktree / "dist").mkdir()
    # Bytes the caller chose; the worktree is not a git repository at "c"*40, or at all.
    (request.worktree / "dist" / "app-debug.apk").write_bytes(b"not from any commit")
    out = await PrebuiltProvider(settings_for(tmp_path)).build(request)
    assert out.manifest.commit_sha == "c" * 40
    assert not (request.worktree / ".git").exists()
