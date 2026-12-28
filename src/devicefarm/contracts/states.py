"""State enums. Values are persisted in SQLite CHECK constraints; keep them in sync."""

from __future__ import annotations

from enum import StrEnum


class DeviceStatus(StrEnum):
    """Whether a device can be leased."""

    AVAILABLE = "available"
    LEASED = "leased"
    OFFLINE = "offline"
    UNAUTHORIZED = "unauthorized"
    MAINTENANCE = "maintenance"


class DeviceHealth(StrEnum):
    """Probe result, kept apart from status so a leased phone can still degrade."""

    HEALTHY = "healthy"
    DEGRADED = "degraded"
    UNHEALTHY = "unhealthy"


class SessionState(StrEnum):
    """Lifecycle of a lease."""

    ACTIVE = "active"
    RELEASED = "released"
    EXPIRED = "expired"


class JobState(StrEnum):
    """Lifecycle of an async build or scenario job."""

    QUEUED = "queued"
    RUNNING = "running"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    CANCELLED = "cancelled"
    TIMED_OUT = "timed_out"


class AdbConnectionState(StrEnum):
    """Connection state column of `adb devices -l`.

    Only the states the farm acts on; a parser meeting any other value must raise
    rather than map it to one of these.
    """

    DEVICE = "device"
    OFFLINE = "offline"
    UNAUTHORIZED = "unauthorized"


class Framework(StrEnum):
    """App framework named in `devicefarm.yaml`; selects BuildProvider and AppAdapter."""

    MAUI = "maui"
    ANDROID_NATIVE = "android-native"
    REACT_NATIVE = "react-native"
    FLUTTER = "flutter"
    PREBUILT = "prebuilt"
    IOS_SIMULATOR = "ios-simulator"


class ArtifactKind(StrEnum):
    """What an artifact holds; drives retention and media type."""

    SCREENSHOT = "screenshot"
    HIERARCHY = "hierarchy"
    LOGCAT = "logcat"
    BUILD_LOG = "build_log"
    APK = "apk"
