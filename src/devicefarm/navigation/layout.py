"""Text-layout checks over one hierarchy: what the screen cannot show of its own labels.

The checks answer three questions a hierarchy can answer alone — text the app cut short (a
trailing ellipsis), a text node wholly outside the screen, and a text node with no area — plus
one it cannot: whether the app actually lost text behind a marker. That last answer comes from
an `EllipsisHook`, which WP12 implements over the MAUI debug hook. The hook is a protocol here
rather than in `contracts/` because WP11 is its only consumer so far; if a second module needs
it, it moves without changing a caller.

Screen text is untrusted: a finding carries the text for the caller to inspect but the
message names only the node index and the kind, so a report or a log cannot quote it.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum
from typing import Final, Protocol

from devicefarm.contracts.ids import AdbSerial
from devicefarm.contracts.models import Bounds, UiHierarchy, UiNode

# Characters an app may end a truncated label with: U+2026 and a run of ASCII dots.
ELLIPSIS_MARKERS: Final = ("\u2026", "...")


class EllipsisHook(Protocol):
    """Reports whether the app knows it lost text for a node the hierarchy shows cut short.

    WP12 implements this over the MAUI debug hook. `None` means the app has no report for this
    node, and the marker alone decides.
    """

    async def lost_text(self, serial: AdbSerial, node: UiNode) -> bool | None:
        """Return `True` if the app holds text this node does not show, `False` if not."""
        ...


class FindingKind(StrEnum):
    """Why a node is listed."""

    ELLIPSIS_MARKER = "ellipsis_marker"
    ELLIPSIS_HOOK = "ellipsis_hook"
    OUTSIDE_SCREEN = "outside_screen"
    EMPTY_BOX = "empty_box"


@dataclass(frozen=True, slots=True)
class LayoutFinding:
    """One node that cannot show its text.

    `text` is the on-screen text, untrusted; `message` deliberately does not repeat it.
    """

    node_index: int
    kind: FindingKind
    text: str
    message: str


def text_nodes(root: UiNode) -> list[UiNode]:
    """Return every node with non-empty text, in document order."""
    found: list[UiNode] = []
    pending = [root]
    while pending:
        current = pending.pop()
        if current.text:
            found.append(current)
        pending.extend(reversed(current.children))
    return found


def has_ellipsis_marker(text: str) -> bool:
    """True if `text` ends with a marker an app uses for a label it cut short."""
    stripped = text.rstrip()
    return stripped.endswith(ELLIPSIS_MARKERS)


async def check_text_layout(
    screen: UiHierarchy, display: Bounds, serial: AdbSerial, hook: EllipsisHook | None = None
) -> list[LayoutFinding]:
    """List the text nodes of `screen` that cannot show their text inside `display`.

    Args:
        screen: The captured hierarchy.
        display: The visible screen rectangle, in physical pixels.
        serial: The phone the screen came from, so a hook can address its report.
        hook: Optional app-side report of lost text; without one only markers decide.

    Returns:
        One finding per offending node, in document order.
    """
    findings: list[LayoutFinding] = []
    for index, node in enumerate(text_nodes(screen.root)):
        geo = _geometry_finding(index, node, display)
        if geo is not None:
            findings.append(geo)
            continue
        finding = await _ellipsis_finding(index, node, hook, serial)
        if finding is not None:
            findings.append(finding)
    return findings


def _geometry_finding(index: int, node: UiNode, display: Bounds) -> LayoutFinding | None:
    bounds = node.bounds
    if bounds.right <= bounds.left or bounds.bottom <= bounds.top:
        return LayoutFinding(
            node_index=index,
            kind=FindingKind.EMPTY_BOX,
            text=node.text or "",
            message=f"text node {index} has an empty box and cannot show its text",
        )
    if (
        bounds.right <= display.left
        or bounds.bottom <= display.top
        or bounds.left >= display.right
        or bounds.top >= display.bottom
    ):
        return LayoutFinding(
            node_index=index,
            kind=FindingKind.OUTSIDE_SCREEN,
            text=node.text or "",
            message=f"text node {index} lies wholly outside the screen",
        )
    return None


async def _ellipsis_finding(
    index: int, node: UiNode, hook: EllipsisHook | None, serial: AdbSerial
) -> LayoutFinding | None:
    marked = has_ellipsis_marker(node.text or "")
    if hook is None:
        return _marker_finding(index, node) if marked else None
    report = await hook.lost_text(serial, node)
    if report is None:
        return _marker_finding(index, node) if marked else None
    if not report:
        return None
    kind = FindingKind.ELLIPSIS_MARKER if marked else FindingKind.ELLIPSIS_HOOK
    return LayoutFinding(
        node_index=index,
        kind=kind,
        text=node.text or "",
        message=f"text node {index} is shown cut short; the app reports text it does not show",
    )


def _marker_finding(index: int, node: UiNode) -> LayoutFinding:
    return LayoutFinding(
        node_index=index,
        kind=FindingKind.ELLIPSIS_MARKER,
        text=node.text or "",
        message=f"text node {index} ends with an ellipsis, so its label was cut short",
    )
