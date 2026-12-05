from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from devicefarm import config as repo_config
from devicefarm.adapters.android_native import AndroidNativeAdapter
from devicefarm.automation.hierarchy import parse_ui_xml
from devicefarm.config import RepoConfig, load_repo_config
from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.contracts.models import Bounds, UiNode
from devicefarm.contracts.states import Framework

pytestmark = pytest.mark.unit

PACKAGE = "dev.devicefarm.sample"
ROUTE_URL = "dfsample://route/{route}"
FIXTURES = Path(__file__).parents[2] / "fixtures"


def _node(resource_id: str | None = None, content_desc: str | None = None) -> UiNode:
    return UiNode(
        class_name="android.widget.Button",
        resource_id=resource_id,
        content_desc=content_desc,
        bounds=Bounds(left=0, top=0, right=10, bottom=10),
    )


def test_test_id_is_the_resource_name_without_the_package_prefix() -> None:
    adapter = AndroidNativeAdapter(PACKAGE, ROUTE_URL)
    assert adapter.test_id_of(_node(f"{PACKAGE}:id/login_button")) == "login_button"


@pytest.mark.parametrize(
    "resource_id", [None, "com.android.systemui:id/clock", f"{PACKAGE}x:id/login_button"]
)
def test_resource_ids_of_other_packages_are_not_test_ids(resource_id: str | None) -> None:
    assert AndroidNativeAdapter(PACKAGE, ROUTE_URL).test_id_of(_node(resource_id)) is None


def test_content_desc_mode_reads_the_description_and_ignores_resource_id() -> None:
    adapter = AndroidNativeAdapter(PACKAGE, ROUTE_URL, repo_config.TestIdAttribute.CONTENT_DESC)
    node = _node(f"{PACKAGE}:id/login_button", content_desc="save_button")
    assert adapter.test_id_of(node) == "save_button"


def test_route_uri_fills_the_placeholder() -> None:
    assert AndroidNativeAdapter(PACKAGE, ROUTE_URL).route_uri("profile") == (
        "dfsample://route/profile"
    )


def test_route_text_is_inserted_literally_not_formatted() -> None:
    uri = AndroidNativeAdapter(PACKAGE, ROUTE_URL).route_uri("{route.__class__}")
    assert uri == "dfsample://route/{route.__class__}"


def test_route_uri_without_a_navigation_block_names_the_missing_field() -> None:
    with pytest.raises(ConfigInvalid) as caught:
        AndroidNativeAdapter(PACKAGE, None).route_uri("profile")
    assert caught.value.details == {"field": "navigation"}


async def test_from_repo_config_reads_package_route_and_selector_attribute() -> None:
    config = await load_repo_config(FIXTURES / "config" / "devicefarm.yaml")
    native = RepoConfig.model_validate(
        {
            **config.model_dump(mode="json"),
            "app": {"framework": "android-native", "package_id": PACKAGE},
        }
    )
    adapter = AndroidNativeAdapter.from_repo_config(native)

    assert adapter.framework is Framework.ANDROID_NATIVE
    assert adapter.test_id_of(_node(f"{PACKAGE}:id/ok")) == "ok"
    assert adapter.route_uri("home") == "myapp://debug/route/home"


async def test_from_repo_config_refuses_another_framework() -> None:
    maui = await load_repo_config(FIXTURES / "config" / "devicefarm.yaml")
    with pytest.raises(ConfigInvalid) as caught:
        AndroidNativeAdapter.from_repo_config(maui)
    assert caught.value.details == {"framework": "maui"}


def test_reads_test_ids_from_a_recorded_dump() -> None:
    dump = (FIXTURES / "automation" / "sample_app_login.xml").read_text()
    root = parse_ui_xml(dump, datetime(2026, 12, 5, tzinfo=UTC)).root
    adapter = AndroidNativeAdapter("org.example.dfsample", None)
    found: list[str] = []

    def walk(node: UiNode) -> None:
        test_id = adapter.test_id_of(node)
        if test_id is not None:
            found.append(test_id)
        for child in node.children:
            walk(child)

    walk(root)
    assert found
