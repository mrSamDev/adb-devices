"""Crash and ANR detection over logcat text, per framework.

Detection is a pure function of the text so it is tested on recorded logs. Rules
match the logcat level, tag and message start, not free text, because log content is untrusted: a
debug line that says "Error:" must not fail a run.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Final

from devicefarm.contracts.states import Framework
from devicefarm.diagnostics.logcat import THREADTIME
from devicefarm.diagnostics.redaction import redact

MAX_EVENT_LINE_CHARS: Final = 512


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


@dataclass(frozen=True, slots=True)
class _Rule:
    kind: CrashKind
    levels: str
    tag: str
    message: re.Pattern[str]


def _rule(kind: CrashKind, levels: str, tag: str, message: str, flags: int = 0) -> _Rule:
    return _Rule(kind, levels, tag, re.compile(message, flags))


# Applies to every framework: managed runtimes still die through the Android runtime
# or a native signal.
_COMMON: Final = (
    _rule(CrashKind.CRASH, "E", "AndroidRuntime", r"FATAL EXCEPTION"),
    _rule(CrashKind.CRASH, "F", "libc", r"Fatal signal \d+ \(SIG"),
    _rule(CrashKind.ANR, "E", "ActivityManager", r"ANR in "),
)

# .NET/React Native/flutter markers are unverified against real devices (needs hardware).
_BY_FRAMEWORK: Final[dict[Framework, tuple[_Rule, ...]]] = {
    Framework.REACT_NATIVE: (
        _rule(CrashKind.CRASH, "E", "ReactNativeJS", r"Unhandled JS Exception"),
    ),
    Framework.MAUI: (
        _rule(
            CrashKind.CRASH,
            "EF",
            "mono-rt",
            r"(?:\[ERROR\] )?(?:FATAL )?UNHANDLED EXCEPTION",
            re.IGNORECASE,
        ),
        _rule(CrashKind.CRASH, "EF", "DOTNET", r"Unhandled managed exception", re.IGNORECASE),
    ),
    Framework.FLUTTER: (
        _rule(CrashKind.CRASH, "E", "flutter", r"\[ERROR:[^\]\n]{0,200}\] Unhandled Exception"),
    ),
    # Unverified (needs hardware): the level is unknown, so any non-debug one counts.
    Framework.IOS_SIMULATOR: (
        _rule(
            CrashKind.CRASH,
            "IEF",
            "CoreFoundation",
            r"\*\*\* Terminating app due to uncaught exception",
        ),
    ),
}


def detect_crashes(text: str, framework: Framework) -> list[CrashEvent]:
    """Return crash and ANR markers in `text`, in log order.

    Only markers (not stack lines) match, so one crash yields one event.
    """
    rules = _COMMON + _BY_FRAMEWORK.get(framework, ())
    events: list[CrashEvent] = []
    for number, line in enumerate(text.splitlines(), start=1):
        parsed = THREADTIME.match(line)
        if parsed is None:
            continue
        for rule in rules:
            if (
                parsed["level"] in rule.levels
                and parsed["tag"] == rule.tag
                and rule.message.match(parsed["message"])
            ):
                events.append(CrashEvent(rule.kind, number, redact(line)[:MAX_EVENT_LINE_CHARS]))
                break
    return events
