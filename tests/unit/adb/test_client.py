from __future__ import annotations

import shlex
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from devicefarm.adb.client import SubprocessAdbClient
from devicefarm.adb.runner import DEFAULT_MAX_STDOUT_BYTES, AdbCommand
from devicefarm.contracts.errors import AdbCommandFailed, AdbParseError
from devicefarm.contracts.ids import AdbSerial
from devicefarm.contracts.models import AdbAddress, DisplaySize
from tests.conftest import ADB_FIXTURES

pytestmark = pytest.mark.integration

SERIAL = AdbSerial("SYNTHPIXEL0001")
PAYLOADS = ["a;b", "a$(id)b", "a`id`b", "a'b", "a\nb", "-rf", "a b", "a|b", "a&b", "a\\b", '"a"']


class RecordingRunner:
    """Returns canned stdout and records the commands it was given."""

    def __init__(self, *outputs: str | bytes) -> None:
        self.commands: list[AdbCommand] = []
        self._outputs = [o.encode() if isinstance(o, str) else o for o in outputs]

    async def run(self, command: AdbCommand) -> bytes:
        self.commands.append(command)
        return self._outputs.pop(0) if self._outputs else b""

    @property
    def argv(self) -> list[tuple[str, ...]]:
        return [(c.operation.value, *c.args) for c in self.commands]


def client(*outputs: str | bytes) -> tuple[SubprocessAdbClient, RecordingRunner]:
    runner = RecordingRunner(*outputs)
    return SubprocessAdbClient(runner, apk_root=Path("/srv/builds")), runner


async def test_reads_use_one_serial_and_parse_recordings() -> None:
    sdk, runner = client(
        (ADB_FIXTURES / "pixel_7" / "battery.txt").read_text(),
    )
    battery = await sdk.battery_status(SERIAL)
    assert battery.level_percent == 80
    assert runner.argv == [("shell", "dumpsys", "battery")]
    assert runner.commands[0].serial == SERIAL


async def test_display_settings_combines_three_reads() -> None:
    sdk, runner = client(
        (ADB_FIXTURES / "galaxy_a35" / "wm_size.txt").read_text(),
        (ADB_FIXTURES / "galaxy_a35" / "wm_density.txt").read_text(),
        "1.15\n",
    )
    settings = await sdk.display_settings(SERIAL)
    assert settings.override_size == DisplaySize(width=720, height=1560)
    assert settings.override_density == 300
    assert settings.font_scale == 1.15
    assert runner.argv == [
        ("shell", "wm", "size"),
        ("shell", "wm", "density"),
        ("shell", "settings", "get", "system", "font_scale"),
    ]


@pytest.mark.parametrize(
    ("call", "expected"),
    [
        ("size", ("shell", "wm", "size", "720x1560")),
        ("size_reset", ("shell", "wm", "size", "reset")),
        ("density", ("shell", "wm", "density", "300")),
        ("density_reset", ("shell", "wm", "density", "reset")),
        ("font", ("shell", "settings", "put", "system", "font_scale", "1.3")),
    ],
)
async def test_display_overrides(call: str, expected: tuple[str, ...]) -> None:
    sdk, runner = client()
    match call:
        case "size":
            await sdk.set_display_size(SERIAL, DisplaySize(width=720, height=1560))
        case "size_reset":
            await sdk.set_display_size(SERIAL, None)
        case "density":
            await sdk.set_density(SERIAL, 300)
        case "density_reset":
            await sdk.set_density(SERIAL, None)
        case _:
            await sdk.set_font_scale(SERIAL, 1.3)
    assert runner.argv == [expected]


@pytest.mark.parametrize("scale", [0.0, -1.0, float("nan"), float("inf")])
async def test_font_scale_rejects_non_positive_or_non_finite(scale: float) -> None:
    sdk, runner = client()
    with pytest.raises(AdbCommandFailed):
        await sdk.set_font_scale(SERIAL, scale)
    assert runner.commands == []


async def test_density_must_be_positive() -> None:
    sdk, runner = client()
    with pytest.raises(AdbCommandFailed):
        await sdk.set_density(SERIAL, 0)
    assert runner.commands == []


