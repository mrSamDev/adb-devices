from __future__ import annotations

import re
from pathlib import Path

import pytest

from devicefarm.adapters.ios_simulator import IosSimulatorAdapter
from devicefarm.config import RepoConfig, load_repo_config
from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.contracts.models import Bounds, UiNode
from devicefarm.contracts.states import Framework

pytestmark = pytest.mark.unit

PACKAGE = "dev.devicefarm.sample"
ROUTE_URL = "dfsample://route/{route}"
CONFIG = Path(__file__).parents[2] / "fixtures" / "config" / "devicefarm.yaml"


def _node(resource_id: str | None = None, content_desc: str | None = None) -> UiNode:
    return UiNode(
        class_name="Button",
        resource_id=resource_id,
        content_desc=content_desc,
        bounds=Bounds(left=0, top=0, right=10, bottom=10),
    )


async def _ios_config(**overrides: object) -> RepoConfig:
    config = await load_repo_config(CONFIG)
    return RepoConfig.model_validate(
        {
            **config.model_dump(mode="json"),
            "app": {"framework": "ios-simulator", "package_id": PACKAGE},
            **overrides,
        }
    )


@pytest.mark.parametrize("identifier", ["login_button", f"{PACKAGE}:id/login", None])
def test_test_id_is_the_accessibility_identifier_unchanged(identifier: str | None) -> None:
    node = _node(identifier, content_desc="Log in")
    assert IosSimulatorAdapter(ROUTE_URL).test_id_of(node) == identifier


def test_route_uri_inserts_the_route_literally() -> None:
    uri = IosSimulatorAdapter(ROUTE_URL).route_uri("{route.__class__}")
    assert uri == "dfsample://route/{route.__class__}"


def test_route_uri_without_a_navigation_block_names_the_missing_field() -> None:
    with pytest.raises(ConfigInvalid) as caught:
        IosSimulatorAdapter(None).route_uri("profile")
    assert caught.value.details == {"field": "navigation"}


def test_crash_pattern_matches_the_uncaught_exception_line_only() -> None:
    (pattern,) = IosSimulatorAdapter(None).crash_patterns
    prefix = "12-28 13:03:36.717 100 200 "
    fatal = "E CoreFoundation: *** Terminating app due to uncaught exception 'X'"
    assert re.search(pattern, prefix + fatal)
    assert not re.search(pattern, prefix + "E CoreFoundation: Terminating app")


async def test_from_repo_config_reads_the_route() -> None:
    adapter = IosSimulatorAdapter.from_repo_config(await _ios_config())

    assert adapter.framework is Framework.IOS_SIMULATOR
    assert adapter.route_uri("home") == "myapp://debug/route/home"


async def test_from_repo_config_refuses_another_framework() -> None:
    with pytest.raises(ConfigInvalid) as caught:
        IosSimulatorAdapter.from_repo_config(await load_repo_config(CONFIG))
    assert caught.value.details == {"framework": "maui"}


async def test_from_repo_config_refuses_content_desc_test_ids() -> None:
    config = await _ios_config(selectors={"test_id": "content-desc"})
    with pytest.raises(ConfigInvalid) as caught:
        IosSimulatorAdapter.from_repo_config(config)
    assert caught.value.details == {"field": "selectors.test_id"}
