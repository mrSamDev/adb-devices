"""Distinct ID types so a session ID cannot be passed where a device ID is expected."""

from __future__ import annotations

from typing import NewType

DeviceId = NewType("DeviceId", str)
SessionId = NewType("SessionId", str)
BuildId = NewType("BuildId", str)
JobId = NewType("JobId", str)
ArtifactId = NewType("ArtifactId", str)

# The transport address adb uses (USB serial or ip:port). It changes when a wireless
# phone reconnects, unlike DeviceId, which is keyed on ro.serialno.
AdbSerial = NewType("AdbSerial", str)
