"""Parse `uiautomator dump` XML into the contract's `UiHierarchy`.

The XML comes from the phone, so it is untrusted: size, depth and node count are bounded,
DTDs and entities are refused, and every text attribute is sanitized and capped.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import ClassVar, Final
from xml.etree import ElementTree

from devicefarm.adb.parsers import sanitize_text
from devicefarm.contracts.errors import DeviceFarmError
from devicefarm.contracts.models import Bounds, UiHierarchy, UiNode

MAX_XML_CHARS: Final = 4_000_000
MAX_NODES: Final = 20_000
MAX_DEPTH: Final = 128
MAX_TEXT_CHARS: Final = 300
_BOUNDS: Final = re.compile(r"^\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]$")
_DTD_MARKERS: Final = ("<!DOCTYPE", "<!ENTITY")


class UiParseError(DeviceFarmError):
    """The dump is not a hierarchy this service accepts."""

    code: ClassVar[str] = "ui_parse_error"


def parse_ui_xml(xml: str, captured_at: datetime) -> UiHierarchy:
    """Parse one `<hierarchy>` with a single root node.

    Negative coordinates (views scrolled above or left of the screen) are clamped to 0,
    because `Bounds` holds on-screen pixels only.

    Raises:
        UiParseError: Too large, has a DTD, is not well-formed, exceeds the depth or node
            limits, has a node without a class or valid bounds, or has other than one root.
    """
    if len(xml) > MAX_XML_CHARS:
        raise UiParseError(f"UI dump has {len(xml)} characters, over the limit of {MAX_XML_CHARS}")
    if any(marker in xml for marker in _DTD_MARKERS):
        raise UiParseError("UI dump contains a DTD or entity declaration, which is refused")
    try:
        hierarchy = ElementTree.fromstring(xml)  # noqa: S314  # DTDs and entities refused above
    except ElementTree.ParseError as err:
        raise UiParseError(f"UI dump is not well-formed XML: {err}") from err
    if hierarchy.tag != "hierarchy" or len(hierarchy) != 1:
        raise UiParseError(
            f"UI dump needs a <hierarchy> with exactly one root node, got <{hierarchy.tag}> "
            f"with {len(hierarchy)} children; the screen may be locked or mid-transition"
        )
    return UiHierarchy(captured_at=captured_at, root=_convert(hierarchy[0], 1, _NodeBudget()))


class _NodeBudget:
    def __init__(self) -> None:
        self.seen = 0

    def take(self) -> None:
        self.seen += 1
        if self.seen > MAX_NODES:
            raise UiParseError(f"UI dump has more than {MAX_NODES} nodes")


def _convert(element: ElementTree.Element, depth: int, budget: _NodeBudget) -> UiNode:
    if depth > MAX_DEPTH:
        raise UiParseError(f"UI dump is nested deeper than {MAX_DEPTH} levels")
    budget.take()
    class_name = element.get("class")
    if not class_name:
        raise UiParseError("UI dump has a node without a class attribute")
    return UiNode(
        class_name=sanitize_text(class_name, MAX_TEXT_CHARS),
        resource_id=_text(element, "resource-id"),
        text=_text(element, "text"),
        content_desc=_text(element, "content-desc"),
        bounds=_bounds(element.get("bounds", "")),
        clickable=element.get("clickable") == "true",
        enabled=element.get("enabled") != "false",
        children=tuple(_convert(child, depth + 1, budget) for child in element),
    )


def _text(element: ElementTree.Element, attribute: str) -> str | None:
    return sanitize_text(element.get(attribute, ""), MAX_TEXT_CHARS) or None


def _bounds(raw: str) -> Bounds:
    match = _BOUNDS.match(raw)
    if match is None:
        raise UiParseError(f"UI dump node has bounds {sanitize_text(raw, 40)!r}, not [l,t][r,b]")
    left, top, right, bottom = (int(value) for value in match.groups())
    if right < left or bottom < top:
        raise UiParseError(f"UI dump node has inverted bounds {sanitize_text(raw, 40)!r}")
    return Bounds(left=max(left, 0), top=max(top, 0), right=max(right, 0), bottom=max(bottom, 0))
