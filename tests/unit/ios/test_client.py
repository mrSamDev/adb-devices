from __future__ import annotations

import asyncio
import os
import plistlib
import shutil
import tempfile
import threading
import zipfile
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr, ValidationError
from structlog.testing import capture_logs

from devicefarm.contracts.errors import AdbCommandFailed, AdbParseError, AdbTimeout
from devicefarm.contracts.ids import AdbSerial
from devicefarm.contracts.models import AdbAddress, DisplaySize
from devicefarm.ios import client as ios_client
from devicefarm.ios.client import SimulatorClient
from devicefarm.ios.parsers import CONTENT_SIZE_SCALES
from tests.unit.ios.fakes import UDID, RecordingRunner, fixture

pytestmark = pytest.mark.integration

APP = "com.example.app"


def client(
    *outputs: str | bytes | Exception, root: Path = Path("/srv/builds")
) -> tuple[SimulatorClient, RecordingRunner]:
    runner = RecordingRunner(*outputs)
    return SimulatorClient(runner, root), runner


def installed_app(tmp_path: Path, schemes: list[str]) -> Path:
    app = tmp_path / "Installed.app"
    app.mkdir()
    info = {"CFBundleIdentifier": APP, "CFBundleURLTypes": [{"CFBundleURLSchemes": schemes}]}
    (app / "Info.plist").write_bytes(plistlib.dumps(info))
    return app


def kept_copy(temp_dir: Path) -> Path:
    [kept] = temp_dir.glob("devicefarm-ios-*/Installed.app")
    return kept


def exit_error(code: int) -> AdbCommandFailed:
    return AdbCommandFailed("simctl failed", {"exit_code": code})


@pytest.mark.parametrize(
    "serial",
    ["booted", "QA phone", "", UDID.replace("4000", "abcd"), f"{UDID}\n", f" {UDID}"],
)
async def test_only_a_full_uppercase_udid_reaches_a_tool(serial: str) -> None:
    sim, runner = client()
    bad = AdbSerial(serial)
    calls = [
        sim.getprop(bad),
        sim.battery_status(bad),
        sim.screencap(bad),
        sim.tap(bad, 1, 1),
        sim.input_text(bad, "a"),
        sim.press_back(bad),
        sim.launch(bad, APP),
        sim.logcat(bad, None),
        sim.set_display_size(bad, None),
        sim.set_density(bad, None),
    ]
    for call in calls:
        with pytest.raises(AdbCommandFailed, match="not a simulator UDID"):
            await call
    assert runner.commands == []


async def test_listing_and_identity() -> None:
    listing = fixture("list_booted.json")
    sim, runner = client(listing, "arm64 x86_64\n", listing)
    assert UDID in await sim.devices_l()
    # The identity read that follows a listing reuses it; a later one asks again.
    assert "[ro.product.cpu.abi]: [arm64]" in await sim.getprop(UDID)
    await sim.getprop(UDID)
    booted = ("list", "devices", "booted", "--json")
    assert runner.argv == [booted, ("getenv", UDID, "SIMULATOR_ARCHS"), booted]


async def test_getprop_forgets_a_simulator_the_latest_listing_dropped() -> None:
    listing = fixture("list_booted.json")
    sim, _ = client(listing, '{"devices": {}}', '{"devices": {}}')
    await sim.devices_l()
    await sim.devices_l()
    with pytest.raises(AdbCommandFailed, match="not booted"):
        await sim.getprop(UDID)


async def test_getprop_of_a_shut_down_simulator_fails() -> None:
    sim, _ = client('{"devices": {}}')
    with pytest.raises(AdbCommandFailed, match="not booted"):
        await sim.getprop(UDID)


async def test_getprop_without_an_architecture_fails_and_is_read_again() -> None:
    listing = fixture("list_booted.json")
    sim, _ = client(listing, "\n", listing, "arm64")
    with pytest.raises(AdbParseError, match="no architecture"):
        await sim.getprop(UDID)
    assert "[arm64]" in await sim.getprop(UDID)


async def test_battery_is_always_full_and_mdns_empty_without_processes() -> None:
    sim, runner = client()
    battery = await sim.battery_status(UDID)
    assert (battery.level_percent, battery.charging) == (100, True)
    assert await sim.mdns_services() == []
    assert runner.commands == []


