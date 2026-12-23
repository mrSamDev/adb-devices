"""Application factory: the authenticated REST API plus the lifespan that runs it."""

from __future__ import annotations

import asyncio
import os
import stat
import uuid
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Final

from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from starlette.routing import Mount

from devicefarm.api.app import ApiServices, create_api
from devicefarm.api.audit import AuditLog
from devicefarm.artifacts.store import SqliteArtifactStore, enclosing_worktree
from devicefarm.automation.display import DisplayGuard
from devicefarm.build.paths import require_private_root
from devicefarm.build.store import BuildStore
from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.contracts.ids import BuildId, JobId, SessionId
from devicefarm.db.connection import migrate, open_database
from devicefarm.discovery.registry import DeviceRegistry
from devicefarm.discovery.service import DiscoveryService
from devicefarm.jobs.runner import JobRunner, RunnerSettings
from devicefarm.jobs.store import JobStore
from devicefarm.mcp.cleanup import clear_app_state_hook, restore_display_hook
from devicefarm.mcp.services import DeviceLocks, PhoneRecords
from devicefarm.scheduling.service import LeaseService, SchedulerSettings
from devicefarm.security.auth import BearerAuthenticator

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, Mapping, Sequence
    from contextlib import AbstractAsyncContextManager

    import aiosqlite
    from starlette.routing import BaseRoute

    from devicefarm.contracts.protocols import AdbClient, BuildProvider, Clock
    from devicefarm.contracts.states import Framework

_DATABASE_FILE: Final = "devicefarm.db"


