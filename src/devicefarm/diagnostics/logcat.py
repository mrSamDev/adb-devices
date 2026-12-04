"""Bounded, redacted logcat windows."""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from devicefarm.contracts.ids import AdbSerial
from devicefarm.contracts.protocols import AdbClient
from devicefarm.diagnostics.redaction import redact_lines

# threadtime format: "MM-DD HH:MM:SS.mmm PID TID L TAG: message"
THREADTIME: Final = re.compile(
    r"^\d\d-\d\d \d\d:\d\d:\d\d\.\d{3}[ \t]+\d+[ \t]+\d+[ \t]+(?P<level>[VDIWEFA])[ \t]+"
    r"(?P<tag>[^:\n]{1,64}?)[ \t]*:[ \t]?(?P<message>.*)$"
)


@dataclass(frozen=True, slots=True)
class LogcatWindow:
    """Redacted log text; `truncated` means older lines were dropped to fit the cap."""

    text: str
    truncated: bool


def window_logcat(text: str, tags: set[str] | None, max_bytes: int) -> LogcatWindow:
    """Filter `text` to `tags`, redact it, then keep the newest whole lines within `max_bytes`.

    Redaction runs before the cap so a secret split by truncation can never survive.
    Lines that are not threadtime records (buffer banners) are dropped when filtering.
    """
    if max_bytes <= 0:
        raise ValueError(f"max_bytes must be positive, got {max_bytes}")
    lines = text.splitlines()
    if tags is not None:
        lines = [line for line in lines if _tag_of(line) in tags]
    kept: list[str] = []
    used = 0
    for line in reversed(redact_lines(lines)):
        used += len(line.encode()) + 1
        if used > max_bytes:
            break
        kept.append(line)
    kept.reverse()
    return LogcatWindow("".join(f"{line}\n" for line in kept), truncated=len(kept) < len(lines))


def _tag_of(line: str) -> str | None:
    match = THREADTIME.match(line)
    return match.group("tag") if match else None


async def capture_logcat(
    adb: AdbClient, serial: AdbSerial, since: datetime | None, tags: set[str] | None, max_bytes: int
) -> LogcatWindow:
    """Read logcat and return the bounded, redacted window.

    Redaction runs in a thread so a large dump cannot stall the event loop.
    """
    text = await adb.logcat(serial, since)
    return await asyncio.to_thread(window_logcat, text, tags, max_bytes)
