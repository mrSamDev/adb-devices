from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from devicefarm.contracts.ids import AdbSerial, DeviceId
from devicefarm.contracts.models import BatteryStatus, Device, DisplaySize
from devicefarm.contracts.states import DeviceHealth, DeviceStatus
from devicefarm.scheduling.selection import DeviceCriteria, matches, score

pytestmark = pytest.mark.unit


def make_device(model: str = "Pixel 7", api_level: int = 34, abi: str = "arm64-v8a") -> Device:
    return Device(
        id=DeviceId("d1"),
        hardware_serial="hw1",
        adb_serial=AdbSerial("s1"),
        model=model,
        manufacturer="Acme",
        api_level=api_level,
        abi=abi,
        status=DeviceStatus.AVAILABLE,
        health=DeviceHealth.HEALTHY,
        last_seen_at=datetime(2026, 12, 4, tzinfo=UTC),
    )


def battery(level: int) -> BatteryStatus:
    return BatteryStatus(level_percent=level, charging=False)


@pytest.mark.parametrize(
    ("criteria", "expected"),
    [
        (DeviceCriteria(), True),
        (DeviceCriteria(model_glob="Pixel*"), True),
        (DeviceCriteria(model_glob="pixel*"), False),
        (DeviceCriteria(model_glob="Galaxy*"), False),
        (DeviceCriteria(min_api_level=34), True),
        (DeviceCriteria(min_api_level=35), False),
        (DeviceCriteria(max_api_level=34), True),
        (DeviceCriteria(max_api_level=33), False),
        (DeviceCriteria(abi="arm64-v8a"), True),
        (DeviceCriteria(abi="x86_64"), False),
        (DeviceCriteria(min_width=1080, min_height=2400), True),
        (DeviceCriteria(min_width=1440), False),
        (DeviceCriteria(min_height=2401), False),
    ],
)
def test_matches(criteria: DeviceCriteria, expected: bool) -> None:
    assert matches(criteria, make_device(), DisplaySize(width=1080, height=2400)) is expected


def test_resolution_requirement_fails_when_display_unknown() -> None:
    assert matches(DeviceCriteria(min_width=1), make_device(), None) is False


def test_score_orders_health_then_battery_then_idle() -> None:
    idle = timedelta(minutes=10)
    healthy = score(DeviceHealth.HEALTHY, battery(50), idle)
    assert healthy > score(DeviceHealth.DEGRADED, battery(100), idle)
    assert score(DeviceHealth.DEGRADED, battery(100), idle) > score(
        DeviceHealth.UNHEALTHY, battery(100), idle
    )
    assert healthy > score(DeviceHealth.HEALTHY, battery(40), idle)
    assert healthy > score(DeviceHealth.HEALTHY, battery(50), timedelta(minutes=5))


def test_idle_credit_is_capped() -> None:
    assert score(DeviceHealth.HEALTHY, battery(50), timedelta(hours=1)) == score(
        DeviceHealth.HEALTHY, battery(50), timedelta(days=30)
    )