class ServerConfig(BaseModel):
    """Operator configuration of one farm process.

    `tokens` maps caller name to bearer token and has no default: a farm without tokens
    refuses to start. The same mapping decides which job owners still exist after a
    restart. `data_dir` holds the database, artifacts, published builds and build output,
    and must be private to the farm's user and outside any git worktree.

    The four numeric limits and their upper bounds are the architect's chosen defaults, not
    values from the plan; change them with the Integrator.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    tokens: dict[str, SecretStr]
    data_dir: Path
    workers: Annotated[int, Field(ge=1, le=64)] = 1
    max_queued: Annotated[int, Field(ge=1, le=10_000)] = 8
    max_active_per_caller: Annotated[int, Field(ge=1, le=1_000)] = 4
    lease_ttl_seconds: Annotated[int, Field(ge=1, le=86_400)] = 900
    discovery_interval_seconds: Annotated[float, Field(gt=0, le=3_600)] = 30.0
    # Shorter than the default TTL so a dead owner's phone is reclaimable within the
    # quarter-hour, not an hour after it died.
    sweep_interval_seconds: Annotated[float, Field(gt=0, le=3_600)] = 60.0


@dataclass(frozen=True, slots=True)
class Wiring:
    """What a farm process was given, with the token snapshot both consumers share."""

    adb: AdbClient
    clock: Clock
    providers: Mapping[Framework, BuildProvider]
    authenticator: BearerAuthenticator
    known_callers: frozenset[str]
    euid: int


@dataclass(frozen=True, slots=True)
class FarmCore:
    """The services every front end (REST, MCP) shares, built once per process.

    `records` and `locks` are the objects the lease cleanup hooks were built with; the MCP
    tools must be handed the same ones.
    """

    services: ApiServices
    runner: JobRunner
    discovery: DiscoveryService
    display: DisplayGuard
    records: PhoneRecords
    locks: DeviceLocks


type AppExtension = Callable[[FarmCore], AbstractAsyncContextManager[Sequence[BaseRoute]]]


def create_app(
    config: ServerConfig,
    adb: AdbClient,
    clock: Clock,
    providers: Mapping[Framework, BuildProvider],
    extension: AppExtension | None = None,
) -> FastAPI:
    """Build the app; the database, workers and API routes come up with its lifespan.

    `extension` runs once the core is built and the build workers run, and returns routes
    served beside the API on the same core. They are matched before the API, which answers
    every path, and they carry their own authentication. It stays open until shutdown.

    Raises:
        ConfigInvalid: No tokens, or a caller name or token the authenticator rejects.
    """
    tokens = dict(config.tokens)
    wiring = Wiring(
        adb,
        clock,
        providers,
        BearerAuthenticator(tokens),
        frozenset(tokens),
        os.geteuid(),
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with AsyncExitStack() as stack:
            core = await build_core(stack, config, wiring)
            services, runner, discovery = core.services, core.runner, core.discovery
            await stack.enter_async_context(runner.running())
            app.state.services = services
            extra = await stack.enter_async_context(extension(core)) if extension else ()
            mount = Mount("/", app=create_api(services))
            app.router.routes.extend([*extra, mount])
            # Registered after the runner and connections, so it runs before they close.
            stack.callback(_unmount, app, [*extra, mount])
            async with maintenance(config, services, discovery) as stop:
                yield
                stop.set()

    # The API app mounted in the lifespan serves its own docs behind the token; docs routes
    # on this outer app would be reachable without one.
    return FastAPI(
        title="devicefarm", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None
    )


def _unmount(app: FastAPI, routes: Sequence[BaseRoute]) -> None:
    for route in routes:
        app.router.routes.remove(route)
    del app.state.services


@asynccontextmanager
async def maintenance(
    config: ServerConfig, services: ApiServices, discovery: DiscoveryService
) -> AsyncIterator[asyncio.Event]:
    """Run the discovery and expiry-sweep loops for the duration of the block.

    Both are periodic background work the farm cannot do correctly by request alone:
    without discovery the registry only changes when a caller asks, and without the sweep a
    lease whose owner died is never reclaimed. `stop` is set on the way out so a loop
    waiting on its interval returns immediately instead of being cancelled mid-pass; the
    `TaskGroup` still cancels anything that overruns.
    """
    stop = asyncio.Event()
    async with asyncio.TaskGroup() as group:
        group.create_task(discovery.run(stop, config.discovery_interval_seconds), name="discovery")
        group.create_task(
            services.leases.sweep_until_stopped(stop, config.sweep_interval_seconds),
            name="expiry-sweep",
        )
        try:
            yield stop
        finally:
            stop.set()


async def build_core(stack: AsyncExitStack, config: ServerConfig, wiring: Wiring) -> FarmCore:
    """Open the database and build the services; connections close with `stack`."""
    adb, clock, providers = wiring.adb, wiring.clock, wiring.providers
    data_dir = prepare_data_dir(config.data_dir, wiring.euid)
    output_root = prepare_private_dir(data_dir / "outputs", wiring.euid)
    display = DisplayGuard(adb, prepare_private_dir(data_dir / "display-journal", wiring.euid))
    records, locks = PhoneRecords(), DeviceLocks()
    lease_conn, job_conn, audit_conn, read_conn, artifact_conn = [
        await _open(stack, data_dir / _DATABASE_FILE, wiring.euid) for _ in range(5)
    ]
    await migrate(lease_conn)
    jobs = JobStore(job_conn, clock)
    runner = JobRunner(
        jobs,
        BuildStore(data_dir / "builds", wiring.euid),
        providers,
        RunnerSettings(
            workers=config.workers,
            max_queued=config.max_queued,
            max_active_per_caller=config.max_active_per_caller,
            output_root=output_root,
            known_callers=wiring.known_callers,
            new_job_id=lambda: JobId(f"job-{uuid.uuid4().hex}"),
            new_build_id=lambda: BuildId(f"build-{uuid.uuid4().hex}"),
        ),
    )
    services = ApiServices(
        authenticator=wiring.authenticator,
        leases=LeaseService(
            lease_conn,
            adb,
            clock,
            lambda: SessionId(f"sess-{uuid.uuid4().hex}"),
            SchedulerSettings(
                timedelta(seconds=config.lease_ttl_seconds),
                (restore_display_hook(display, locks), clear_app_state_hook(adb, records, locks)),
            ),
        ),
        registry=DeviceRegistry(lease_conn, clock),
        runner=runner,
        jobs=jobs,
        artifacts=SqliteArtifactStore(
            artifact_conn, data_dir / "artifacts", clock, {}, lambda: f"art-{uuid.uuid4().hex}"
        ),
        audit=AuditLog(audit_conn, clock),
        sessions_conn=read_conn,
        adb=adb,
    )
    return FarmCore(
        services, runner, DiscoveryService(adb, services.registry), display, records, locks
    )


def prepare_private_dir(directory: Path, euid: int) -> Path:
    """Create `directory` mode 0700 if missing and require it private to `euid`.

    Raises:
        ConfigInvalid: `directory` is a symlink, or is not owned by `euid` and private.
    """
    if directory.is_symlink():
        raise ConfigInvalid(
            f"{directory} is a symlink; remove it so it stays inside data_dir",
            {"path": str(directory)},
        )
    directory.mkdir(mode=0o700, exist_ok=True)
    require_private_root(directory, euid)
    return directory


def prepare_data_dir(configured: Path, euid: int) -> Path:
    """Resolve `configured`; refuse it unless it is private to the farm user and outside git.

    A path inside a worktree is refused before anything is created. A directory that already
    exists with the wrong owner or mode is refused before any file is created in it. Checks on
    ancestors (`require_private_root`) run later, so those refusals can leave `data_dir`.
    """
    data_dir = configured.resolve()
    worktree = enclosing_worktree(data_dir)
    if worktree is not None:
        raise ConfigInvalid(
            f"data_dir {data_dir} is inside the git worktree {worktree}; "
            "choose a directory outside every worktree",
            {"path": str(data_dir), "worktree": str(worktree)},
        )
    data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = data_dir.stat()
    if info.st_uid != euid or info.st_mode & 0o077:
        raise ConfigInvalid(
            f"data_dir {data_dir} must be owned by uid {euid} with mode 0700 "
            f"(it is uid {info.st_uid}, mode {stat.S_IMODE(info.st_mode):04o}); "
            "chown it and run chmod 700",
            {"path": str(data_dir)},
        )
    return data_dir


def _require_private_database_files(path: Path, euid: int) -> None:
    for candidate in (path, *(path.with_name(path.name + suffix) for suffix in ("-wal", "-shm"))):
        try:
            info = candidate.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or info.st_uid != euid or info.st_mode & 0o077:
            raise ConfigInvalid(
                f"{candidate} must be a regular file owned by uid {euid} with mode 0600 "
                f"(it is uid {info.st_uid}, mode {stat.S_IMODE(info.st_mode):04o}); "
                "remove a symlink or FIFO, chown it, and run chmod 600",
                {"path": str(candidate)},
            )


async def _open(stack: AsyncExitStack, path: Path, euid: int) -> aiosqlite.Connection:
    _require_private_database_files(path, euid)
    flags = os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    try:
        # SQLite gives the -wal and -shm files the main file's mode, so create it 0600 first.
        os.close(os.open(path, flags, 0o600))
    except OSError as err:
        raise ConfigInvalid(
            f"cannot create the database {path}: {err.strerror}; remove it if it is a symlink",
            {"path": str(path)},
        ) from err
    conn = await open_database(path)
    stack.push_async_callback(conn.close)
    return conn
