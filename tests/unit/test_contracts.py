from __future__ import annotations

import inspect
import typing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from pydantic import BaseModel, TypeAdapter, ValidationError

from devicefarm.contracts import errors, models, protocols
from devicefarm.contracts.ids import AdbSerial, BuildId
from devicefarm.contracts.states import AdbConnectionState, ArtifactKind, Framework

pytestmark = pytest.mark.unit

SHA = "0123456789abcdef0123456789abcdef01234567"

CONTRACT_MODELS = [
    obj
    for _, obj in inspect.getmembers(models, inspect.isclass)
    if issubclass(obj, BaseModel) and obj.__module__ == models.__name__
]


@pytest.mark.parametrize("model", CONTRACT_MODELS, ids=lambda m: m.__name__)
def test_every_model_is_frozen_and_forbids_extra(model: type[BaseModel]) -> None:
    assert model.model_config.get("frozen") is True
    assert model.model_config.get("extra") == "forbid"


def _meta(**overrides: object) -> models.ArtifactMeta:
    fields: dict[str, object] = {
        "kind": ArtifactKind.SCREENSHOT,
        "media_type": "image/png",
        "build_id": BuildId("b-1"),
        "commit_sha": SHA,
    }
    fields.update(overrides)
    return models.ArtifactMeta.model_validate(fields)


def test_unknown_field_is_rejected() -> None:
    with pytest.raises(ValidationError, match="extra_forbidden"):
        _meta(colour="red")


def test_instances_cannot_be_mutated() -> None:
    meta = _meta()
    with pytest.raises(ValidationError, match="frozen_instance"):
        meta.label = "after"  # type: ignore[misc]  # asserting the runtime guard


@pytest.mark.parametrize("sha", ["", "abc", SHA.upper(), SHA + "0"])
def test_commit_sha_must_be_full_lowercase_hex(sha: str) -> None:
    with pytest.raises(ValidationError, match="string_pattern_mismatch"):
        _meta(commit_sha=sha)


def test_naive_datetimes_are_rejected() -> None:
    root = models.UiNode(
        class_name="android.widget.FrameLayout",
        bounds=models.Bounds(left=0, top=0, right=1080, bottom=2400),
    )
    with pytest.raises(ValidationError, match="timezone_aware"):
        models.UiHierarchy(captured_at=datetime(2026, 1, 1), root=root)  # noqa: DTZ001
    aware = datetime(2026, 1, 1, tzinfo=timezone(timedelta(hours=5)))
    assert models.UiHierarchy(captured_at=aware, root=root).captured_at == aware


def test_build_request_rejects_non_positive_timeout() -> None:
    with pytest.raises(ValidationError, match="greater_than"):
        models.BuildRequest(
            build_id=BuildId("b-1"),
            commit_sha=SHA,
            worktree=Path("w"),
            output_dir=Path("o"),
            timeout_seconds=0,
        )


def test_error_codes_are_unique_and_errors_carry_details() -> None:
    classes = [
        obj
        for _, obj in inspect.getmembers(errors, inspect.isclass)
        if issubclass(obj, errors.DeviceFarmError)
    ]
    codes = [c.code for c in classes]
    assert len(codes) == len(set(codes))

    err = errors.DeviceUnavailable("SYNTH0001 is leased", {"device_id": "d-1"})
    assert isinstance(err, errors.DeviceFarmError)
    assert (err.code, err.message, err.details) == (
        "device_unavailable",
        "SYNTH0001 is leased",
        {"device_id": "d-1"},
    )


def test_no_protocol_method_accepts_a_raw_command() -> None:
    forbidden = {"command", "cmd", "argv", "args", "shell", "script"}
    for _, proto in inspect.getmembers(protocols, inspect.isclass):
        if proto.__module__ != protocols.__name__:
            continue
        for name, member in inspect.getmembers(proto, inspect.isfunction):
            if name.startswith("_"):
                continue
            params = set(inspect.signature(member).parameters)
            assert not params & forbidden, f"{proto.__name__}.{name} takes {params & forbidden}"
            assert "shell" not in name, f"{proto.__name__}.{name}"


