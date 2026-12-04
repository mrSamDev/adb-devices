"""Crash and ANR detection over logcat text, per framework.

Detection is a pure function of the text so it is tested on recorded logs. Patterns
match the logcat tag and level, not free text, because log content is untrusted: a
debug line that says "Error:" must not fail a run.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from devicefarm.contracts.states import Framework
from devicefarm.diagnostics.redaction import redact


class CrashKind(StrEnum):
    """Whether the marker is a process crash or an application-not-responding report."""

    CRASH = "crash"
    ANR = "anr"


@dataclass(frozen=True, slots=True)
class CrashEvent:
    """One crash or ANR marker; `line_number` is 1-based within the scanned text."""

    kind: CrashKind
    line_number: int
    line: str


# Applies to every framework: managed runtimes still die through the Android runtime
# or a native signal.
_COMMON: Final = (
    (CrashKind.CRASH, re.compile(r"\bE AndroidRuntime\s*: FATAL EXCEPTION")),
    (CrashKind.CRASH, re.compile(r"\bF libc\s*: Fatal signal \d+ \(SIG")),
    (CrashKind.ANR, re.compile(r"\bE ActivityManager\s*: ANR in ")),
)

_BY_FRAMEWORK: Final[dict[Framework, tuple[tuple[CrashKind, re.Pattern[str]], ...]]] = {
    Framework.REACT_NATIVE: (
        (
            CrashKind.CRASH,
            re.compile(r"\bE ReactNativeJS\s*: (?:Error:|TypeError:|ReferenceError:|Invariant)"),
        ),
    ),
    Framework.MAUI: (
        (CrashKind.CRASH, re.compile(r"\bE mono-rt\s*: Unhandled Exception")),
        (CrashKind.CRASH, re.compile(r"\b[EF] DOTNET\s*: Unhandled managed exception")),
    ),
    Framework.FLUTTER: (
        (CrashKind.CRASH, re.compile(r"\bE flutter\s*: \[ERROR:.*\] Unhandled Exception")),
    ),
}


def detect_crashes(text: str, framework: Framework) -> list[CrashEvent]:
    """Return crash and ANR markers in `text`, in log order.

    Only markers (not stack lines) match, so one crash yields one event.
    """
    patterns = _COMMON + _BY_FRAMEWORK.get(framework, ())
    events: list[CrashEvent] = []
    for number, line in enumerate(text.splitlines(), start=1):
        for kind, pattern in patterns:
            if pattern.search(line):
                events.append(CrashEvent(kind, number, redact(line)))
                break
    return events
