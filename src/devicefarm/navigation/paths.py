"""The saved-path document: one step list, shared by the YAML file and `nav_paths.steps_json`.

A saved path is untrusted data that arrives from a repo file or a database row, so every
field is bounded here rather than at the point of use: a document that parses can only
describe operations the `ui.*` tools already allow.

The file is YAML and the column is JSON; both hold the same document, and `json` is a subset
of `yaml`, so one model and one serializer serve both. `version` exists so a later step kind
can be added without a migration: `steps_json` rows record the version they were written as.
"""

from __future__ import annotations

import json
from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError, field_validator

from devicefarm.automation.selectors import Selector
from devicefarm.automation.service import MAX_SWIPE_MS, MAX_TEXT_CHARS, MIN_SWIPE_MS, Point
from devicefarm.contracts.models import PackageId

SAVED_PATH_VERSION: Final = 1
MAX_SAVED_STEPS: Final = 50
MAX_STEP_TEXT_CHARS: Final = MAX_TEXT_CHARS
MAX_ROUTE_CHARS: Final = 200
MAX_WAIT_ATTEMPTS: Final = 10
# Bounds a `steps_json` body before the JSON parser allocates anything for it.
MAX_STEPS_JSON_CHARS: Final = 100_000

# ASCII slug, so a path name can become a file name without escaping and never contains a
# separator, a dot or whitespace.
type SavedPathName = Annotated[
    str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$", description="lowercase slug")
]


class _Document(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class RouteStep(_Document):
    """Open a route through the app adapter's URI template."""

    kind: Literal["route"]
    route: str = Field(min_length=1, max_length=MAX_ROUTE_CHARS)


class TapStep(_Document):
    """Tap the one node a selector matches, or a screen point."""

    kind: Literal["tap"]
    target: Selector | Point


class EnterTextStep(_Document):
    """Type into the focused field; the same characters `ui.enter_text` accepts.

    Parsing enforces what `UiAutomation` enforces, so a document that parses cannot fail
    only at replay time on characters the input tool refuses.
    """

    kind: Literal["enter_text"]
    text: str = Field(max_length=MAX_STEP_TEXT_CHARS)

    @field_validator("text")
    @classmethod
    def _typeable(cls, text: str) -> str:
        """Refuse what `UiAutomation` refuses, at parse time."""
        if text.startswith("-"):
            raise ValueError(
                "text starts with '-', which the phone's input tool may read as an option"
            )
        if any(ord(char) not in range(0x20, 0x7F) for char in text):
            raise ValueError("text has characters other than printable ASCII")
        if "%" in text:
            raise ValueError("text contains '%', which `input text` treats specially")
        return text


class SwipeStep(_Document):
    """Swipe between two screen points."""

    kind: Literal["swipe"]
    start: Point
    end: Point
    duration_ms: int = Field(ge=MIN_SWIPE_MS, le=MAX_SWIPE_MS)


class BackStep(_Document):
    """Press BACK."""

    kind: Literal["back"]


class WaitStep(_Document):
    """Read the screen until `target` matches, bounded by `max_attempts`."""

    kind: Literal["wait"]
    target: Selector
    max_attempts: int = Field(default=1, ge=1, le=MAX_WAIT_ATTEMPTS)


type SavedStep = RouteStep | TapStep | EnterTextStep | SwipeStep | BackStep | WaitStep


class SavedPath(_Document):
    """A named, package-scoped exploration that `run_path` replays step by step."""

    version: Literal[1] = 1
    name: SavedPathName
    package_id: PackageId
    steps: tuple[SavedStep, ...] = Field(min_length=1, max_length=MAX_SAVED_STEPS)


_STEP_LIST: Final[TypeAdapter[tuple[SavedStep, ...]]] = TypeAdapter(
    Annotated[tuple[SavedStep, ...], Field(min_length=1, max_length=MAX_SAVED_STEPS)]
)


class StoredStepsTooLargeError(ValueError):
    """A `steps_json` body is over `MAX_STEPS_JSON_CHARS`; raised before parsing it."""


def dump_steps(steps: tuple[SavedStep, ...]) -> str:
    """Serialize steps for `nav_paths.steps_json`, tagged with the document version."""
    return json.dumps(
        {"version": SAVED_PATH_VERSION, "steps": [step.model_dump(mode="json") for step in steps]},
        separators=(",", ":"),
        sort_keys=True,
    )


def load_steps(raw: str, name: str, package_id: PackageId) -> SavedPath:
    """Parse a `steps_json` body back into a `SavedPath`.

    The row's name and package come from the table, not the body, so a stored document
    cannot claim to belong to another app.

    Raises:
        StoredStepsTooLargeError: `raw` is over `MAX_STEPS_JSON_CHARS`.
        ValidationError: The body is not a step list from this document version.
    """
    if len(raw) > MAX_STEPS_JSON_CHARS:
        raise StoredStepsTooLargeError(
            f"saved path {name!r} has {len(raw)} characters of steps, over the "
            f"{MAX_STEPS_JSON_CHARS} limit; save it again with fewer steps"
        )
    try:
        body = json.loads(raw)
    except json.JSONDecodeError as err:
        raise ValidationError.from_exception_data(
            f"saved path {name!r}",
            [
                {
                    "type": "json_invalid",
                    "loc": (),
                    "input": raw[:80],
                    "ctx": {"error": err.msg},
                }
            ],
        ) from err
    if not isinstance(body, dict) or body.get("version") != SAVED_PATH_VERSION:
        raise ValidationError.from_exception_data(
            f"saved path {name!r}",
            [
                {
                    "type": "literal_error",
                    "loc": ("version",),
                    "input": body.get("version") if isinstance(body, dict) else None,
                    "ctx": {"expected": str(SAVED_PATH_VERSION)},
                }
            ],
        )
    return SavedPath(
        name=name, package_id=package_id, steps=_STEP_LIST.validate_python(body.get("steps"))
    )