async def test_display_settings_reads_the_screen_once() -> None:
    sim, runner = client("1179\n", "2556\n", "3.000000\n", "large\n", "medium\n")
    first = await sim.display_settings(UDID)
    assert first.physical_size == DisplaySize(width=1179, height=2556)
    assert (first.physical_density, first.font_scale) == (480, 1.0)
    assert (await sim.display_settings(UDID)).font_scale == 0.94
    assert runner.argv == [
        ("getenv", UDID, "SIMULATOR_MAINSCREEN_WIDTH"),
        ("getenv", UDID, "SIMULATOR_MAINSCREEN_HEIGHT"),
        ("getenv", UDID, "SIMULATOR_MAINSCREEN_SCALE"),
        ("ui", UDID, "content_size"),
        ("ui", UDID, "content_size"),
    ]


@pytest.mark.parametrize(
    "outputs", [("", "1", "3", "large"), ("1", "1", "3", "unknown")], ids=["size", "category"]
)
async def test_unreadable_display_settings_fail(outputs: tuple[str, ...]) -> None:
    sim, _ = client(*outputs)
    with pytest.raises(AdbParseError):
        await sim.display_settings(UDID)


@pytest.mark.parametrize("category", list(CONTENT_SIZE_SCALES))
async def test_font_scale_round_trips_every_category(category: str) -> None:
    reader, _ = client("1", "1", "1", category)
    scale = (await reader.display_settings(UDID)).font_scale
    writer, runner = client()
    await writer.set_font_scale(UDID, scale)
    assert runner.argv == [("ui", UDID, "content_size", category)]


@pytest.mark.parametrize("scale", [0, -1, float("nan"), float("inf")])
async def test_nonsense_font_scale_is_refused(scale: float) -> None:
    sim, runner = client()
    with pytest.raises(AdbCommandFailed, match="positive finite"):
        await sim.set_font_scale(UDID, scale)
    assert runner.commands == []


async def test_overrides_back_key_and_network_are_refused_but_resets_pass() -> None:
    sim, runner = client()
    await sim.set_display_size(UDID, None)
    await sim.set_density(UDID, None)
    address = AdbAddress(host="192.168.1.2", port=5555)
    for call in (
        sim.set_display_size(UDID, DisplaySize(width=1, height=1)),
        sim.set_density(UDID, 300),
        sim.press_back(UDID),
        sim.pair(address, SecretStr("000000")),
        sim.connect(address),
        sim.disconnect(address),
    ):
        with pytest.raises(AdbCommandFailed):
            await call
    assert runner.commands == []


async def test_app_lifecycle_argv() -> None:
    sim, runner = client()
    await sim.launch(UDID, APP)
    await sim.force_stop(UDID, APP)
    await sim.uninstall(UDID, APP)
    assert runner.argv == [
        ("launch", UDID, APP),
        ("terminate", UDID, APP),
        ("uninstall", UDID, APP),
    ]
    assert {c.udid for c in runner.commands} == {UDID}


async def test_an_invalid_package_id_never_reaches_simctl() -> None:
    sim, runner = client()
    with pytest.raises(ValidationError):
        await sim.launch(UDID, "--all")
    assert runner.commands == []


async def test_force_stop_of_a_stopped_app_succeeds() -> None:
    sim, _ = client(exit_error(3))
    await sim.force_stop(UDID, APP)


async def test_force_stop_reports_other_failures() -> None:
    sim, _ = client(exit_error(4))
    with pytest.raises(AdbCommandFailed):
        await sim.force_stop(UDID, APP)


def stored_zip(tmp_path: Path) -> tuple[Path, Path]:
    root = tmp_path.resolve()
    archive = root / "app.zip"
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("Demo.app/Demo", b"x")
    return root, archive


def refused_paths(tmp_path: Path) -> tuple[Path, dict[str, Path]]:
    root = tmp_path.resolve() / "builds"
    root.mkdir()
    real = root / "real.zip"
    real.write_bytes(b"")
    paths = {
        "outside": tmp_path.resolve() / "x.zip",
        "suffix": root / "app.apk",
        "missing": root / "no.zip",
        "symlink": root / "link.zip",
    }
    paths["outside"].write_bytes(b"")
    paths["suffix"].write_bytes(b"")
    paths["symlink"].symlink_to(real)
    return root, paths