@pytest.mark.parametrize("host", ["-s", "--tcpip", "host name", "a;b", ""])
def test_adb_address_host_cannot_be_an_option_or_contain_separators(host: str) -> None:
    with pytest.raises(ValidationError, match="string_pattern_mismatch"):
        models.AdbAddress(host=host, port=5555)


@pytest.mark.parametrize("port", [0, 65536])
def test_ports_are_bounded(port: int) -> None:
    with pytest.raises(ValidationError):
        models.AdbAddress(host="192.168.1.2", port=port)
    with pytest.raises(ValidationError):
        models.MdnsService(name="n", service_type="_adb._tcp", host="h", port=port)


def test_adb_address_accepts_ipv4_and_hostnames() -> None:
    assert models.AdbAddress(host="192.168.50.21", port=37145).port == 37145
    assert models.AdbAddress(host="pixel-7.lan", port=1).host == "pixel-7.lan"


@pytest.mark.parametrize("level", [-1, 101])
def test_battery_level_is_a_percentage(level: int) -> None:
    with pytest.raises(ValidationError):
        models.BatteryStatus(level_percent=level, charging=False)


def test_display_settings_reject_zero_values() -> None:
    size = models.DisplaySize(width=1080, height=2400)
    with pytest.raises(ValidationError):
        models.DisplaySettings(physical_size=size, physical_density=420, font_scale=0)
    with pytest.raises(ValidationError):
        models.DisplaySize(width=0, height=2400)


def test_device_info_requires_only_serial_and_state() -> None:
    info = models.DeviceInfo(
        serial=AdbSerial("SYNTHREDMI0001"), state=AdbConnectionState.UNAUTHORIZED
    )
    assert (info.model, info.transport_id) == (None, None)
    with pytest.raises(ValidationError):
        models.DeviceInfo.model_validate({"serial": "x", "state": "recovery"})


def test_build_manifest_requires_full_checksum() -> None:
    with pytest.raises(ValidationError, match="string_pattern_mismatch"):
        models.BuildManifest(
            build_id=BuildId("b-1"),
            commit_sha=SHA,
            framework=Framework.MAUI,
            package_id="org.example.app",
            apk_sha256="abc",
            toolchain={},
        )


INJECTION = ["x; reboot", "$(id)", "`id`", "a'b", "a\nb", "-rf", "--user 0"]


@pytest.mark.parametrize("value", [*INJECTION, "", "com", "com..x", "1com.x", "com.x-y"])
def test_package_id_rejects_non_package_strings(value: str) -> None:
    with pytest.raises(ValidationError):
        TypeAdapter(models.PackageId).validate_python(value)


@pytest.mark.parametrize("value", ["com.example.myapp", "org.example.dfsample", "a.b_c.D9"])
def test_package_id_accepts_package_names(value: str) -> None:
    assert TypeAdapter(models.PackageId).validate_python(value) == value


@pytest.mark.parametrize(
    "value",
    [
        *INJECTION,
        "myapp://route/a b",
        "myapp://route/\x00",
        "file:///sdcard/x",
        "content://contacts/1",
        "intent://scan/#Intent;scheme=zxing;end",
        "javascript://alert(1)",
        "data://text/plain,x",
        "MYAPP://upper",
        "noscheme",
        "-d://x",
    ],
)
def test_app_uri_rejects_unsafe_values(value: str) -> None:
    with pytest.raises(ValidationError):
        TypeAdapter(models.AppUri).validate_python(value)


@pytest.mark.parametrize(
    "value",
    [
        "myapp://debug/route/profile",
        "dfsample://route/login?user=a&x=1",
        "https://example.org/p#frag",
    ],
)
def test_app_uri_accepts_app_and_web_links(value: str) -> None:
    assert TypeAdapter(models.AppUri).validate_python(value) == value


def test_adb_client_package_and_uri_params_use_validated_types() -> None:
    checked = 0
    for name, member in inspect.getmembers(protocols.AdbClient, inspect.isfunction):
        hints = typing.get_type_hints(member, globalns=vars(protocols))
        if "package_id" in hints:
            assert hints["package_id"] is models.PackageId, name
            checked += 1
        if "uri" in hints:
            assert hints["uri"] is models.AppUri, name
            checked += 1
    assert checked == 6
