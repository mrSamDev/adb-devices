"""The saved-path document is untrusted input from a repo file; every bound is tested."""

from __future__ import annotations

import json

import pytest
from pydantic import ValidationError

from devicefarm.automation.selectors import Selector
from devicefarm.automation.service import Point
from devicefarm.navigation.paths import (
    MAX_SAVED_STEPS,
    MAX_STEP_TEXT_CHARS,
    BackStep,
    EnterTextStep,
    RouteStep,
    SavedPath,
    SwipeStep,
    TapStep,
    WaitStep,
    dump_steps,
    load_steps,
)

PACKAGE = "org.example.dfsample"
MINIMAL = {"version": 1, "name": "login", "package_id": PACKAGE, "steps": [{"kind": "back"}]}


def test_a_minimal_document_round_trips_through_the_steps_json_column() -> None:
    path = SavedPath.model_validate(MINIMAL)
    restored = load_steps(dump_steps(path.steps), name="login", package_id=PACKAGE)
    assert restored.steps == path.steps


def test_every_step_kind_round_trips() -> None:
    steps = (
        RouteStep(kind="route", route="login"),
        TapStep(kind="tap", target=Selector(test_id="login_button")),
        TapStep(kind="tap", target=Point(x=120, y=240)),
        EnterTextStep(kind="enter_text", text="agent@example.test"),
        SwipeStep(kind="swipe", start=Point(x=0, y=0), end=Point(x=10, y=900), duration_ms=300),
        BackStep(kind="back"),
        WaitStep(kind="wait", target=Selector(text="Welcome back"), max_attempts=3),
    )
    restored = load_steps(
        dump_steps(SavedPath(name="all", package_id=PACKAGE, steps=steps).steps),
        name="all",
        package_id=PACKAGE,
    )
    assert restored.steps == steps


@pytest.mark.parametrize("name", ["", "Login", "with/slash", "../escape", "a" * 65, "-lead"])
def test_a_name_that_is_not_a_slug_is_refused(name: str) -> None:
    with pytest.raises(ValidationError):
        SavedPath.model_validate({**MINIMAL, "name": name})


def test_the_document_version_is_pinned() -> None:
    with pytest.raises(ValidationError):
        SavedPath.model_validate({**MINIMAL, "version": 2})


def test_an_empty_step_list_is_refused() -> None:
    with pytest.raises(ValidationError):
        SavedPath.model_validate({**MINIMAL, "steps": []})


def test_more_steps_than_the_bound_is_refused() -> None:
    steps = [{"kind": "back"} for _ in range(MAX_SAVED_STEPS + 1)]
    with pytest.raises(ValidationError):
        SavedPath.model_validate({**MINIMAL, "steps": steps})


def test_step_text_longer_than_the_bound_is_refused() -> None:
    with pytest.raises(ValidationError):
        EnterTextStep(kind="enter_text", text="a" * (MAX_STEP_TEXT_CHARS + 1))


def test_an_unknown_step_kind_is_refused() -> None:
    with pytest.raises(ValidationError):
        SavedPath.model_validate({**MINIMAL, "steps": [{"kind": "shell", "argv": ["rm", "-rf"]}]})


def test_an_unknown_field_in_a_step_is_refused() -> None:
    with pytest.raises(ValidationError):
        SavedPath.model_validate({**MINIMAL, "steps": [{"kind": "route", "route": "a", "x": 1}]})


def test_a_wait_needs_at_least_one_attempt() -> None:
    with pytest.raises(ValidationError):
        WaitStep(kind="wait", target=Selector(text="x"), max_attempts=0)


def test_a_swipe_duration_outside_the_ui_bounds_is_refused() -> None:
    with pytest.raises(ValidationError):
        SwipeStep(kind="swipe", start=Point(x=0, y=0), end=Point(x=1, y=1), duration_ms=20_000)


@pytest.mark.parametrize("raw", ["not json", "{}", '{"steps": [1]}', ""])
def test_stored_steps_that_are_not_a_step_list_are_refused(raw: str) -> None:
    with pytest.raises(ValidationError):
        load_steps(raw, name="login", package_id=PACKAGE)


def test_stored_steps_with_an_oversized_body_are_refused_before_parsing() -> None:
    raw = json.dumps([{"kind": "back"}] * 1_000_000)
    with pytest.raises(ValueError, match="characters"):
        load_steps(raw, name="login", package_id=PACKAGE)
