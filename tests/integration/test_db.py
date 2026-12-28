from __future__ import annotations

import asyncio
import re
import sqlite3
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta, timezone
from enum import StrEnum
from pathlib import Path

import aiosqlite
import pytest
from pydantic import ValidationError

from devicefarm.contracts.errors import DeviceUnavailable
from devicefarm.contracts.ids import DeviceId, SessionId
from devicefarm.contracts.models import Lease
from devicefarm.contracts.states import (
    DeviceHealth,
    DeviceStatus,
    Framework,
    JobState,
    SessionState,
)
from devicefarm.db import connection
from devicefarm.db.connection import migrate, open_database
from devicefarm.db.leases import acquire_lease
from devicefarm.db.migrations import MIGRATIONS

pytestmark = pytest.mark.integration

EXPIRES = datetime(2026, 12, 4, 9, 15, tzinfo=UTC)
TABLES = {
    "devices",
    "device_observations",
    "sessions",
    "builds",
    "jobs",
    "artifacts",
    "nav_paths",
    "audit_events",
}


@pytest.fixture
async def db(tmp_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    conn = await open_database(tmp_path / "farm.db")
    await migrate(conn)
    yield conn
    await conn.close()


async def _add_device(
    conn: aiosqlite.Connection,
    device_id: str,
    status: str = "available",
    health: str = "healthy",
) -> None:
    await conn.execute(
        "INSERT INTO devices (id, hardware_serial, adb_serial, model, manufacturer, api_level,"
        " abi, status, health, last_seen_at) VALUES (?, ?, ?, 'Pixel 7', 'Google', 34,"
        " 'arm64-v8a', ?, ?, '2026-12-04T09:00:00+00:00')",
        (device_id, f"SYNTH-{device_id}", f"SYNTH-{device_id}", status, health),
    )
    await conn.commit()


async def _lease_of(conn: aiosqlite.Connection, device_id: str) -> tuple[str, str | None]:
    async with conn.execute("SELECT status, lease_id FROM devices WHERE id = ?", (device_id,)) as c:
        row = await c.fetchone()
    assert row is not None
    return row[0], row[1]


async def test_migrate_creates_plan_tables_in_wal_mode(db: aiosqlite.Connection) -> None:
    async with db.execute("SELECT name FROM sqlite_master WHERE type = 'table'") as cur:
        names = {r[0] for r in await cur.fetchall()}
    assert names == TABLES | {"schema_migrations"}
    async with db.execute("PRAGMA journal_mode") as cur:
        assert (await cur.fetchone()) == ("wal",)
    async with db.execute("PRAGMA foreign_keys") as cur:
        assert (await cur.fetchone()) == (1,)


async def test_migrate_is_idempotent(db: aiosqlite.Connection) -> None:
    assert await migrate(db) == len(MIGRATIONS)
    async with db.execute("SELECT version FROM schema_migrations") as cur:
        assert await cur.fetchall() == [(1,), (2,), (3,), (4,)]


async def test_failed_migration_rolls_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    broken = "CREATE TABLE half_done (id INTEGER);\nCREATE TABLE oops (;"
    monkeypatch.setattr(connection, "MIGRATIONS", (broken,))
    conn = await open_database(tmp_path / "broken.db")
    with pytest.raises(sqlite3.OperationalError):
        await migrate(conn)
    async with conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'") as cur:
        assert {r[0] for r in await cur.fetchall()} == {"schema_migrations"}
    async with conn.execute("SELECT COUNT(*) FROM schema_migrations") as cur:
        assert await cur.fetchone() == (0,)
    await conn.close()


@pytest.mark.parametrize(("column", "enum"), [("status", DeviceStatus), ("health", DeviceHealth)])
async def test_device_check_constraints_match_enums(
    db: aiosqlite.Connection, column: str, enum: type[StrEnum]
) -> None:
    for i, value in enumerate(enum):
        kwargs = {column: value.value}
        await _add_device(db, f"d-{column}-{i}", **kwargs)
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        await _add_device(db, "d-bad", **{column: "busy"})


@pytest.mark.parametrize(("table", "enum"), [("sessions", SessionState), ("jobs", JobState)])
async def test_state_check_constraints_match_enums(
    db: aiosqlite.Connection, table: str, enum: type[StrEnum]
) -> None:
    await _add_device(db, "d-1")
    ts = "2026-12-04T09:00:00+00:00"
    sql = {
        "sessions": "INSERT INTO sessions (id, device_id, owner, state, created_at,"
        " heartbeat_at, expires_at) VALUES (?, 'd-1', 'agent', ?, ?, ?, ?)",
        "jobs": "INSERT INTO jobs (id, kind, state, created_at, owner)"
        " VALUES (?, 'build', ?, ?, 'alice')",
    }[table]
    for i, value in enumerate([*[v.value for v in enum], "bogus"]):
        params = (f"x-{i}", value, ts, ts, ts) if table == "sessions" else (f"x-{i}", value, ts)
        if value == "bogus":
            with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
                await db.execute(sql, params)
        else:
            await db.execute(sql, params)


async def test_lease_marks_device_leased(db: aiosqlite.Connection) -> None:
    await _add_device(db, "d-1")
    lease = await acquire_lease(db, DeviceId("d-1"), SessionId("s-1"), EXPIRES)
    assert lease == Lease(device_id=DeviceId("d-1"), lease_id=SessionId("s-1"), expires_at=EXPIRES)
    assert await _lease_of(db, "d-1") == ("leased", "s-1")
    async with db.execute("SELECT lease_expires_at FROM devices") as cur:
        assert await cur.fetchone() == (EXPIRES.isoformat(),)


async def test_expiry_is_stored_as_utc(db: aiosqlite.Connection) -> None:
    # Stored text is compared lexically by expiry sweeps, so every row must be UTC.
    await _add_device(db, "d-1")
    plus_two = datetime(2026, 12, 4, 11, 15, tzinfo=timezone(timedelta(hours=2)))
    await acquire_lease(db, DeviceId("d-1"), SessionId("s-1"), plus_two)
    async with db.execute("SELECT lease_expires_at FROM devices") as cur:
        assert await cur.fetchone() == ("2026-12-04T09:15:00+00:00",)


async def test_naive_expiry_is_rejected_before_anything_is_written(
    db: aiosqlite.Connection,
) -> None:
    await _add_device(db, "d-1")
    with pytest.raises(ValidationError, match="timezone_aware"):
        await acquire_lease(db, DeviceId("d-1"), SessionId("s-1"), datetime(2026, 12, 4))  # noqa: DTZ001
    assert await _lease_of(db, "d-1") == ("available", None)


@pytest.mark.parametrize("status", ["leased", "offline", "unauthorized", "maintenance"])
async def test_lease_refused_unless_available(db: aiosqlite.Connection, status: str) -> None:
    await _add_device(db, "d-1", status=status)
    with pytest.raises(DeviceUnavailable) as caught:
        await acquire_lease(db, DeviceId("d-1"), SessionId("s-1"), EXPIRES)
    assert caught.value.details == {"device_id": "d-1", "lease_id": "s-1"}
    assert await _lease_of(db, "d-1") == (status, None)


async def test_second_lease_and_unknown_device_are_refused(db: aiosqlite.Connection) -> None:
    await _add_device(db, "d-1")
    await acquire_lease(db, DeviceId("d-1"), SessionId("s-1"), EXPIRES)
    with pytest.raises(DeviceUnavailable):
        await acquire_lease(db, DeviceId("d-1"), SessionId("s-2"), EXPIRES)
    with pytest.raises(DeviceUnavailable):
        await acquire_lease(db, DeviceId("nope"), SessionId("s-3"), EXPIRES)
    assert await _lease_of(db, "d-1") == ("leased", "s-1")


async def _reserve_any(path: Path, session: SessionId, devices: list[DeviceId]) -> DeviceId | None:
    conn = await open_database(path)
    try:
        for device in devices:
            try:
                await acquire_lease(conn, device, session, EXPIRES)
            except DeviceUnavailable:
                continue
            return device
        return None
    finally:
        await conn.close()


@pytest.mark.parametrize("device_count", [1, 5])
async def test_50_concurrent_reservations_never_double_lease(
    db: aiosqlite.Connection, tmp_path: Path, device_count: int
) -> None:
    devices = [DeviceId(f"d-{i}") for i in range(device_count)]
    for device in devices:
        await _add_device(db, device)

    async with asyncio.TaskGroup() as tg:
        tasks = [
            tg.create_task(_reserve_any(tmp_path / "farm.db", SessionId(f"s-{i}"), devices))
            for i in range(50)
        ]
    won = [t.result() for t in tasks if t.result() is not None]

    assert sorted(won) == sorted(devices)
    async with db.execute("SELECT lease_id FROM devices WHERE status = 'leased'") as cur:
        lease_ids = [r[0] for r in await cur.fetchall()]
    assert len(lease_ids) == device_count == len(set(lease_ids))


async def test_adb_serial_is_unique(db: aiosqlite.Connection) -> None:
    await _add_device(db, "a")
    with pytest.raises(sqlite3.IntegrityError, match=r"devices\.adb_serial"):
        await db.execute(
            "INSERT INTO devices (id, hardware_serial, adb_serial, model, manufacturer,"
            " api_level, abi, status, health, last_seen_at) VALUES ('b', 'HW-B', 'SYNTH-a',"
            " 'Pixel 7', 'Google', 34, 'arm64-v8a', 'available', 'healthy',"
            " '2026-12-04T09:00:00+00:00')"
        )


async def _v1_database(path: Path, adb_serials: list[str]) -> aiosqlite.Connection:
    conn = await open_database(path)
    await conn.executescript(MIGRATIONS[0])
    await conn.execute("CREATE TABLE schema_migrations (version INTEGER PRIMARY KEY)")
    await conn.execute("INSERT INTO schema_migrations (version) VALUES (1)")
    for index, serial in enumerate(adb_serials):
        await conn.execute(
            "INSERT INTO devices (id, hardware_serial, adb_serial, model, manufacturer,"
            " api_level, abi, status, health, last_seen_at) VALUES (?, ?, ?, 'Pixel 7',"
            " 'Google', 34, 'arm64-v8a', 'available', 'healthy', '2026-12-04T09:00:00+00:00')",
            (f"d{index}", f"HW-{index}", serial),
        )
    await conn.commit()
    return conn


async def test_unique_migration_applies_to_existing_distinct_rows(tmp_path: Path) -> None:
    conn = await _v1_database(tmp_path / "farm.db", ["SYNTH-1", "~lost:HW-0"])
    assert await migrate(conn) == len(MIGRATIONS)
    async with conn.execute("SELECT COUNT(*) FROM devices") as cur:
        assert await cur.fetchone() == (2,)
    await conn.close()


async def test_unique_migration_fails_loudly_on_existing_duplicates(tmp_path: Path) -> None:
    conn = await _v1_database(tmp_path / "farm.db", ["SYNTH-1", "SYNTH-1"])
    with pytest.raises(sqlite3.IntegrityError, match=r"devices\.adb_serial"):
        await migrate(conn)
    async with conn.execute("SELECT MAX(version) FROM schema_migrations") as cur:
        assert await cur.fetchone() == (1,)
    await conn.close()


async def test_job_owner_migration_tags_existing_jobs_and_keeps_them(tmp_path: Path) -> None:
    conn = await _v1_database(tmp_path / "farm.db", [])
    await conn.execute("INSERT INTO schema_migrations (version) VALUES (2)")
    await conn.execute(MIGRATIONS[1])
    await conn.execute(
        "INSERT INTO jobs (id, kind, state, created_at) VALUES"
        " ('j1', 'build', 'queued', '2026-12-04T09:00:00+00:00')"
    )
    await conn.commit()

    assert await migrate(conn) == len(MIGRATIONS)

    async with conn.execute("SELECT id, state, owner, payload_json FROM jobs") as cur:
        assert await cur.fetchall() == [("j1", "queued", "~unowned", None)]
    await conn.close()


async def test_fresh_database_stores_job_owner_and_payload(db: aiosqlite.Connection) -> None:
    await db.execute(
        "INSERT INTO jobs (id, kind, state, created_at, owner, payload_json) VALUES"
        " ('j1', 'build', 'queued', '2026-12-04T09:00:00+00:00', 'alice',"
        " '{\"timeout_seconds\": 60}')"
    )
    await db.commit()
    async with db.execute("SELECT owner, payload_json FROM jobs") as cur:
        assert await cur.fetchall() == [("alice", '{"timeout_seconds": 60}')]
    async with db.execute("PRAGMA table_info(builds)") as cur:
        assert "owner" not in {row[1] for row in await cur.fetchall()}


async def test_jobs_by_owner_index_exists(db: aiosqlite.Connection) -> None:
    async with db.execute(
        "SELECT tbl_name FROM sqlite_master WHERE type = 'index' AND name = 'jobs_by_owner'"
    ) as cur:
        assert await cur.fetchall() == [("jobs",)]


async def _add_build(conn: aiosqlite.Connection, build_id: str, framework: str) -> None:
    await conn.execute(
        "INSERT INTO jobs (id, kind, state, created_at, owner) VALUES"
        " (?, 'build', 'succeeded', '2026-12-04T09:00:00+00:00', 'alice')",
        (f"job-{build_id}",),
    )
    await conn.execute(
        "INSERT INTO builds (id, job_id, framework, commit_sha, worktree, package_id, apk_path,"
        " apk_sha256, manifest_json, created_at) VALUES (?, ?, ?, 'abc1234', '/synth/tree',"
        " 'com.example.app', '/synth/app.apk', 'f00d', '{}', '2026-12-04T09:00:00+00:00')",
        (build_id, f"job-{build_id}", framework),
    )


async def _add_artifact(conn: aiosqlite.Connection, artifact_id: str, build_id: str) -> None:
    await conn.execute(
        "INSERT INTO artifacts (id, kind, media_type, path, sha256, size_bytes, build_id,"
        " commit_sha, created_at) VALUES (?, 'apk', 'application/zip', ?, 'f00d', 1, ?,"
        " 'abc1234', '2026-12-04T09:00:00+00:00')",
        (artifact_id, f"/synth/{artifact_id}", build_id),
    )


async def test_framework_check_constraint_equals_the_enum(db: aiosqlite.Connection) -> None:
    async with db.execute("SELECT sql FROM sqlite_master WHERE name = 'builds'") as cur:
        row = await cur.fetchone()
    assert row is not None
    listed = re.search(r"framework IN\s*\(([^)]*)\)", row[0])
    assert listed is not None
    assert set(re.findall(r"'([^']*)'", listed[1])) == {f.value for f in Framework}


async def test_framework_migration_keeps_builds_and_their_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    conn = await open_database(tmp_path / "farm.db")
    try:
        with monkeypatch.context() as patched:
            patched.setattr(connection, "MIGRATIONS", MIGRATIONS[:3])
            await migrate(conn)
        await _add_build(conn, "b1", "prebuilt")
        await _add_artifact(conn, "a1", "b1")
        await conn.commit()
        async with conn.execute("SELECT * FROM builds") as cur:
            before = await cur.fetchall()

        assert await migrate(conn) == len(MIGRATIONS)

        async with conn.execute("SELECT * FROM builds") as cur:
            assert await cur.fetchall() == before
        async with conn.execute("SELECT id, build_id FROM artifacts") as cur:
            assert await cur.fetchall() == [("a1", "b1")]
        async with conn.execute("PRAGMA foreign_key_check") as cur:
            assert await cur.fetchall() == []
        async with conn.execute("SELECT name FROM sqlite_temp_master") as cur:
            assert await cur.fetchall() == []
        await _add_build(conn, "b2", "ios-simulator")
        await conn.commit()
        # Enforcement must be back to normal once the migration has committed.
        with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
            await _add_artifact(conn, "a2", "no-such-build")
    finally:
        await conn.close()