async def test_install_unpacks_the_stored_zip(tmp_path: Path) -> None:
    root, archive = stored_zip(tmp_path)
    seen: list[tuple[Path, bool]] = []

    class Inspecting(RecordingRunner):
        async def run(self, command):  # type: ignore[no-untyped-def]  # same as the base
            app = Path(command.args[1])
            seen.append((app, (app / "Demo").is_file()))
            return await super().run(command)

    runner = Inspecting()
    await SimulatorClient(runner, root).install(UDID, archive)
    [(app, unpacked)] = seen
    assert unpacked
    assert not os.path.exists(app)  # noqa: PTH110, ASYNC240  # one stat in a test
    command = runner.commands[0]
    assert command.operation.value == "install"
    assert command.timeout_seconds == 120.0


@pytest.mark.parametrize("case", ["outside", "suffix", "missing", "symlink"])
async def test_install_refuses_anything_but_a_stored_zip(tmp_path: Path, case: str) -> None:
    root, paths = refused_paths(tmp_path)
    sim, runner = client(root=root)
    with pytest.raises(AdbCommandFailed, match="resolved path"):
        await sim.install(UDID, paths[case])
    assert runner.commands == []


async def test_clear_data_keeps_a_copy_across_uninstall(tmp_path: Path) -> None:
    app = installed_app(tmp_path, [])
    steps: list[tuple[str, bool]] = []

    class Device(RecordingRunner):
        async def run(self, command):  # type: ignore[no-untyped-def]  # same as the base
            out = await super().run(command)
            if command.operation.value == "uninstall":
                (app / "Info.plist").unlink()
                app.rmdir()
            if command.operation.value == "install":
                kept = Path(command.args[1])
                steps.append((kept.name, (kept / "Info.plist").is_file()))
            return out

    runner = Device(f"{app}\n")
    await SimulatorClient(runner, tmp_path).clear_data(UDID, APP)
    assert [c.operation.value for c in runner.commands] == [
        "get_app_container",
        "uninstall",
        "install",
    ]
    assert runner.argv[0] == ("get_app_container", UDID, APP, "app")
    assert steps == [("Installed.app", True)]


async def test_clear_data_leaves_the_app_when_it_cannot_be_copied(tmp_path: Path) -> None:
    sim, runner = client(f"{tmp_path}/Gone.app")
    with pytest.raises(AdbCommandFailed, match="left as is"):
        await sim.clear_data(UDID, APP)
    assert [c.operation.value for c in runner.commands] == ["get_app_container"]


@pytest.mark.parametrize("failure", [AdbCommandFailed, AdbTimeout])
async def test_clear_data_keeps_the_copy_when_the_reinstall_fails(
    tmp_path: Path, failure: type[AdbCommandFailed | AdbTimeout]
) -> None:
    app = installed_app(tmp_path, [])
    sim, runner = client(f"{app}\n", "", failure("install broke", {"serial": UDID}))
    with pytest.raises(failure) as caught:
        await sim.clear_data(UDID, APP)
    kept = Path(runner.commands[-1].args[1])
    try:
        assert (kept / "Info.plist").is_file()
        assert str(kept) in caught.value.message
        assert caught.value.details == {"serial": UDID}
    finally:
        shutil.rmtree(kept.parent)


@pytest.mark.parametrize("failure", [AdbCommandFailed, AdbTimeout])
async def test_clear_data_keeps_the_copy_when_the_uninstall_fails(
    tmp_path: Path, failure: type[AdbCommandFailed | AdbTimeout]
) -> None:
    app = installed_app(tmp_path, [])
    sim, _ = client(f"{app}\n", failure("uninstall broke", {"serial": UDID}))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(tempfile, "tempdir", str(tmp_path))
        with pytest.raises(failure) as caught:
            await sim.clear_data(UDID, APP)
    kept = kept_copy(tmp_path)
    assert (kept / "Info.plist").is_file()
    assert str(kept) in caught.value.message


