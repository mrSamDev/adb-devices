"""Application factory: the authenticated REST API plus the lifespan that runs it."""

from __future__ import annotations

import os
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, PositiveInt, SecretStr
from starlette.routing import Mount

from devicefarm.api.app import ApiServices, create_api
from devicefarm.api.audit import AuditLog
from devicefarm.artifacts.store import SqliteArtifactStore
from devicefarm.build.store import BuildStore
from devicefarm.contracts.ids import BuildId, JobId, SessionId
from devicefarm.db.connection import migrate, open_database
from devicefarm.discovery.registry import DeviceRegistry
from devicefarm.jobs.runner import JobRunner, RunnerSettings
from devicefarm.jobs.store import JobStore
from devicefarm.scheduling.service import LeaseService, SchedulerSettings
from devicefarm.security.auth import BearerAuthenticator

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping

    import aiosqlite

    from devicefarm.contracts.protocols import AdbClient, BuildProvider, Clock
    from devicefarm.contracts.states import Framework

_DATABASE_FILE = "devicefarm.db"


class ServerConfig(BaseModel):
    """Operator configuration of one farm process.

    `tokens` maps caller name to bearer token and has no default: a farm without tokens
    refuses to start. The same mapping decides which job owners still exist after a
    restart. `data_dir` holds the database, artifacts, published builds and build output,
    and must be private to the farm's user and outside any git worktree.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    tokens: dict[str, SecretStr]
    data_dir: Path
    workers: PositiveInt = 1
    max_queued: PositiveInt = 8
    max_active_per_caller: PositiveInt = 4
    lease_ttl_seconds: PositiveInt = 900


@dataclass(frozen=True, slots=True)
class _Backends:
    adb: AdbClient
    clock: Clock
    providers: Mapping[Framework, BuildProvider]


def create_app(
    config: ServerConfig,
    adb: AdbClient,
    clock: Clock,
    providers: Mapping[Framework, BuildProvider],
) -> FastAPI:
    """Build the app; the database, workers and API routes come up with its lifespan.

    Raises:
        ConfigInvalid: No tokens, or a caller name or token the authenticator rejects.
    """
    authenticator = BearerAuthenticator(config.tokens)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            services, runner = await _build_services(
                stack, config, authenticator, _Backends(adb, clock, providers)
            )
            await stack.enter_async_context(runner.running())
            app.state.services = services
            mount = Mount("/", app=create_api(services))
            app.router.routes.append(mount)
            # Registered after the runner and connections, so it runs before they close.
            stack.callback(_unmount, app, mount)
            yield

    # The API app mounted in the lifespan serves its own docs behind the token; docs routes
    # on this outer app would be reachable without one.
    return FastAPI(
        title="devicefarm", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )


def _unmount(app: FastAPI, mount: Mount) -> None:
    app.router.routes.remove(mount)
    del app.state.services


async def _build_services(
    stack: AsyncExitStack,
    config: ServerConfig,
    authenticator: BearerAuthenticator,
    backends: _Backends,
) -> tuple[ApiServices, JobRunner]:
    adb, clock, providers = backends.adb, backends.clock, backends.providers
    output_root = config.data_dir / "outputs"
    output_root.mkdir(mode=0o700, parents=True, exist_ok=True)
    lease_conn, job_conn, audit_conn, read_conn = [
        await _open(stack, config.data_dir / _DATABASE_FILE) for _ in range(4)
    ]
    await migrate(lease_conn)
    jobs = JobStore(job_conn, clock)
    runner = JobRunner(
        jobs,
        BuildStore(config.data_dir / "builds", os.geteuid()),
        providers,
        RunnerSettings(
            workers=config.workers,
            max_queued=config.max_queued,
            max_active_per_caller=config.max_active_per_caller,
            output_root=output_root,
            known_callers=frozenset(config.tokens),
            new_job_id=lambda: JobId(f"job-{uuid.uuid4().hex}"),
            new_build_id=lambda: BuildId(f"build-{uuid.uuid4().hex}"),
        ),
    )
    services = ApiServices(
        authenticator=authenticator,
        leases=LeaseService(
            lease_conn,
            adb,
            clock,
            lambda: SessionId(f"sess-{uuid.uuid4().hex}"),
            SchedulerSettings(timedelta(seconds=config.lease_ttl_seconds)),
        ),
        registry=DeviceRegistry(lease_conn, clock),
        runner=runner,
        jobs=jobs,
        artifacts=SqliteArtifactStore(
            read_conn, config.data_dir / "artifacts", clock, {}, lambda: f"art-{uuid.uuid4().hex}"
        ),
        audit=AuditLog(audit_conn, clock),
        sessions_conn=read_conn,
        adb=adb,
    )
    return services, runner


async def _open(stack: AsyncExitStack, path: Path) -> aiosqlite.Connection:
    conn = await open_database(path)
    stack.push_async_callback(conn.close)
    return conn
