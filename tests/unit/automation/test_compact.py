from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from devicefarm.automation.compact import compact_hierarchy
from devicefarm.automation.hierarchy import parse_ui_xml
from devicefarm.testing.fakes import FakeAppAdapter

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).parents[2] / "fixtures" / "automation"
NOW = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)
ADAPTER = FakeAppAdapter("org.example.dfsample", "dfsample://{route}")


def _compact(name: str, max_nodes: int = 500) -> dict[str, Any]:
    hierarchy = parse_ui_xml((FIXTURES / f"{name}.xml").read_text(), NOW)
    decoded: dict[str, Any] = json.loads(compact_hierarchy(hierarchy, ADAPTER, max_nodes))
    return decoded


def _flatten(nodes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    flat: list[dict[str, Any]] = []
    for node in nodes:
        flat.append(node)
        flat.extend(_flatten(node.get("children", [])))
    return flat


def test_output_is_compact_json_with_test_ids_and_boxes() -> None:
    raw = compact_hierarchy(
        parse_ui_xml((FIXTURES / "sample_app_login.xml").read_text(), NOW), ADAPTER, 500
    )
    assert ": " not in raw
    nodes = _flatten(json.loads(raw)["nodes"])
    button = next(n for n in nodes if n.get("test_id") == "login_button")
    assert button == {
        "class": "Button",
        "test_id": "login_button",
        "text": "Sign in",
        "bounds": [96, 1800, 984, 1944],
        "clickable": True,
    }


def test_nodes_without_identity_are_dropped_and_their_children_kept() -> None:
    decoded = _compact("sample_app_login")
    top = decoded["nodes"]
    assert {n["class"] for n in top} >= {"TextView", "EditText", "Button"}
    containers = {"LinearLayout", "FrameLayout"}
    assert not containers & {n["class"] for n in _flatten(top)}


def test_disabled_nodes_are_marked_and_enabled_ones_are_not() -> None:
    nodes = _flatten(_compact("sample_app_login")["nodes"])
    by_text = {n.get("text"): n for n in nodes}
    assert by_text["Disabled"]["enabled"] is False
    assert "enabled" not in by_text["Sign in"]


def test_screen_text_is_flagged_as_untrusted() -> None:
    assert _compact("hostile_text")["untrusted_text"] is True


def test_node_limit_truncates_and_says_so() -> None:
    decoded = _compact("sample_app_login", max_nodes=3)
    assert decoded["truncated"] is True
    assert len(_flatten(decoded["nodes"])) == 3


def test_complete_output_is_not_marked_truncated() -> None:
    assert _compact("maui_settings")["truncated"] is False


def test_maui_description_is_kept_for_selection() -> None:
    nodes = _flatten(_compact("maui_settings")["nodes"])
    assert any(n.get("desc") == "SaveButton" for n in nodes)