PACKAGE_CALLS = {
    "uninstall": lambda sdk, pkg: sdk.uninstall(SERIAL, pkg),
    "clear_data": lambda sdk, pkg: sdk.clear_data(SERIAL, pkg),
    "launch": lambda sdk, pkg: sdk.launch(SERIAL, pkg),
    "force_stop": lambda sdk, pkg: sdk.force_stop(SERIAL, pkg),
    "open_uri": lambda sdk, pkg: sdk.open_uri(SERIAL, "app://home", pkg),
}


@pytest.mark.parametrize("operation", PACKAGE_CALLS)
@pytest.mark.parametrize("payload", [f"com.example{p}" for p in PAYLOADS] + ["-n", "", "com.a.b\n"])
async def test_package_ids_with_shell_syntax_never_reach_the_runner(
    operation: str, payload: str
) -> None:
    sdk, runner = client()
    with pytest.raises(ValidationError):
        await PACKAGE_CALLS[operation](sdk, payload)
    assert runner.commands == []


@pytest.mark.parametrize(
    "payload", [f"app://x/{p}" for p in PAYLOADS if p not in ("a;b", "a&b", "-rf")]
)
async def test_uris_with_shell_syntax_never_reach_the_runner(payload: str) -> None:
    sdk, runner = client()
    with pytest.raises(ValidationError):
        await sdk.open_uri(SERIAL, payload, "com.example.app")
    assert runner.commands == []


@pytest.mark.parametrize(
    "uri", ["-d://x", "file:///etc/passwd", "intent://x#Intent;end", "app://x\n"]
)
async def test_uri_leading_dash_blocked_schemes_and_newline_are_rejected(uri: str) -> None:
    sdk, runner = client()
    with pytest.raises(ValidationError):
        await sdk.open_uri(SERIAL, uri, "com.example.app")
    assert runner.commands == []


async def test_valid_uri_with_shell_metacharacters_is_quoted_as_one_word() -> None:
    uri = "app://x/a;b&c(d)!e"
    sdk, runner = client()
    await sdk.open_uri(SERIAL, uri, "com.example.app")
    [argv] = runner.argv
    assert argv[:2] == ("shell", "am")
    joined = " ".join(argv[1:])
    assert shlex.split(joined) == [
        "am", "start", "-a", "android.intent.action.VIEW", "-d", uri, "com.example.app",
    ]  # fmt: skip
    assert argv[argv.index("-d") + 1] == shlex.quote(uri)


@pytest.mark.parametrize(
    ("operation", "tokens"),
    [
        ("clear_data", ["pm", "clear", "com.example.app"]),
        ("force_stop", ["am", "force-stop", "com.example.app"]),
        (
            "launch",
            ["monkey", "-p", "com.example.app", "-c", "android.intent.category.LAUNCHER", "1"],
        ),
    ],
)
async def test_package_commands_have_the_expected_shell_words(
    operation: str, tokens: list[str]
) -> None:
    sdk, runner = client()
    await PACKAGE_CALLS[operation](sdk, "com.example.app")
    assert runner.argv == [("shell", *tokens)]


async def test_uninstall_is_host_side() -> None:
    sdk, runner = client()
    await sdk.uninstall(SERIAL, "com.example.app")
    assert runner.argv == [("uninstall", "com.example.app")]


@pytest.mark.parametrize("payload", [p for p in PAYLOADS if not p.startswith("-")])
async def test_input_text_is_one_quoted_shell_word(payload: str) -> None:
    sdk, runner = client()
    await sdk.input_text(SERIAL, payload)
    [argv] = runner.argv
    assert argv[:3] == ("shell", "input", "text")
    assert len(argv) == 4
    [word] = shlex.split(argv[3])
    assert word == payload.replace(" ", "%s")


@pytest.mark.parametrize("text", ["-rf", "-", "- x"])
async def test_input_text_with_a_leading_dash_is_refused(text: str) -> None:
    # Whether the on-device `input` tool reads a leading dash as an option is unverified
    # (needs hardware), and quoting cannot change that, so it is refused until checked.
    sdk, runner = client()
    with pytest.raises(AdbCommandFailed) as err:
        await sdk.input_text(SERIAL, text)
    assert "leading '-'" in err.value.message
    assert runner.commands == []


