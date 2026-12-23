"""The production `Clock`: the one place the farm reads the wall clock."""

from __future__ import annotations

from datetime import UTC, datetime


class SystemClock:
    """Satisfies `contracts.protocols.Clock` with the host's UTC time."""

    def now(self) -> datetime:
        """Return the current timezone-aware UTC time."""
        return datetime.now(UTC)  # noqa: TID251  # the production Clock is the one reader
