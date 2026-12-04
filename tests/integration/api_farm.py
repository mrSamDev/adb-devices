"""Fixtures that run the REST API over a migrated database and fake backends."""

from __future__ import annotations

import itertools
import os
from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import aiosqlite
import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr

from devicefarm.api.app import ApiServices, create_api
from devicefarm.api.audit import AuditLog
from devicefarm.build.store import BuildStore
from devicefarm.contracts.ids import BuildId, JobId, SessionId
from devicefarm.contracts.protocols import BuildProvider
from devicefarm.contracts.states import Framework
from devicefarm.db.connection import migrate, open_database
from devicefarm.discovery.registry import DeviceRegistry
from devicefarm.jobs.runner import JobRunner, RunnerSettings
from devicefarm.jobs.store import JobStore
from devicefarm.scheduling.service import LeaseService, SchedulerSettings
from devicefarm.security.auth import BearerAuthenticator
from devicefarm.testing.fakes import FakeAdbClient, FakeArtifactStore, FakeBuildProvider, FakeClock
from tests.conftest import SERIALS

ALICE = "alice-" + "a" * 40
BOB = "bob-" + "b" * 40
SHA = "d" * 40
APK = b"PK-api-test"


class Farm:
    """A running API over a real migrated database and fake adb, build and artifact backends."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        runner: JobRunner,
        db_path: Path,
        artifacts: FakeArtifactStore,
        app: FastAPI,
    ) -> None:
        self.client = client
        self.runner = runner
        self.db_path = db_path
        self.artifacts = artifacts
        self.app = app

    def as_(self, token: str) -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    async def execute(self, sql: str) -> None:
        async with aiosqlite.connect(self.db_path) as conn:
            await conn.execute(sql)
            await conn.commit()

    async def rows(self, sql: str) -> list[tuple[object, ...]]:
        async with aiosqlite.connect(self.db_path) as conn, conn.execute(sql) as cursor:
            return [tuple(r) for r in await cursor.fetchall()]


async def _seed_devices(conn: aiosqlite.Connection) -> None:
    for key, (model, api) in {"pixel_7": ("Pixel 7", 34), "galaxy_a35": ("SM-A356B", 35)}.items():
        await conn.execute(
            "INSERT INTO devices (id, hardware_serial, adb_serial, model, manufacturer, "
            "api_level, abi, status, health, last_seen_at) VALUES (?, ?, ?, ?, 'Acme', ?, "
            "'arm64-v8a', 'available', 'healthy', '2026-12-04T09:00:00+00:00')",
            (f"dev-{key}", f"hw-{key}", SERIALS[key], model, api),
        )
    await conn.commit()


@pytest.fixture
def build_provider(request: pytest.FixtureRequest) -> BuildProvider:
    """Override per test with `indirect` parametrization."""
    if hasattr(request, "param"):
        provider: BuildProvider = request.param
        return provider
    return FakeBuildProvider(Framework.PREBUILT, "org.example.app", APK, {"aapt2": "9"})


@pytest.fixture
async def farm(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient, build_provider: BuildProvider
) -> AsyncIterator[Farm]:
    db_path = tmp_path / "farm.db"
    connections = [await open_database(db_path) for _ in range(4)]
    lease_conn, job_conn, audit_conn, read_conn = connections
    await migrate(lease_conn)
    await _seed_devices(lease_conn)
    for name in ("outputs", "store"):
        (tmp_path / name).mkdir(mode=0o700)
    session_counter = itertools.count(1)
    job_counter = itertools.count(1)
    build_counter = itertools.count(1)
    jobs = JobStore(job_conn, clock)
    runner = JobRunner(
        jobs,
        BuildStore(tmp_path / "store" / "builds", os.geteuid()),
        {Framework.PREBUILT: build_provider},
        RunnerSettings(
            workers=1,
            max_queued=3,
            max_active_per_caller=3,
            known_callers=frozenset({"alice", "bob"}),
            output_root=tmp_path / "outputs",
            new_job_id=lambda: JobId(f"job-{next(job_counter)}"),
            new_build_id=lambda: BuildId(f"build-{next(build_counter)}"),
        ),
    )
    artifacts = FakeArtifactStore(clock)
    services = ApiServices(
        authenticator=BearerAuthenticator({"alice": SecretStr(ALICE), "bob": SecretStr(BOB)}),
        leases=LeaseService(
            lease_conn,
            fake_adb,
            clock,
            lambda: SessionId(f"sess-{next(session_counter)}"),
            SchedulerSettings(timedelta(minutes=15)),
        ),
        registry=DeviceRegistry(lease_conn, clock),
        runner=runner,
        jobs=jobs,
        artifacts=artifacts,
        audit=AuditLog(audit_conn, clock),
        sessions_conn=read_conn,
        adb=fake_adb,
    )
    app = create_api(services)
    transport = httpx.ASGITransport(app=app)
    async with (
        httpx.AsyncClient(transport=transport, base_url="http://farm") as client,
        runner.running(),
    ):
        yield Farm(client, runner, db_path, artifacts, app)
    for connection in connections:
        await connection.close()