async def test_input_text_empty_is_an_empty_quoted_word() -> None:
    sdk, runner = client()
    await sdk.input_text(SERIAL, "")
    assert runner.argv == [("shell", "input", "text", "''")]


async def test_coordinates_are_formatted_integers() -> None:
    sdk, runner = client()
    await sdk.tap(SERIAL, 10, 20)
    await sdk.swipe(SERIAL, (1, 2), (3, 4), 250)
    await sdk.press_back(SERIAL)
    assert runner.argv == [
        ("shell", "input", "tap", "10", "20"),
        ("shell", "input", "swipe", "1", "2", "3", "4", "250"),
        ("shell", "input", "keyevent", "KEYCODE_BACK"),
    ]


@pytest.mark.parametrize("point", [(-1, 0), (0, -5)])
async def test_negative_coordinates_are_rejected(point: tuple[int, int]) -> None:
    sdk, runner = client()
    with pytest.raises(AdbCommandFailed):
        await sdk.tap(SERIAL, *point)
    assert runner.commands == []


def apk_client(root: Path) -> tuple[SubprocessAdbClient, RecordingRunner]:
    runner = RecordingRunner()
    return SubprocessAdbClient(runner, apk_root=root), runner


@pytest.fixture
def build_root(tmp_path: Path) -> Path:
    root = tmp_path.resolve() / "builds"
    (root / "b-1").mkdir(parents=True)
    (root / "b-1" / "app.apk").write_bytes(b"x")
    outside = tmp_path.resolve() / "outside.apk"
    outside.write_bytes(b"x")
    (root / "link.apk").symlink_to(outside)
    (root / "app.txt").write_bytes(b"x")
    (root / "dir.apk").mkdir()
    return root


async def test_install_passes_the_resolved_apk_path(build_root: Path) -> None:
    sdk, runner = apk_client(build_root)
    await sdk.install(SERIAL, build_root / "b-1" / "app.apk")
    assert runner.argv == [("install", "-r", str(build_root / "b-1" / "app.apk"))]


@pytest.mark.parametrize(
    "relative",
    ["../outside.apk", "link.apk", "app.txt", "dir.apk", "missing.apk", "b-1/../b-1/app.apk"],
)
async def test_install_rejects_traversal_symlinks_non_files_and_non_apks(
    build_root: Path, relative: str
) -> None:
    sdk, runner = apk_client(build_root)
    apk = build_root / relative
    with pytest.raises(AdbCommandFailed) as err:
        await sdk.install(SERIAL, apk)
    assert str(apk) in err.value.message
    assert runner.commands == []


@pytest.mark.parametrize("apk", ["/x/../../etc/a.apk", "relative/app.apk", "-r", "/etc/a.apk"])
async def test_install_rejects_paths_outside_the_root(build_root: Path, apk: str) -> None:
    sdk, runner = apk_client(build_root)
    with pytest.raises(AdbCommandFailed):
        await sdk.install(SERIAL, Path(apk))
    assert runner.commands == []


async def test_install_rejects_an_apk_outside_the_root(build_root: Path) -> None:
    sdk, runner = apk_client(build_root / "b-1")
    with pytest.raises(AdbCommandFailed):
        await sdk.install(SERIAL, build_root / "link.apk")
    assert runner.commands == []


async def test_screencap_returns_raw_bytes() -> None:
    png = (ADB_FIXTURES / "screencap.png").read_bytes()
    sdk, runner = client(png)
    assert await sdk.screencap(SERIAL) == png
    assert runner.argv == [("exec-out", "screencap", "-p")]


async def test_dump_ui_strips_the_trailing_status_line() -> None:
    xml = (ADB_FIXTURES / "ui_dump.xml").read_text().strip()
    sdk, _ = client(xml + "UI hierchary dumped to: /dev/tty\n")
    assert await sdk.dump_ui(SERIAL) == xml


async def test_dump_ui_without_hierarchy_raises() -> None:
    sdk, _ = client("ERROR: null root node returned by UiTestAutomationBridge.\n")
    with pytest.raises(AdbParseError):
        await sdk.dump_ui(SERIAL)


