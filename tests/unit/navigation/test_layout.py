"""Layout findings must be reproducible from a hierarchy, with the marker fallback pinned."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime

import pytest

from devicefarm.contracts.ids import AdbSerial
from devicefarm.contracts.models import Bounds, UiHierarchy, UiNode
from devicefarm.navigation.layout import (
    EllipsisHook,
    FindingKind,
    LayoutFinding,
    check_text_layout,
    text_nodes,
)
from devicefarm.testing.fakes import FakeClock

SERIAL = AdbSerial("TEST-1")
NOW = datetime(2026, 12, 4, 9, 0, tzinfo=UTC)
SCREEN = Bounds(left=0, top=0, right=1080, bottom=2400)


class RecordingHook:
    """Ellipsis hook that answers from a mapping of node text to whether text was lost."""

    def __init__(self, answers: Mapping[str | None, bool]) -> None:
        self.answers = answers
        self.asked: list[str | None] = []

    async def lost_text(self, serial: AdbSerial, node: UiNode) -> bool | None:
        self.asked.append(node.text)
        return self.answers.get(node.text)


async def layout(
    screen: UiHierarchy, display: Bounds = SCREEN, hook: EllipsisHook | None = None
) -> list[LayoutFinding]:
    return await check_text_layout(screen, display, SERIAL, hook)


def node(text: str | None, bounds: Bounds = SCREEN, **kwargs: object) -> UiNode:
    return UiNode(class_name="android.widget.TextView", text=text, bounds=bounds, **kwargs)


def hierarchy(*nodes: UiNode) -> UiHierarchy:
    return UiHierarchy(
        captured_at=NOW,
        root=UiNode(class_name="android.widget.FrameLayout", bounds=SCREEN, children=nodes),
    )


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


async def test_text_nodes_lists_only_nodes_with_text_in_document_order() -> None:
    first = node("first")
    second = node("second")
    blank = node("")
    assert [n.text for n in text_nodes(hierarchy(first, blank, second).root)] == [
        "first",
        "second",
    ]


async def test_a_screen_without_clipping_has_no_findings() -> None:
    findings = await layout(hierarchy(node("Welcome back")), SCREEN)
    assert findings == []


@pytest.mark.parametrize("text", ["A very long label…", "A label\u2026", "Label..."])
async def test_a_text_marker_flags_the_node_as_clipped(text: str) -> None:
    findings = await layout(hierarchy(node(text)))
    assert [finding.kind for finding in findings] == [FindingKind.ELLIPSIS_MARKER]


async def test_a_node_outside_the_screen_is_a_finding() -> None:
    # Wholly below the bottom edge. A box with zero or negative area is `EMPTY_BOX` instead,
    # which is what a node scrolled above the top edge looks like once negatives are clamped.
    outside = Bounds(left=0, top=2500, right=1080, bottom=2600)
    findings = await layout(hierarchy(node("Pushed off", bounds=outside)))
    assert [(finding.kind, finding.text) for finding in findings] == [
        (FindingKind.OUTSIDE_SCREEN, "Pushed off")
    ]


async def test_an_empty_box_holding_text_is_a_finding() -> None:
    empty = Bounds(left=100, top=100, right=100, bottom=100)
    findings = await layout(hierarchy(node("No room", bounds=empty)))
    assert [finding.kind for finding in findings] == [FindingKind.EMPTY_BOX]


async def test_a_node_fully_right_of_the_screen_is_a_finding() -> None:
    right_of = Bounds(left=1200, top=10, right=1400, bottom=90)
    findings = await layout(hierarchy(node("Off right", bounds=right_of)))
    assert [finding.kind for finding in findings] == [FindingKind.OUTSIDE_SCREEN]


async def test_the_hook_suppresses_a_marker_when_the_app_reports_no_lost_text() -> None:
    hook = RecordingHook({"Short label…": False})
    findings = await layout(hierarchy(node("Short label…")), hook=hook)
    assert findings == []
    assert hook.asked == ["Short label…"]


async def test_the_hook_confirms_lost_text_behind_a_marker() -> None:
    hook = RecordingHook({"A very long…": True})
    findings = await layout(hierarchy(node("A very long…")), hook=hook)
    assert [finding.kind for finding in findings] == [FindingKind.ELLIPSIS_MARKER]


async def test_a_hook_that_reports_lost_text_on_an_unmarked_label_flags_it() -> None:
    hook = RecordingHook({"Cut without a marker": True})
    findings = await layout(hierarchy(node("Cut without a marker")), hook=hook)
    assert [finding.kind for finding in findings] == [FindingKind.ELLIPSIS_HOOK]


async def test_a_hook_with_no_report_falls_back_to_the_marker() -> None:
    findings = await layout(hierarchy(node("Clipped…")))
    assert [finding.kind for finding in findings] == [FindingKind.ELLIPSIS_MARKER]
    hook_unreported = RecordingHook({})
    findings = await layout(hierarchy(node("Clipped…")), hook=hook_unreported)
    assert [finding.kind for finding in findings] == [FindingKind.ELLIPSIS_MARKER]


async def test_a_hook_is_not_asked_about_nodes_without_text() -> None:
    hook = RecordingHook({})
    empty_text = node(None)
    await layout(hierarchy(empty_text), hook=hook)
    assert hook.asked == []


async def test_each_clipped_node_gets_its_own_finding_in_document_order() -> None:
    findings = await layout(hierarchy(*(node(f"clipped {index}…") for index in range(5))))
    assert [finding.node_index for finding in findings] == [0, 1, 2, 3, 4]


async def test_a_finding_names_the_node_without_quoting_the_screen_text() -> None:
    secret = "token=abcdef…"
    findings = await layout(hierarchy(node(secret)))
    assert findings[0].text == secret
    assert secret not in findings[0].message
