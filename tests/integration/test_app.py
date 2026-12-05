from __future__ import annotations

import asyncio
import os
import sqlite3
import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import aiosqlite
import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr, ValidationError

from devicefarm.app import ServerConfig, _require_private_database_files, create_app
from devicefarm.build.store import BuildStore
from devicefarm.contracts.errors import ConfigInvalid
from devicefarm.contracts.ids import BuildId, JobId
from devicefarm.contracts.states import DeviceStatus, Framework
from devicefarm.db.connection import migrate, open_database
from devicefarm.jobs.runner import (
    BuildJobRequest,
    JobRunner,
    RunnerAlreadyRunningError,
    RunnerSettings,
)
from devicefarm.jobs.store import JobStore
from devicefarm.scheduling.service import LeaseRequest
from devicefarm.testing.fakes import FakeAdbClient, FakeBuildProvider, FakeClock
from tests.conftest import SERIALS
from tests.integration.api_farm import ALICE, BOB, SHA

pytestmark = pytest.mark.integration

TOKENS = {"alice": SecretStr(ALICE), "bob": SecretStr(BOB)}
BUILD_BODY = {
    "framework": "prebuilt",
    "commit_sha": SHA,
    "worktree": "/srv/work/app",
    "timeout_seconds": 60,
}


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def config(tmp_path: Path, tokens: dict[str, SecretStr] = TOKENS) -> ServerConfig:
    return ServerConfig(tokens=tokens, data_dir=tmp_path / "farm")


def build_app(
    cfg: ServerConfig, clock: FakeClock, fake_adb: FakeAdbClient
) -> tuple[FastAPI, FakeBuildProvider]:
    provider = FakeBuildProvider(Framework.PREBUILT, "org.example.app", b"PK", {"aapt2": "9"})
    return create_app(cfg, fake_adb, clock, {Framework.PREBUILT: provider}), provider


@asynccontextmanager
async def serving(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://farm") as client,
    ):
        yield client


