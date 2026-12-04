"""One fake per protocol in `devicefarm.contracts.protocols`."""

from __future__ import annotations

from devicefarm.testing.fakes.adapter import FakeAppAdapter
from devicefarm.testing.fakes.adb import FakeAdbClient, FakePhone
from devicefarm.testing.fakes.artifacts import FakeArtifactStore
from devicefarm.testing.fakes.build import FakeBuildProvider
from devicefarm.testing.fakes.clock import FakeClock
from devicefarm.testing.fakes.inspector import FakeInspector

__all__ = [
    "FakeAdbClient",
    "FakeAppAdapter",
    "FakeArtifactStore",
    "FakeBuildProvider",
    "FakeClock",
    "FakeInspector",
    "FakePhone",
]