@pytest.mark.parametrize("during", ["uninstall", "install"])
async def test_a_cancelled_clear_data_keeps_the_copy_and_logs_where(
    tmp_path: Path, during: str
) -> None:
    app = installed_app(tmp_path, [])
    reached = asyncio.Event()

    class Hanging(RecordingRunner):
        async def run(self, command):  # type: ignore[no-untyped-def]  # same as the base
            if command.operation.value == during:
                reached.set()
                await asyncio.Event().wait()
            return await super().run(command)

    sim = SimulatorClient(Hanging(f"{app}\n"), tmp_path)
    with pytest.MonkeyPatch.context() as patch, capture_logs() as logs:
        patch.setattr(tempfile, "tempdir", str(tmp_path))
        task = asyncio.create_task(sim.clear_data(UDID, APP))
        await reached.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    kept = kept_copy(tmp_path)
    assert [(e["event"], e["path"]) for e in logs] == [("simulator_app_copy_kept", str(kept))]


@pytest.mark.parametrize("step", ["copytree", "unpack_bundle"])
async def test_a_cancel_waits_for_the_file_thread_before_cleaning_up(
    tmp_path: Path, step: str
) -> None:
    app = installed_app(tmp_path, [])
    root, archive = stored_zip(tmp_path)
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    started, finish = threading.Event(), threading.Event()
    seen: list[bool] = []

    def slow(_source: Path, target: Path, **_: object) -> Path:
        into = target.parent if step == "copytree" else target
        started.set()
        finish.wait(5)
        seen.append(into.is_dir())
        return into

    sim = SimulatorClient(RecordingRunner(f"{app}\n"), root)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(tempfile, "tempdir", str(scratch))
        patch.setattr(shutil if step == "copytree" else ios_client, step, slow)
        call = sim.clear_data(UDID, APP) if step == "copytree" else sim.install(UDID, archive)
        task = asyncio.create_task(call)
        await asyncio.to_thread(started.wait, 5)
        task.cancel()
        done, _ = await asyncio.wait({task}, timeout=0.1)
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not done
    assert seen == [True]
    assert list(scratch.iterdir()) == []


async def test_cleanup_and_rendering_stay_off_the_event_loop(tmp_path: Path) -> None:
    app = installed_app(tmp_path, [])
    root, archive = stored_zip(tmp_path)
    loop_thread = threading.current_thread()
    threads: dict[str, threading.Thread] = {}

    def recording(name: str, real: Callable[..., Any]) -> Callable[..., Any]:
        def call(*args: Any, **kwargs: Any) -> Any:
            threads[name] = threading.current_thread()
            return real(*args, **kwargs)

        return call

    tree = '[{"frame": {"x": 1, "y": 1, "width": 1, "height": 1}}]'
    sim, _ = client("", f"{app}\n", "", "", "2", tree, "", "", root=root)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(shutil, "rmtree", recording("install cleanup", shutil.rmtree))
        await sim.install(UDID, archive)
        patch.setattr(shutil, "rmtree", recording("clear_data cleanup", shutil.rmtree))
        await sim.clear_data(UDID, APP)
        for name in ("render_ui_xml", "render_threadtime"):
            patch.setattr(ios_client, name, recording(name, getattr(ios_client, name)))
        await sim.dump_ui(UDID)
        await sim.logcat(UDID, None)
    assert len(threads) == 4
    assert loop_thread not in threads.values()


async def test_open_uri_with_a_malformed_plist_is_refused(tmp_path: Path) -> None:
    app = installed_app(tmp_path, [])
    (app / "Info.plist").write_bytes(b"<plist><date>x</date></plist>")
    sim, runner = client(str(app))
    with pytest.raises(AdbCommandFailed, match="cannot read the URL schemes"):
        await sim.open_uri(UDID, "myapp://home", APP)
    assert len(runner.commands) == 1


@pytest.mark.parametrize("out", ["", "relative/A.app", "/data/not-a-bundle"])
async def test_an_unusable_container_path_is_refused(out: str) -> None:
    sim, runner = client(out)
    with pytest.raises(AdbParseError):
        await sim.clear_data(UDID, APP)
    assert len(runner.commands) == 1