def test_config_without_tokens_is_not_accepted_as_open_mode(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    with pytest.raises(ConfigInvalid, match="at least one API token"):
        build_app(config(tmp_path, {}), clock, fake_adb)
    with pytest.raises(ValidationError):
        ServerConfig.model_validate({"data_dir": str(tmp_path)})


def test_config_rejects_unknown_keys(tmp_path: Path) -> None:
    valid = {"tokens": {"alice": ALICE}, "data_dir": str(tmp_path)}
    assert ServerConfig.model_validate(valid).workers == 1
    with pytest.raises(ValidationError) as raised:
        ServerConfig.model_validate({**valid, "open_mode": True})
    assert [error["type"] for error in raised.value.errors()] == ["extra_forbidden"]


def test_config_never_shows_tokens_in_repr(tmp_path: Path) -> None:
    assert ALICE not in repr(config(tmp_path))


async def test_every_path_needs_a_token_including_health(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    app, _ = build_app(config(tmp_path), clock, fake_adb)
    async with serving(app) as client:
        health = await client.get("/health")
        unknown = await client.get("/nope")
        wrong = await client.get("/health", headers=bearer("x" * 40))
    assert [health.status_code, unknown.status_code, wrong.status_code] == [401, 401, 401]
    assert health.json()["error"]["code"] == "unauthorized"


@pytest.mark.parametrize("path", ["/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"])
async def test_documentation_routes_need_a_token(
    path: str, tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    app, _ = build_app(config(tmp_path), clock, fake_adb)
    async with serving(app) as client:
        got = await client.get(path)
        head = await client.head(path)
    for response in (got, head):
        assert response.status_code == 401
        assert response.headers["www-authenticate"] == "Bearer"


async def test_authenticated_request_reaches_a_route(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    app, _ = build_app(config(tmp_path), clock, fake_adb)
    async with serving(app) as client:
        health = await client.get("/health", headers=bearer(ALICE))
        devices = await client.get("/devices", headers=bearer(ALICE))
    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    assert devices.status_code == 200
    assert devices.json() == []


async def test_submitted_build_runs_and_is_visible_only_to_its_owner(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    app, _ = build_app(config(tmp_path), clock, fake_adb)
    async with serving(app) as client:
        accepted = await client.post("/builds", json=BUILD_BODY, headers=bearer(ALICE))
        assert accepted.status_code == 202
        await app.state.services.runner.join()
        job_id, build_id = accepted.json()["job_id"], accepted.json()["build_id"]
        mine = await client.get(f"/jobs/{job_id}", headers=bearer(ALICE))
        theirs = await client.get(f"/jobs/{job_id}", headers=bearer(BOB))
        their_build = await client.get(f"/builds/{build_id}", headers=bearer(BOB))
    assert mine.json()["state"] == "succeeded"
    assert theirs.status_code == 404
    assert their_build.status_code == 404


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[aiosqlite.Connection]:
    """Every connection the lifespan opens, in order."""
    connections: list[aiosqlite.Connection] = []

    async def recording(path: Path) -> aiosqlite.Connection:
        connection = await open_database(path)
        connections.append(connection)
        return connection

    monkeypatch.setattr("devicefarm.app.open_database", recording)
    return connections


async def assert_closed(connections: list[aiosqlite.Connection]) -> None:
    for connection in connections:
        with pytest.raises(ValueError, match="no active connection"):
            await connection.execute("SELECT 1")


async def test_shutdown_stops_the_runner_and_closes_every_connection(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient, opened: list[aiosqlite.Connection]
) -> None:
    app, _ = build_app(config(tmp_path), clock, fake_adb)
    async with serving(app):
        runner = app.state.services.runner
        with pytest.raises(RunnerAlreadyRunningError):
            async with runner.running():
                pass
    assert len(opened) == 5
    await assert_closed(opened)
    # Not RunnerAlreadyRunningError: the workers stopped; the store's connection is shut.
    with pytest.raises(ValueError, match="no active connection"):
        async with runner.running():
            pass


class BoomError(Exception):
    pass


def _raise_boom(*_: object, **__: object) -> None:
    raise BoomError


async def _migrate_boom(*_: object) -> int:
    raise BoomError


@asynccontextmanager
async def _running_boom(*_: object) -> AsyncIterator[None]:
    raise BoomError
    yield


@pytest.mark.parametrize(
    ("target", "replacement"),
    [
        ("devicefarm.app.migrate", _migrate_boom),
        ("devicefarm.app.SqliteArtifactStore", _raise_boom),
        ("devicefarm.app.BuildStore", _raise_boom),
        ("devicefarm.app.JobRunner.running", _running_boom),
    ],
)
async def test_startup_failure_leaves_no_connection_open(
    target: str,
    replacement: object,
    *,
    tmp_path: Path,
    clock: FakeClock,
    fake_adb: FakeAdbClient,
    opened: list[aiosqlite.Connection],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(target, replacement)
    app, _ = build_app(config(tmp_path), clock, fake_adb)
    with pytest.raises(BoomError):
        await start_and_stop(app)
    assert opened
    await assert_closed(opened)
    assert not hasattr(app.state, "services")


async def queue_while_stopped(cfg: ServerConfig, clock: FakeClock, owner: str) -> tuple[str, str]:
    """Leave a queued job in the farm database the way a stopped process would."""
    cfg.data_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.close(os.open(cfg.data_dir / "devicefarm.db", os.O_CREAT | os.O_WRONLY, 0o600))
    conn = await open_database(cfg.data_dir / "devicefarm.db")
    try:
        await migrate(conn)
        worktree = cfg.data_dir / "tree"
        worktree.mkdir(exist_ok=True)
        runner = JobRunner(
            JobStore(conn, clock),
            BuildStore(cfg.data_dir / "builds", os.geteuid()),
            {
                Framework.PREBUILT: FakeBuildProvider(
                    Framework.PREBUILT, "org.example.app", b"PK", {}
                )
            },
            RunnerSettings(
                workers=1,
                max_queued=3,
                max_active_per_caller=3,
                output_root=cfg.data_dir / "outputs",
                known_callers=frozenset(cfg.tokens),
                new_job_id=lambda: JobId(f"job-old-{owner}"),
                new_build_id=lambda: BuildId(f"build-old-{owner}"),
            ),
        )
        request = BuildJobRequest(Framework.PREBUILT, SHA, worktree, 60, None, None)
        return await runner.submit_build(request, owner)
    finally:
        await conn.close()


async def test_request_after_shutdown_is_refused_not_a_server_error(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    app, _ = build_app(config(tmp_path), clock, fake_adb)
    transport = httpx.ASGITransport(app=app)
    async with app.router.lifespan_context(app):
        pass
    async with httpx.AsyncClient(transport=transport, base_url="http://farm") as client:
        response = await client.get("/devices", headers=bearer(ALICE))
    assert response.status_code == 404
    assert not hasattr(app.state, "services")


async def test_the_same_app_can_start_again_with_fresh_connections(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    app, _ = build_app(config(tmp_path), clock, fake_adb)
    async with serving(app) as client:
        first = (await client.get("/devices", headers=bearer(ALICE))).status_code
        first_conn = app.state.services.sessions_conn
    async with serving(app) as client:
        second = (await client.get("/devices", headers=bearer(ALICE))).status_code
        second_conn = app.state.services.sessions_conn
    assert (first, second) == (200, 200)
    assert second_conn is not first_conn


async def test_restart_requeues_known_callers_and_fails_removed_ones(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    cfg = config(tmp_path)
    kept, _ = await queue_while_stopped(cfg, clock, "alice")
    removed, _ = await queue_while_stopped(cfg, clock, "bob")
    app, _ = build_app(config(tmp_path, {"alice": SecretStr(ALICE)}), clock, fake_adb)
    async with serving(app) as client:
        await app.state.services.runner.join()
        requeued = await client.get(f"/jobs/{kept}", headers=bearer(ALICE))
    assert requeued.json()["state"] == "succeeded"
    async with (
        aiosqlite.connect(cfg.data_dir / "devicefarm.db") as conn,
        conn.execute("SELECT state, error_code FROM jobs WHERE id = ?", (removed,)) as cursor,
    ):
        assert tuple(await cursor.fetchone() or ()) == ("failed", "job_interrupted")


async def start_and_stop(app: FastAPI) -> None:
    async with app.router.lifespan_context(app):
        pass


async def test_data_dir_inside_a_worktree_is_refused_and_nothing_is_created(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    (tmp_path / ".git").mkdir()
    cfg = ServerConfig(tokens=TOKENS, data_dir=tmp_path / "state" / "farm")
    app, _ = build_app(cfg, clock, fake_adb)
    with pytest.raises(ConfigInvalid, match="git worktree") as raised:
        await start_and_stop(app)
    assert str(tmp_path / "state" / "farm") in raised.value.message
    assert not (tmp_path / "state").exists()


async def test_existing_data_dir_open_to_group_or_others_is_refused(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    cfg = config(tmp_path)
    cfg.data_dir.mkdir()
    cfg.data_dir.chmod(0o755)
    app, _ = build_app(cfg, clock, fake_adb)
    with pytest.raises(ConfigInvalid, match="chmod 700"):
        await start_and_stop(app)
    assert not (cfg.data_dir / "devicefarm.db").exists()


async def test_database_files_are_private_even_under_a_permissive_umask(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    cfg = config(tmp_path)
    app, _ = build_app(cfg, clock, fake_adb)
    previous = os.umask(0o022)
    try:
        async with serving(app) as client:
            await client.get("/devices", headers=bearer(ALICE))
            modes = {
                path.name: path.stat().st_mode & 0o077
                for path in cfg.data_dir.glob("devicefarm.db*")
            }
    finally:
        os.umask(previous)
    assert "devicefarm.db" in modes
    assert modes == dict.fromkeys(modes, 0)


async def test_symlinked_outputs_directory_is_refused(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    cfg = config(tmp_path)
    cfg.data_dir.mkdir(mode=0o700)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir(mode=0o700)
    (cfg.data_dir / "outputs").symlink_to(elsewhere)
    app, _ = build_app(cfg, clock, fake_adb)
    with pytest.raises(ConfigInvalid, match="symlink"):
        await start_and_stop(app)


async def test_outputs_directory_writable_by_others_is_refused(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    cfg = config(tmp_path)
    cfg.data_dir.mkdir(mode=0o700)
    (cfg.data_dir / "outputs").mkdir(mode=0o700)
    (cfg.data_dir / "outputs").chmod(0o777)
    app, _ = build_app(cfg, clock, fake_adb)
    with pytest.raises(ConfigInvalid, match="group/other-writable"):
        await start_and_stop(app)


async def test_token_mapping_changed_after_create_app_changes_nothing(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    cfg = config(tmp_path)
    app, _ = build_app(cfg, clock, fake_adb)
    cfg.tokens["mallory"] = SecretStr("m" * 40)  # the dict inside the frozen model is mutable
    del cfg.tokens["bob"]
    async with serving(app) as client:
        mallory = await client.get("/health", headers=bearer("m" * 40))
        bob = await client.get("/health", headers=bearer(BOB))
        callers = app.state.services.runner._settings.known_callers
    assert (mallory.status_code, bob.status_code) == (401, 200)
    assert callers == {"alice", "bob"}


@pytest.mark.parametrize(
    ("field", "upper"),
    [
        ("workers", 64),
        ("max_queued", 10_000),
        ("max_active_per_caller", 1_000),
        ("lease_ttl_seconds", 86_400),
    ],
)
def test_config_bounds_accept_the_limit_and_reject_one_past_it(
    field: str, upper: int, tmp_path: Path
) -> None:
    assert getattr(ServerConfig(tokens=TOKENS, data_dir=tmp_path, **{field: upper}), field) == upper
    with pytest.raises(ValidationError):
        ServerConfig(tokens=TOKENS, data_dir=tmp_path, **{field: upper + 1})
    with pytest.raises(ValidationError):
        ServerConfig(tokens=TOKENS, data_dir=tmp_path, **{field: 0})


async def test_dangling_symlink_in_place_of_the_database_is_refused(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    cfg = config(tmp_path)
    cfg.data_dir.mkdir(mode=0o700)
    target = tmp_path / "attacker-chosen.db"
    (cfg.data_dir / "devicefarm.db").symlink_to(target)
    app, _ = build_app(cfg, clock, fake_adb)
    with pytest.raises(ConfigInvalid, match=r"devicefarm\.db"):
        await start_and_stop(app)
    assert not target.exists()


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm"])
async def test_existing_database_file_open_to_others_is_refused(
    suffix: str, tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    cfg = config(tmp_path)
    cfg.data_dir.mkdir(mode=0o700)
    existing = cfg.data_dir / f"devicefarm.db{suffix}"
    existing.write_bytes(b"")
    existing.chmod(0o644)
    app, _ = build_app(cfg, clock, fake_adb)
    with pytest.raises(ConfigInvalid, match="chmod 600"):
        await start_and_stop(app)


async def test_artifact_store_has_its_own_connection(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient, opened: list[aiosqlite.Connection]
) -> None:
    app, _ = build_app(config(tmp_path), clock, fake_adb)
    async with serving(app):
        services = app.state.services
        store_conn = services.artifacts._conn
        others = [opened[i] for i in range(4)]
        assert store_conn is opened[4]
        assert all(store_conn is not other for other in others)
        assert services.sessions_conn is not store_conn


async def test_data_dir_owned_by_another_user_is_refused(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = config(tmp_path)
    cfg.data_dir.mkdir(mode=0o700)
    monkeypatch.setattr(os, "geteuid", lambda: cfg.data_dir.stat().st_uid + 1)
    app, _ = build_app(cfg, clock, fake_adb)
    with pytest.raises(ConfigInvalid, match="must be owned by uid"):
        await start_and_stop(app)
    assert not (cfg.data_dir / "devicefarm.db").exists()


async def test_corrupt_database_fails_startup_and_leaves_no_thread(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    cfg = config(tmp_path)
    cfg.data_dir.mkdir(mode=0o700)
    garbage = cfg.data_dir / "devicefarm.db"
    garbage.write_bytes(b"this is not a sqlite database" * 100)
    garbage.chmod(0o600)
    before = set(threading.enumerate())
    app, _ = build_app(cfg, clock, fake_adb)
    with pytest.raises(sqlite3.DatabaseError):
        await start_and_stop(app)
    leaked = [t for t in set(threading.enumerate()) - before if t.is_alive() and not t.daemon]
    for thread in leaked:
        thread.join(timeout=5)
    assert not [t for t in leaked if t.is_alive()]


async def test_fifo_in_place_of_the_database_is_refused_without_blocking(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    cfg = config(tmp_path)
    cfg.data_dir.mkdir(mode=0o700)
    os.mkfifo(cfg.data_dir / "devicefarm.db", 0o600)
    app, _ = build_app(cfg, clock, fake_adb)
    with pytest.raises(ConfigInvalid, match="regular file"):
        await start_and_stop(app)


def test_database_file_owned_by_another_user_is_refused(tmp_path: Path) -> None:
    database = tmp_path / "devicefarm.db"
    database.write_bytes(b"")
    database.chmod(0o600)
    with pytest.raises(ConfigInvalid, match="owned by uid"):
        _require_private_database_files(database, os.geteuid() + 1)


async def test_lifespan_populates_the_registry_without_any_request(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    """Discovery must run as a background loop, not only when a caller asks.

    Before this, nothing in `src/` ever started `DiscoveryService.run`: the registry changed
    only if something called `reconcile()` by hand, so a freshly started farm list no
    devices until its first request.
    """
    app, _ = build_app(config(tmp_path), clock, fake_adb)
    async with app.router.lifespan_context(app):
        for _ in range(100):
            devices = await app.state.services.registry.list_devices()
            if devices:
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("no device reached the registry: discovery loop is not running")
        assert {d.adb_serial for d in devices} <= set(SERIALS.values())


async def test_lifespan_reclaims_an_expired_lease_without_any_request(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    """The expiry sweep must run as a loop, or a dead owner strands its phone."""
    fast = ServerConfig(tokens=TOKENS, data_dir=tmp_path / "farm", sweep_interval_seconds=0.01)
    app, _ = build_app(fast, clock, fake_adb)
    async with app.router.lifespan_context(app):
        services = app.state.services
        for _ in range(100):
            if await services.registry.list_devices():
                break
            await asyncio.sleep(0.01)
        session, lease = await services.leases.reserve(LeaseRequest(owner="dead-agent"))
        clock.advance(timedelta(seconds=901))  # past the default 900 s TTL
        for _ in range(200):
            device = next(
                d for d in await services.registry.list_devices() if d.id == lease.device_id
            )
            if device.status is DeviceStatus.AVAILABLE:
                break
            await asyncio.sleep(0.01)
        else:
            pytest.fail("expired lease never reclaimed: sweep loop is not running")
        async with services.sessions_conn.execute(
            "SELECT state FROM sessions WHERE id = ?", (session,)
        ) as cur:
            row = await cur.fetchone()
        assert row == ("expired",)


async def test_shutdown_lets_the_maintenance_loops_exit(
    tmp_path: Path, clock: FakeClock, fake_adb: FakeAdbClient
) -> None:
    """Leaving the lifespan must stop the loops rather than cancel them mid-pass."""
    app, _ = build_app(config(tmp_path), clock, fake_adb)
    async with app.router.lifespan_context(app):
        await asyncio.sleep(0.05)
    assert not hasattr(app.state, "services")
