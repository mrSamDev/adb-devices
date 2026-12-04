from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from devicefarm import config as repo_config
from devicefarm.config import load_repo_config
from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.contracts.states import Framework

pytestmark = pytest.mark.unit

EXAMPLE = Path(__file__).parents[1] / "fixtures" / "config" / "devicefarm.yaml"


def _write(tmp_path: Path, doc: object) -> Path:
    path = tmp_path / "devicefarm.yaml"
    path.write_text(yaml.safe_dump(doc))
    return path


def _example() -> dict[str, dict[str, object]]:
    loaded: dict[str, dict[str, object]] = yaml.safe_load(EXAMPLE.read_text())
    return loaded


async def test_plan_example_loads() -> None:
    config = await load_repo_config(EXAMPLE)
    assert config.app.framework is Framework.MAUI
    assert config.build.project_file == "src/MyApp/MyApp.csproj"
    assert config.build.timeout_seconds == 900
    assert config.navigation is not None
    assert config.navigation.paths_dir == ".devicefarm/paths"
    assert config.setup.test_account == "env:DF_TEST_ACCOUNT"
    assert config.selectors.test_id is repo_config.TestIdAttribute.AUTO
    assert config.inspectors == ("uiautomator", "webview")
    assert config.devices.min_api_level == 29


async def test_minimal_prebuilt_config_uses_defaults(tmp_path: Path) -> None:
    doc = {
        "app": {"framework": "prebuilt", "package_id": "org.example.app"},
        "build": {"provider": "prebuilt", "timeout_seconds": 60},
    }
    config = await load_repo_config(_write(tmp_path, doc))
    assert config.navigation is None
    assert config.inspectors == ("uiautomator",)
    assert config.setup.test_account is None


@pytest.mark.parametrize(
    ("section", "key", "value", "field"),
    [
        ("build", "project_file", "/etc/passwd", "build.project_file"),
        ("build", "project_file", "../other/App.csproj", "build.project_file"),
        ("build", "project_file", "src/../../x.csproj", "build.project_file"),
        ("build", "project_file", "src\\App.csproj", "build.project_file"),
        ("build", "project_file", "", "build.project_file"),
        ("navigation", "paths_dir", "/abs/paths", "navigation.paths_dir"),
        ("navigation", "route_url", "myapp://debug/route", "navigation.route_url"),
        ("setup", "test_account", "hunter2", "setup.test_account"),
        ("setup", "test_account", "env:lower", "setup.test_account"),
        ("app", "package_id", "not a package", "app.package_id"),
        ("app", "framework", "ionic", "app.framework"),
        ("build", "timeout_seconds", 0, "build.timeout_seconds"),
        ("build", "script", "rm -rf /", "build.script"),
    ],
)
async def test_invalid_values_raise_config_invalid_naming_the_field(
    tmp_path: Path, section: str, key: str, value: object, field: str
) -> None:
    doc = _example()
    doc[section][key] = value
    path = _write(tmp_path, doc)
    with pytest.raises(ConfigInvalid) as caught:
        await load_repo_config(path)
    assert caught.value.details["field"] == field
    assert caught.value.details["path"] == str(path)


async def test_missing_file_is_config_invalid(tmp_path: Path) -> None:
    with pytest.raises(ConfigInvalid, match="cannot read"):
        await load_repo_config(tmp_path / "absent.yaml")


@pytest.mark.parametrize("text", ["app: [unclosed", "just a string", ""])
async def test_non_mapping_or_broken_yaml_is_config_invalid(tmp_path: Path, text: str) -> None:
    path = tmp_path / "devicefarm.yaml"
    path.write_text(text)
    with pytest.raises(ConfigInvalid):
        await load_repo_config(path)