async def test_open_uri_needs_a_registered_scheme(tmp_path: Path) -> None:
    app = installed_app(tmp_path, ["MyApp"])
    sim, runner = client(str(app), "", "", str(app))
    await sim.open_uri(UDID, "myapp://home", APP)
    approval = (
        "com.apple.launchservices.schemeapproval",
        "com.apple.CoreSimulator.CoreSimulatorBridge-->myapp",
        "-string",
        APP,
    )
    assert runner.argv[1:] == [
        ("spawn", UDID, "defaults", "write", *approval),
        ("openurl", UDID, "myapp://home"),
    ]
    with pytest.raises(AdbCommandFailed, match="does not register"):
        await sim.open_uri(UDID, "https://example.com", APP)
    assert [c.operation.value for c in runner.commands].count("openurl") == 1


async def test_open_uri_with_an_unreadable_plist_is_refused(tmp_path: Path) -> None:
    sim, runner = client(f"{tmp_path}/Gone.app")
    with pytest.raises(AdbCommandFailed, match="cannot read the URL schemes"):
        await sim.open_uri(UDID, "myapp://home", APP)
    assert len(runner.commands) == 1


async def test_screencap_returns_raw_bytes() -> None:
    sim, runner = client(b"\x89PNG\xff")
    assert await sim.screencap(UDID) == b"\x89PNG\xff"
    assert runner.argv == [("io", UDID, "screenshot", "--type=png", "-")]


async def test_input_converts_pixels_to_points_and_reads_scale_once() -> None:
    sim, runner = client("3", "", "", "")
    await sim.tap(UDID, 300, 100)
    await sim.swipe(UDID, (0, 3), (6, 9), 250)
    await sim.input_text(UDID, "a b;$(id)")
    swipe = ("--start-x", "0.00", "--start-y", "1.00", "--end-x", "2.00", "--end-y", "3.00")
    assert runner.argv == [
        ("getenv", UDID, "SIMULATOR_MAINSCREEN_SCALE"),
        ("tap", "-x", "100.00", "-y", "33.33", "--udid", UDID),
        ("swipe", *swipe, "--duration", "0.250", "--udid", UDID),
        ("type", "a b;$(id)", "--udid", UDID),
    ]


async def test_negative_input_and_option_like_text_are_refused() -> None:
    sim, runner = client()
    for call in (
        sim.tap(UDID, -1, 0),
        sim.swipe(UDID, (0, 0), (0, -1), 1),
        sim.swipe(UDID, (0, 0), (0, 0), -1),
        sim.input_text(UDID, "--help"),
    ):
        with pytest.raises(AdbCommandFailed):
            await call
    assert runner.commands == []


async def test_dump_ui_lists_jobs_after_the_tree() -> None:
    tree = '[{"pid": 83717, "frame": {"x": 1, "y": 1, "width": 1, "height": 1}}]'
    sim, runner = client("2", tree, fixture("launchctl_list.txt"))
    xml = await sim.dump_ui(UDID)
    assert 'package="com.apple.family"' in xml
    assert 'bounds="[2,2][4,4]"' in xml
    assert runner.argv[1:] == [
        ("describe-ui", "--udid", UDID),
        ("spawn", UDID, "launchctl", "list"),
    ]


async def test_logcat_bounds_the_read_and_converts_since_to_utc() -> None:
    sim, runner = client(fixture("log_show.ndjson"), "")
    assert " SoftwareUpdateCoreConnect: " in await sim.logcat(UDID, None)
    zone = timezone(timedelta(hours=5, minutes=30))
    await sim.logcat(UDID, datetime(2026, 1, 1, 5, 30, tzinfo=zone))
    predicate = 'processImagePath CONTAINS "/Containers/Bundle/Application/"'
    base = ("spawn", UDID, "log", "show", "--style", "ndjson", "--predicate", predicate)
    assert runner.argv == [base, (*base, "--start", "2026-01-01 00:00:00+0000")]
    assert runner.commands[0].max_stdout_bytes == 256 * 1024 * 1024
    assert runner.commands[0].timeout_seconds == 120.0


async def test_logcat_refuses_a_naive_since() -> None:
    sim, runner = client()
    with pytest.raises(AdbCommandFailed, match="timezone-aware"):
        await sim.logcat(UDID, datetime(2026, 1, 1))  # noqa: DTZ001  # the case under test
    assert runner.commands == []