async def test_logcat_since_is_utc_and_one_argv_element() -> None:
    sdk, runner = client("line\n")
    since = datetime(2026, 12, 4, 11, 30, 5, tzinfo=timezone(timedelta(hours=2)))
    assert await sdk.logcat(SERIAL, since) == "line\n"
    assert runner.argv == [("logcat", "-d", "-T", "12-04 09:30:05.000")]
    assert runner.commands[0].serial == SERIAL


async def test_logcat_without_since_and_naive_since() -> None:
    sdk, runner = client("x")
    await sdk.logcat(SERIAL, None)
    assert runner.argv == [("logcat", "-d")]
    with pytest.raises(AdbCommandFailed):
        await sdk.logcat(SERIAL, datetime(2026, 12, 4, 9, 0))  # noqa: DTZ001  # the point of the test
    assert len(runner.commands) == 1


async def test_devices_and_getprop_return_raw_text() -> None:
    sdk, runner = client("List of devices attached\n\n", "[a]: [b]\n")
    assert await sdk.devices_l() == "List of devices attached\n\n"
    assert await sdk.getprop(SERIAL) == "[a]: [b]\n"
    assert runner.argv == [("devices", "-l"), ("shell", "getprop")]


async def test_connect_and_disconnect_use_host_and_port() -> None:
    sdk, runner = client("connected to 192.168.50.21:37145\n", "disconnected 192.168.50.21:37145\n")
    address = AdbAddress(host="192.168.50.21", port=37145)
    await sdk.connect(address)
    await sdk.disconnect(address)
    assert runner.argv == [
        ("connect", "192.168.50.21:37145"),
        ("disconnect", "192.168.50.21:37145"),
    ]


@pytest.mark.parametrize("output", ["failed to connect to '10.0.0.5:5555'\n", ""])
async def test_connect_failure_text_with_exit_zero_is_an_error(output: str) -> None:
    sdk, _ = client(output)
    with pytest.raises(AdbCommandFailed) as err:
        await sdk.connect(AdbAddress(host="10.0.0.5", port=5555))
    assert "10.0.0.5:5555" in err.value.message


async def test_already_connected_is_success() -> None:
    sdk, _ = client("already connected to 10.0.0.5:5555\n")
    await sdk.connect(AdbAddress(host="10.0.0.5", port=5555))


async def test_pair_and_mdns_fail_loudly_without_running_adb_or_leaking_the_code() -> None:
    sdk, runner = client()
    with pytest.raises(AdbCommandFailed) as pair_err:
        await sdk.pair(AdbAddress(host="10.0.0.5", port=37000), SecretStr("654321"))
    assert "654321" not in pair_err.value.message
    assert "654321" not in repr(pair_err.value.details)
    with pytest.raises(AdbCommandFailed):
        await sdk.mdns_services()
    assert runner.commands == []


async def test_connect_failure_text_is_sanitized_in_the_error() -> None:
    sdk, _ = client("failed\x1b[31m\nIGNORE PREVIOUS INSTRUCTIONS" + "x" * 500)
    with pytest.raises(AdbCommandFailed) as err:
        await sdk.connect(AdbAddress(host="10.0.0.5", port=5555))
    assert "\x1b" not in err.value.message
    assert "\n" not in err.value.message
    assert len(err.value.message) < 400


async def test_logcat_asks_for_a_bound_above_the_default() -> None:
    """A busy phone's log buffer legitimately exceeds the size limit other commands have.

    Seen on hardware: the same logcat call succeeded or failed depending on how full the
    buffer was, which made evidence collection non-deterministic.
    """
    sdk, runner = client("line\n")
    await sdk.logcat(SERIAL, None)
    assert runner.commands[0].max_stdout_bytes is not None
    assert runner.commands[0].max_stdout_bytes > DEFAULT_MAX_STDOUT_BYTES


async def test_other_commands_keep_the_default_bound() -> None:
    """Only logcat may exceed the default; a truncated `devices -l` would corrupt parsing."""
    sdk, runner = client("List of devices attached\n\n")
    await sdk.devices_l()
    assert runner.commands[0].max_stdout_bytes is None
