from __future__ import annotations

from datetime import UTC

import pytest

from devicefarm.clock import SystemClock

pytestmark = pytest.mark.unit


def test_now_is_timezone_aware_utc_and_does_not_go_backwards() -> None:
    clock = SystemClock()
    first = clock.now()
    second = clock.now()

    assert first.tzinfo is UTC
    assert first <= second
