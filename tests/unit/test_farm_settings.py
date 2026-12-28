from __future__ import annotations

import os
from pathlib import Path

import pytest

from devicefarm.adb.client import SubprocessAdbClient
from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.contracts.states import Framework
from devicefarm.farm import (
    FarmSettings,
    build_providers,
    device_client,
    load_farm_settings,
    resolve_tokens,
)
from devicefarm.ios.client import SimulatorClient
from devicefarm.serve import require_loopback

pytestmark = pytest.mark.unit

DIGEST = "sha256:" + "a" * 64
VALID = f"""
data_dir = "/var/lib/devicefarm"
caller = "claude-code"
repo_config = "/srv/app/devicefarm.yaml"

[tokens]
claude-code = "env:DF_TOKEN_CLAUDE"

[build]
worktree_root = "/srv/worktrees"
gradle_image = "registry.example/gradle@{DIGEST}"
"""


def _write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "farm.toml"
    path.write_text(text)
    return path


def _settings(tmp_path: Path, text: str = VALID) -> FarmSettings:
    return load_farm_settings(_write(tmp_path, text))


def test_valid_file_loads_with_build_defaults(tmp_path: Path) -> None:
    settings = _settings(tmp_path)

    assert settings.caller == "claude-code"
    assert settings.build.docker_bin == "docker"
    assert settings.build.gradle_network == "none"
    assert settings.build.container_user == "1000:1000"


def test_gradle_cache_dir_is_off_unless_configured(tmp_path: Path) -> None:
    assert _settings(tmp_path).build.gradle_cache_dir is None


def test_gradle_cache_dir_is_read_from_the_build_table(tmp_path: Path) -> None:
    text = VALID.replace("[build]\n", '[build]\ngradle_cache_dir = "/var/lib/df/gradle"\n')
    assert _settings(tmp_path, text).build.gradle_cache_dir == Path("/var/lib/df/gradle")


def test_a_literal_token_is_refused_so_secrets_stay_out_of_the_file(tmp_path: Path) -> None:
    text = VALID.replace("env:DF_TOKEN_CLAUDE", "s3cret-token-value")
    with pytest.raises(ConfigInvalid) as caught:
        _settings(tmp_path, text)
    assert caught.value.details["field"] == "tokens.claude-code"
    assert "s3cret-token-value" not in str(caught.value)


def test_unknown_key_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ConfigInvalid) as caught:
        _settings(tmp_path, "surprise = 1\n" + VALID)
    assert caught.value.details["field"] == "surprise"


def test_missing_required_field_names_it(tmp_path: Path) -> None:
    with pytest.raises(ConfigInvalid) as caught:
        _settings(tmp_path, VALID.replace('caller = "claude-code"\n', ""))
    assert caught.value.details["field"] == "caller"


def test_invalid_toml_and_missing_file_are_config_errors(tmp_path: Path) -> None:
    with pytest.raises(ConfigInvalid, match="not valid TOML"):
        _settings(tmp_path, "data_dir = ")
    with pytest.raises(ConfigInvalid, match="cannot read"):
        load_farm_settings(tmp_path / "absent.toml")


def test_tokens_resolve_from_the_environment(tmp_path: Path) -> None:
    tokens = resolve_tokens(_settings(tmp_path), {"DF_TOKEN_CLAUDE": "abc"})
    assert tokens["claude-code"].get_secret_value() == "abc"


@pytest.mark.parametrize("environ", [{}, {"DF_TOKEN_CLAUDE": ""}])
def test_unset_or_empty_token_variable_is_refused_by_name(
    tmp_path: Path, environ: dict[str, str]
) -> None:
    with pytest.raises(ConfigInvalid) as caught:
        resolve_tokens(_settings(tmp_path), environ)
    assert caught.value.details == {"caller": "claude-code", "variable": "DF_TOKEN_CLAUDE"}


def test_caller_without_a_token_entry_is_refused(tmp_path: Path) -> None:
    settings = _settings(tmp_path, VALID.replace('caller = "claude-code"', 'caller = "other"'))
    with pytest.raises(ConfigInvalid) as caught:
        resolve_tokens(settings, {"DF_TOKEN_CLAUDE": "abc"})
    assert caught.value.details == {"caller": "other"}


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_loopback_hosts_are_accepted(host: str) -> None:
    require_loopback(host)


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.20", "::", "farm.example.com", ""])  # noqa: S104  # refused values under test
def test_any_other_host_is_refused_with_the_host_in_the_message(host: str) -> None:
    with pytest.raises(ConfigInvalid) as caught:
        require_loopback(host)
    assert caught.value.details["host"] == host


def _repo(tmp_path: Path, framework: str) -> FarmSettings:
    repo = tmp_path / "devicefarm.yaml"
    repo.write_text(
        f"app:\n  framework: {framework}\n  package_id: com.example.app\n"
        f"build:\n  provider: {framework}\n  timeout_seconds: 60\n"
    )
    return _settings(tmp_path, VALID.replace("/srv/app/devicefarm.yaml", str(repo)))


def _environ(tmp_path: Path, *tools: str) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for tool in tools:
        (bin_dir / tool).write_text("")
        (bin_dir / tool).chmod(0o700)
    return {"PATH": str(bin_dir), "HOME": str(tmp_path)}


@pytest.mark.parametrize(
    ("framework", "tools", "client_type"),
    [
        ("android-native", ("adb",), SubprocessAdbClient),
        ("ios-simulator", ("xcrun",), SimulatorClient),
        ("ios-simulator", ("xcrun", "axe"), SimulatorClient),
    ],
)
async def test_the_client_follows_the_framework_and_needs_only_its_own_tools(
    tmp_path: Path, framework: str, tools: tuple[str, ...], client_type: type
) -> None:
    client = await device_client(_repo(tmp_path, framework), _environ(tmp_path, *tools))
    assert type(client) is client_type


@pytest.mark.parametrize(
    ("framework", "installed", "missing"),
    [("android-native", "xcrun", "adb"), ("ios-simulator", "adb", "xcrun")],
)
async def test_a_missing_platform_tool_is_named(
    tmp_path: Path, framework: str, installed: str, missing: str
) -> None:
    with pytest.raises(ConfigInvalid) as caught:
        await device_client(_repo(tmp_path, framework), _environ(tmp_path, installed))
    assert caught.value.details == {"tool": missing}


def _rooted(tmp_path: Path) -> FarmSettings:
    worktrees = tmp_path / "worktrees"
    worktrees.mkdir(mode=0o700)
    text = VALID.replace("/srv/worktrees", str(worktrees))
    return _settings(tmp_path, text.split("gradle_image")[0])


def test_ios_builds_need_no_gradle_image(tmp_path: Path) -> None:
    root = Path(os.path.realpath(tmp_path))
    data_dir = root / "data"
    data_dir.mkdir(mode=0o700)
    providers = build_providers(_rooted(root), Framework.IOS_SIMULATOR, data_dir, os.geteuid())
    assert list(providers) == [Framework.IOS_SIMULATOR]


def test_android_builds_still_require_a_gradle_image(tmp_path: Path) -> None:
    root = Path(os.path.realpath(tmp_path))
    data_dir = root / "data"
    data_dir.mkdir(mode=0o700)
    with pytest.raises(ConfigInvalid) as caught:
        build_providers(_rooted(root), Framework.ANDROID_NATIVE, data_dir, os.geteuid())
    assert caught.value.details == {"field": "build.gradle_image"}
