"""Find the node a caller means, by test ID, text, description or exact bounds."""

from __future__ import annotations

from typing import ClassVar, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from devicefarm.automation.hierarchy import MAX_TEXT_CHARS
from devicefarm.contracts.errors import DeviceFarmError
from devicefarm.contracts.models import Bounds, UiNode
from devicefarm.contracts.protocols import AppAdapter

_MAX_REPORTED_MATCHES = 5


class SelectorNotFoundError(DeviceFarmError):
    """No node matches the selector."""

    code: ClassVar[str] = "selector_not_found"


class AmbiguousSelectorError(DeviceFarmError):
    """More than one node matches; the caller must add a field to tell them apart."""

    code: ClassVar[str] = "ambiguous_selector"


class Selector(BaseModel):
    """Criteria a node must all satisfy.

    `text` and `desc` are compared with the sanitized, capped values the hierarchy holds,
    not with the raw screen text.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    test_id: str | None = Field(default=None, min_length=1, max_length=MAX_TEXT_CHARS)
    text: str | None = Field(default=None, min_length=1, max_length=MAX_TEXT_CHARS)
    desc: str | None = Field(default=None, min_length=1, max_length=MAX_TEXT_CHARS)
    bounds: Bounds | None = None

    @model_validator(mode="after")
    def _has_a_criterion(self) -> Self:
        if self.test_id is None and self.text is None and self.desc is None and self.bounds is None:
            raise ValueError("a selector needs at least one of test_id, text, desc or bounds")
        return self


def find_nodes(root: UiNode, selector: Selector, adapter: AppAdapter) -> list[UiNode]:
    """Return every node under `root`, in document order, that satisfies `selector`."""
    found: list[UiNode] = []
    pending = [root]
    while pending:
        node = pending.pop()
        if _matches(node, selector, adapter):
            found.append(node)
        pending.extend(reversed(node.children))
    return found


def resolve_node(root: UiNode, selector: Selector, adapter: AppAdapter) -> UiNode:
    """Return the single node matching `selector`.

    Raises:
        SelectorNotFoundError: Nothing matches.
        AmbiguousSelectorError: Several nodes match.
    """
    found = find_nodes(root, selector, adapter)
    description = selector.model_dump_json(exclude_none=True)
    if not found:
        raise SelectorNotFoundError(
            f"no element matches {description}; re-read the hierarchy, the screen may have changed"
        )
    if len(found) > 1:
        boxes = ", ".join(
            f"[{n.bounds.left},{n.bounds.top}][{n.bounds.right},{n.bounds.bottom}]"
            for n in found[:_MAX_REPORTED_MATCHES]
        )
        raise AmbiguousSelectorError(
            f"{len(found)} elements match {description} (first at {boxes}); add test_id, desc or "
            "bounds to select one",
            {"matches": len(found)},
        )
    return found[0]


def _matches(node: UiNode, selector: Selector, adapter: AppAdapter) -> bool:
    return (
        (selector.test_id is None or adapter.test_id_of(node) == selector.test_id)
        and (selector.text is None or node.text == selector.text)
        and (selector.desc is None or node.content_desc == selector.desc)
        and (selector.bounds is None or node.bounds == selector.bounds)
    )
