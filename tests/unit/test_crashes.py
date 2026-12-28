from __future__ import annotations

from pathlib import Path

import pytest

from devicefarm.contracts.states import Framework
from devicefarm.diagnostics.crashes import MAX_EVENT_LINE_CHARS, CrashKind, detect_crashes

pytestmark = pytest.mark.unit

FIXTURES = Path(__file__).parents[1] / "fixtures" / "diagnostics"


def _read(name: str) -> str:
    return (FIXTURES / name).read_text()


@pytest.mark.parametrize(
    ("fixture", "framework", "line_number"),
    [
        ("crash_native.txt", Framework.ANDROID_NATIVE, 2),
        ("crash_react_native.txt", Framework.REACT_NATIVE, 2),
        ("crash_dotnet.txt", Framework.MAUI, 2),
        ("crash_flutter.txt", Framework.FLUTTER, 2),
    ],
)
def test_framework_crash_is_detected_at_its_first_marker(
    fixture: str, framework: Framework, line_number: int
) -> None:
    events = detect_crashes(_read(fixture), framework)
    assert events[0].kind is CrashKind.CRASH
    assert events[0].line_number == line_number


def test_native_crash_counts_once_despite_stack_lines() -> None:
    assert len(detect_crashes(_read("crash_native.txt"), Framework.ANDROID_NATIVE)) == 1


def test_anr_is_detected_for_every_framework() -> None:
    for framework in Framework:
        events = detect_crashes(_read("anr.txt"), framework)
        assert [e.kind for e in events] == [CrashKind.ANR]


def test_native_crash_is_detected_under_any_framework() -> None:
    events = detect_crashes(_read("crash_native.txt"), Framework.FLUTTER)
    assert [e.kind for e in events] == [CrashKind.CRASH]


def test_other_framework_patterns_do_not_fire() -> None:
    assert detect_crashes(_read("crash_flutter.txt"), Framework.REACT_NATIVE) == []


@pytest.mark.parametrize("framework", list(Framework))
def test_clean_log_has_no_events(framework: Framework) -> None:
    assert detect_crashes(_read("clean.txt"), framework) == []


def test_empty_log_has_no_events() -> None:
    assert detect_crashes("", Framework.MAUI) == []


def test_event_line_is_redacted() -> None:
    text = "12-04 10:15:03.871  4120  4120 E AndroidRuntime: FATAL EXCEPTION: a@b.example"
    (event,) = detect_crashes(text, Framework.ANDROID_NATIVE)
    assert "a@b.example" not in event.line


def test_marker_text_inside_a_debug_message_is_not_a_crash() -> None:
    line = "12-04 10:15:03.000  4120  4120 D MyTag: E AndroidRuntime: FATAL EXCEPTION: main"
    assert detect_crashes(line, Framework.ANDROID_NATIVE) == []


def test_marker_with_the_wrong_level_is_not_a_crash() -> None:
    line = "12-04 10:15:03.000  4120  4120 I AndroidRuntime: FATAL EXCEPTION: main"
    assert detect_crashes(line, Framework.ANDROID_NATIVE) == []


def test_dotnet_fatal_marker_is_case_insensitive_with_real_mono_format() -> None:
    line = "12-04 10:15:03.200  4120  4120 E mono-rt : [ERROR] fatal unhandled exception: X"
    assert len(detect_crashes(line, Framework.MAUI)) == 1


def test_non_fatal_react_native_console_error_is_not_a_crash() -> None:
    line = "12-04 10:15:02.900  4120  4188 E ReactNativeJS: Error: not fatal"
    assert detect_crashes(line, Framework.REACT_NATIVE) == []


def test_event_line_length_is_capped() -> None:
    line = "12-04 10:15:03.871  4120  4120 E AndroidRuntime: FATAL EXCEPTION: " + "x" * 10_000
    (event,) = detect_crashes(line, Framework.ANDROID_NATIVE)
    assert len(event.line) <= MAX_EVENT_LINE_CHARS


# Synthetic lines: the real Objective-C exception text has not been recorded.
_IOS_FATAL = "*** Terminating app due to uncaught exception 'NSRangeException'"


@pytest.mark.parametrize("level", ["I", "E", "F"])
def test_ios_uncaught_exception_is_a_crash(level: str) -> None:
    line = f"12-28 13:03:36.717 100 200 {level} CoreFoundation: {_IOS_FATAL}"
    events = detect_crashes(line, Framework.IOS_SIMULATOR)
    assert [e.kind for e in events] == [CrashKind.CRASH]


@pytest.mark.parametrize(
    ("record", "framework"),
    [
        (f"D CoreFoundation: {_IOS_FATAL}", Framework.IOS_SIMULATOR),
        (f"E MyApp: {_IOS_FATAL}", Framework.IOS_SIMULATOR),
        (f"E CoreFoundation: saw {_IOS_FATAL}", Framework.IOS_SIMULATOR),
        (f"E CoreFoundation: {_IOS_FATAL}", Framework.ANDROID_NATIVE),
    ],
)
def test_ios_crash_rule_needs_its_level_tag_start_and_framework(
    record: str, framework: Framework
) -> None:
    assert detect_crashes(f"12-28 13:03:36.717 100 200 {record}", framework) == []
