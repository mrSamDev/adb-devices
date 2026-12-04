"""Manually advanced Clock so tests drive expiry without sleeping."""

from __future__ import annotations

from datetime import datetime, timedelta


class FakeClock:
    """Clock that only moves when `advance` is called."""

    def __init__(self, start: datetime) -> None:
        if start.utcoffset() != timedelta(0):
            raise ValueError(f"FakeClock needs a UTC start time, got {start!r}")
        self._now = start

    def now(self) -> datetime:
        return self._now

    def advance(self, delta: timedelta) -> None:
        if delta < timedelta(0):
            raise ValueError(f"time cannot go backwards: {delta}")
        self._now += delta
