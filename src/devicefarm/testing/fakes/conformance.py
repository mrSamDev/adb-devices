"""Never called. Exists so `mypy src` fails when a fake drifts from its protocol."""

from __future__ import annotations

from devicefarm.contracts.protocols import (
    AdbClient,
    AppAdapter,
    ArtifactStore,
    BuildProvider,
    Clock,
    Inspector,
)
from devicefarm.testing.fakes import (
    FakeAdbClient,
    FakeAppAdapter,
    FakeArtifactStore,
    FakeBuildProvider,
    FakeClock,
    FakeInspector,
)


def _fakes_satisfy_protocols(
    *,
    adb: FakeAdbClient,
    adapter: FakeAppAdapter,
    store: FakeArtifactStore,
    build: FakeBuildProvider,
    clock: FakeClock,
    inspector: FakeInspector,
) -> tuple[AdbClient, AppAdapter, ArtifactStore, BuildProvider, Clock, Inspector]:
    return adb, adapter, store, build, clock, inspector
