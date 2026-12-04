from __future__ import annotations

import hashlib
import re
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from devicefarm.contracts.errors import AdbCommandFailed, ArtifactNotFound, BuildTimeout
from devicefarm.contracts.ids import ArtifactId, BuildId
from devicefarm.contracts.models import ArtifactMeta, Bounds, BuildManifest, BuildRequest, UiNode
from devicefarm.contracts.states import ArtifactKind, Framework
from devicefarm.testing.fakes import (
    FakeAppAdapter,
    FakeArtifactStore,
    FakeBuildProvider,
    FakeClock,
    FakeInspector,
)
from tests.conftest import ADB_FIXTURES, SAMPLE_PACKAGE, SERIALS

pytestmark = pytest.mark.integration

SHA = "0123456789abcdef0123456789abcdef01234567"
FULL_SCREEN = Bounds(left=0, top=0, right=1080, bottom=2400)


def test_clock_moves_only_when_advanced(clock: FakeClock) -> None:
    start = clock.now()
    assert clock.now() == start
    clock.advance(timedelta(seconds=90))
    assert clock.now() - start == timedelta(seconds=90)
    with pytest.raises(ValueError, match="backwards"):
        clock.advance(timedelta(seconds=-1))


@pytest.mark.parametrize(
    "start",
    [datetime(2026, 1, 1), datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=1)))],  # noqa: DTZ001
)
def test_clock_rejects_non_utc_start(start: datetime) -> None:
    with pytest.raises(ValueError, match="UTC"):
        FakeClock(start)


def _meta(kind: ArtifactKind = ArtifactKind.SCREENSHOT) -> ArtifactMeta:
    return ArtifactMeta(kind=kind, media_type="image/png", build_id=BuildId("b-1"), commit_sha=SHA)


async def test_artifact_store_round_trip_with_checksum(clock: FakeClock) -> None:
    store = FakeArtifactStore(clock)
    png = (ADB_FIXTURES / "screencap.png").read_bytes()
    first = await store.put(png, _meta())
    clock.advance(timedelta(seconds=1))
    second = await store.put(b"log", _meta(ArtifactKind.LOGCAT))

    assert (first.id, second.id) == ("art-0001", "art-0002")
    assert first.sha256 == hashlib.sha256(png).hexdigest()
    assert first.size_bytes == len(png)
    assert second.created_at == datetime(2026, 12, 4, 9, 0, 1, tzinfo=UTC)
    assert await store.get(first.id) == png
    assert await store.record(second.id) == second


async def test_artifact_store_raises_typed_error_for_unknown_id(clock: FakeClock) -> None:
    store = FakeArtifactStore(clock)
    with pytest.raises(ArtifactNotFound) as caught:
        await store.get(ArtifactId("art-9999"))
    assert caught.value.details == {"artifact_id": "art-9999"}
    with pytest.raises(ArtifactNotFound):
        await store.record(ArtifactId("art-9999"))


def _request(tmp_path: Path) -> BuildRequest:
    return BuildRequest(
        build_id=BuildId("b-7"),
        commit_sha=SHA,
        worktree=tmp_path / "worktree",
        output_dir=tmp_path,
        timeout_seconds=900,
    )


async def test_build_provider_writes_apk_and_log(tmp_path: Path) -> None:
    apk = b"PK\x03\x04apk"
    provider = FakeBuildProvider(Framework.ANDROID_NATIVE, SAMPLE_PACKAGE, apk, {"gradle": "8.10"})
    output = await provider.build(_request(tmp_path))
    assert output.apk_path.read_bytes() == apk
    assert output.log_path.read_text() == "fake build b-7\n"
    assert output.manifest == BuildManifest(
        build_id=BuildId("b-7"),
        commit_sha=SHA,
        framework=Framework.ANDROID_NATIVE,
        package_id=SAMPLE_PACKAGE,
        apk_sha256=hashlib.sha256(apk).hexdigest(),
        toolchain={"gradle": "8.10"},
    )
    assert provider.framework is Framework.ANDROID_NATIVE


async def test_build_provider_raises_configured_failure(tmp_path: Path) -> None:
    timeout = BuildTimeout("build b-7 exceeded 900 s", {"build_id": "b-7"})
    provider = FakeBuildProvider(Framework.MAUI, SAMPLE_PACKAGE, b"", {}, failure=timeout)
    with pytest.raises(BuildTimeout) as caught:
        await provider.build(_request(tmp_path))
    assert caught.value is timeout
    assert list(tmp_path.iterdir()) == []  # noqa: ASYNC240  # tiny tmp dir in a test


@pytest.mark.parametrize(
    ("resource_id", "expected"),
    [
        (f"{SAMPLE_PACKAGE}:id/login_button", "login_button"),
        ("android:id/content", None),
        (None, None),
    ],
)
def test_adapter_reads_test_id_from_own_package_only(
    resource_id: str | None, expected: str | None
) -> None:
    adapter = FakeAppAdapter(SAMPLE_PACKAGE, "dfsample://route/{route}")
    node = UiNode(class_name="android.widget.Button", resource_id=resource_id, bounds=FULL_SCREEN)
    assert adapter.test_id_of(node) == expected


def test_adapter_route_uri_and_crash_pattern() -> None:
    adapter = FakeAppAdapter(SAMPLE_PACKAGE, "dfsample://route/{route}")
    assert adapter.route_uri("profile") == "dfsample://route/profile"
    logcat = (ADB_FIXTURES / "logcat.txt").read_text()
    assert any(re.search(p, logcat) for p in adapter.crash_patterns)
    assert adapter.framework is Framework.ANDROID_NATIVE


async def test_inspector_stamps_snapshot_with_clock(clock: FakeClock) -> None:
    root = UiNode(class_name="android.widget.FrameLayout", bounds=FULL_SCREEN)
    inspector = FakeInspector(clock, {SERIALS["pixel_7"]: root})
    clock.advance(timedelta(minutes=5))
    snapshot = await inspector.inspect(SERIALS["pixel_7"])
    assert snapshot.root == root
    assert snapshot.captured_at == datetime(2026, 12, 4, 9, 5, tzinfo=UTC)
    with pytest.raises(AdbCommandFailed):
        await inspector.inspect(SERIALS["galaxy_a35"])
