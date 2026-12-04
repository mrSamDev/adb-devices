"""Pure capability filtering and scoring; the service feeds it probe results."""

from __future__ import annotations

from datetime import timedelta
from fnmatch import fnmatchcase
from typing import Final

from pydantic import BaseModel, ConfigDict, PositiveInt

from devicefarm.contracts.models import BatteryStatus, Device, DisplaySize
from devicefarm.contracts.states import DeviceHealth

HEALTH_SCORE: Final = {
    DeviceHealth.HEALTHY: 1.0,
    DeviceHealth.DEGRADED: 0.5,
    DeviceHealth.UNHEALTHY: 0.0,
}
WEIGHT_HEALTH: Final = 0.5
WEIGHT_BATTERY: Final = 0.3
WEIGHT_IDLE: Final = 0.2
# Idle time beyond this earns no extra credit, so one long-forgotten phone cannot
# outrank a healthier one forever.
IDLE_CAP: Final = timedelta(hours=1)


class DeviceCriteria(BaseModel):
    """Capability filter for automatic selection; unset fields match anything."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    model_glob: str | None = None
    min_api_level: PositiveInt | None = None
    max_api_level: PositiveInt | None = None
    abi: str | None = None
    min_width: PositiveInt | None = None
    min_height: PositiveInt | None = None

    @property
    def needs_display(self) -> bool:
        """Whether matching requires probing the phone's display."""
        return self.min_width is not None or self.min_height is not None


def _display_ok(criteria: DeviceCriteria, display: DisplaySize | None) -> bool:
    if not criteria.needs_display:
        return True
    if display is None:
        return False
    return display.width >= (criteria.min_width or 0) and display.height >= (
        criteria.min_height or 0
    )


def matches(criteria: DeviceCriteria, device: Device, display: DisplaySize | None) -> bool:
    """Whether `device` satisfies `criteria`.

    `display` must be given when `criteria.needs_display`; a device whose display is
    unknown cannot satisfy a resolution requirement.
    """
    if criteria.model_glob is not None and not fnmatchcase(device.model, criteria.model_glob):
        return False
    if criteria.min_api_level is not None and device.api_level < criteria.min_api_level:
        return False
    if criteria.max_api_level is not None and device.api_level > criteria.max_api_level:
        return False
    if criteria.abi is not None and device.abi != criteria.abi:
        return False
    return _display_ok(criteria, display)


def score(health: DeviceHealth, battery: BatteryStatus, idle: timedelta) -> float:
    """Higher is better: healthy, charged, long-idle devices first."""
    idle_fraction = min(idle, IDLE_CAP) / IDLE_CAP
    return (
        WEIGHT_HEALTH * HEALTH_SCORE[health]
        + WEIGHT_BATTERY * battery.level_percent / 100
        + WEIGHT_IDLE * idle_fraction
    )
