from __future__ import annotations

import asyncio
import itertools
from collections.abc import AsyncIterator, Callable
from datetime import timedelta
from pathlib import Path

import aiosqlite
import pytest

from devicefarm.contracts.errors import DeviceFarmError, DeviceUnavailable, LeaseExpired
from devicefarm.contracts.ids import AdbSerial, DeviceId, SessionId
from devicefarm.contracts.models import BatteryStatus
from devicefarm.contracts.states import DeviceStatus
from devicefarm.db.connection import migrate, open_database
from devicefarm.scheduling.selection import DeviceCriteria
from devicefarm.scheduling.service import (
    CleanupHook,
    LeaseRequest,
    LeaseService,
    SchedulerSettings,
)
from devicefarm.testing.fakes import FakeAdbClient, FakeClock
from tests.conftest import SERIALS

pytestmark = pytest.mark.integration

TTL = timedelta(minutes=15)
# model, api level, health per fixture phone; synthetic registry rows.
REGISTRY = {
    "pixel_7": ("Pixel 7", 34, "healthy"),
    "galaxy_a35": ("SM-A356B", 35, "healthy"),
    "redmi_note_12": ("23021RAAEG", 33, "degraded"),
}


def device_id(model: str) -> DeviceId:
    return DeviceId(f"dev-{model}")


async def add_device(
    conn: aiosqlite.Connection, key: str, serial: AdbSerial | None = None, status: str = "available"
) -> DeviceId:
    model, api, health = REGISTRY[key]
    await conn.execute(
        "INSERT INTO devices (id, hardware_serial, adb_serial, model, manufacturer, api_level, "
        "abi, status, health, last_seen_at) VALUES (?, ?, ?, ?, 'Acme', ?, 'arm64-v8a', ?, ?, "
        "'2026-12-04T09:00:00+00:00')",
        (device_id(key), f"hw-{key}", serial or SERIALS[key], model, api, status, health),
    )
    await conn.commit()
    return device_id(key)


@pytest.fixture
async def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "farm.db"
    conn = await open_database(path)
    await migrate(conn)
    for key in REGISTRY:
        await add_device(conn, key)
    await conn.close()
    return path


@pytest.fixture
async def conn(db_path: Path) -> AsyncIterator[aiosqlite.Connection]:
    connection = await open_database(db_path)
    yield connection
    await connection.close()


def session_ids() -> Callable[[], SessionId]:
    counter = itertools.count(1)
    return lambda: SessionId(f"sess-{next(counter)}")


def make_service(
    conn: aiosqlite.Connection,
    adb: FakeAdbClient,
    clock: FakeClock,
    hooks: tuple[CleanupHook, ...] = (),
    new_session_id: Callable[[], SessionId] | None = None,
) -> LeaseService:
    return LeaseService(
        conn, adb, clock, new_session_id or session_ids(), SchedulerSettings(TTL, hooks)
    )


async def device_row(conn: aiosqlite.Connection, dev: DeviceId) -> tuple[str, str | None]:
    async with conn.execute("SELECT status, lease_id FROM devices WHERE id = ?", (dev,)) as cur:
        row = await cur.fetchone()
    assert row is not None
    return row[0], row[1]


async def session_state(conn: aiosqlite.Connection, session: SessionId) -> str:
    async with conn.execute("SELECT state FROM sessions WHERE id = ?", (session,)) as cur:
        row = await cur.fetchone()
    assert row is not None
    return str(row[0])


async def test_explicit_reservation_leases_that_device(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    service = make_service(conn, fake_adb, clock)
    session, lease = await service.reserve(
        LeaseRequest(owner="agent-1", device_id=device_id("galaxy_a35"))
    )
    assert lease.device_id == device_id("galaxy_a35")
    assert lease.lease_id == session
    assert lease.expires_at == clock.now() + TTL
    assert await device_row(conn, lease.device_id) == ("leased", session)
    assert await session_state(conn, session) == "active"


@pytest.mark.parametrize("status", ["leased", "maintenance", "offline"])
async def test_explicit_reservation_of_unavailable_device_names_it(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock, status: str
) -> None:
    await conn.execute("UPDATE devices SET status = ? WHERE id = 'dev-pixel_7'", (status,))
    await conn.commit()
    service = make_service(conn, fake_adb, clock)
    with pytest.raises(DeviceUnavailable) as raised:
        await service.reserve(LeaseRequest(owner="a", device_id=device_id("pixel_7")))
    assert raised.value.details["device_id"] == "dev-pixel_7"
    async with conn.execute("SELECT COUNT(*) FROM sessions") as cur:
        assert (await cur.fetchone()) == (0,)


async def test_explicit_reservation_of_unknown_device_fails(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    service = make_service(conn, fake_adb, clock)
    with pytest.raises(DeviceUnavailable) as raised:
        await service.reserve(LeaseRequest(owner="a", device_id=DeviceId("nope")))
    assert raised.value.details["device_id"] == "nope"


async def test_automatic_selection_prefers_healthy_then_charged(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    fake_adb.phones[SERIALS["pixel_7"]].battery = BatteryStatus(level_percent=40, charging=False)
    fake_adb.phones[SERIALS["galaxy_a35"]].battery = BatteryStatus(level_percent=90, charging=True)
    fake_adb.phones[SERIALS["redmi_note_12"]].battery = BatteryStatus(
        level_percent=100, charging=True
    )
    service = make_service(conn, fake_adb, clock)
    _, first = await service.reserve(LeaseRequest(owner="a"))
    _, second = await service.reserve(LeaseRequest(owner="b"))
    _, third = await service.reserve(LeaseRequest(owner="c"))
    assert [first.device_id, second.device_id, third.device_id] == [
        device_id("galaxy_a35"),
        device_id("pixel_7"),
        device_id("redmi_note_12"),
    ]
    with pytest.raises(DeviceUnavailable):
        await service.reserve(LeaseRequest(owner="d"))


async def test_automatic_selection_prefers_longer_idle(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    service = make_service(conn, fake_adb, clock)
    for model in ("pixel_7", "galaxy_a35"):
        session, _ = await service.reserve(LeaseRequest(owner="a", device_id=device_id(model)))
        await service.release(session)
        clock.advance(timedelta(minutes=20 if model == "pixel_7" else 1))
    # pixel_7 finished 21 minutes ago, galaxy_a35 one minute ago; everything else equal.
    _, lease = await service.reserve(
        LeaseRequest(owner="b", criteria=DeviceCriteria(model_glob="[PS]*"))
    )
    assert lease.device_id == device_id("pixel_7")


@pytest.mark.parametrize(
    ("criteria", "expected"),
    [
        (DeviceCriteria(model_glob="SM-*"), "galaxy_a35"),
        (DeviceCriteria(min_api_level=35), "galaxy_a35"),
        (DeviceCriteria(max_api_level=33), "redmi_note_12"),
        (DeviceCriteria(min_width=1080, min_height=2400, max_api_level=33), "redmi_note_12"),
    ],
)
async def test_automatic_selection_applies_criteria(
    conn: aiosqlite.Connection,
    fake_adb: FakeAdbClient,
    clock: FakeClock,
    criteria: DeviceCriteria,
    expected: str,
) -> None:
    service = make_service(conn, fake_adb, clock)
    _, lease = await service.reserve(LeaseRequest(owner="a", criteria=criteria))
    assert lease.device_id == device_id(expected)


@pytest.mark.parametrize(
    "criteria",
    [
        DeviceCriteria(abi="x86_64"),
        DeviceCriteria(min_height=2401),
        DeviceCriteria(model_glob="Z*"),
    ],
)
async def test_no_matching_device_raises_without_leasing(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock, criteria: DeviceCriteria
) -> None:
    service = make_service(conn, fake_adb, clock)
    with pytest.raises(DeviceUnavailable):
        await service.reserve(LeaseRequest(owner="a", criteria=criteria))
    async with conn.execute("SELECT COUNT(*) FROM devices WHERE status = 'leased'") as cur:
        assert (await cur.fetchone()) == (0,)


async def test_automatic_selection_skips_unreachable_phone(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    fake_adb.phones[SERIALS["galaxy_a35"]].online = False
    service = make_service(conn, fake_adb, clock)
    leased = {(await service.reserve(LeaseRequest(owner="a")))[1].device_id for _ in range(2)}
    assert leased == {device_id("pixel_7"), device_id("redmi_note_12")}


async def test_fifty_concurrent_reservations_never_double_lease(
    db_path: Path, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    connections = [await open_database(db_path) for _ in range(5)]
    try:
        ids = session_ids()
        services = [make_service(c, fake_adb, clock, new_session_id=ids) for c in connections]
        results = await asyncio.gather(
            *(
                services[i % len(services)].reserve(LeaseRequest(owner=f"agent-{i}"))
                for i in range(50)
            ),
            return_exceptions=True,
        )
        leases = [r[1] for r in results if not isinstance(r, BaseException)]
        failures = [r for r in results if isinstance(r, BaseException)]
        assert len(leases) == len(REGISTRY)
        assert len({lease.device_id for lease in leases}) == len(REGISTRY)
        assert len(failures) == 50 - len(REGISTRY)
        assert all(isinstance(f, DeviceUnavailable) for f in failures)
        async with connections[0].execute(
            "SELECT COUNT(*) FROM sessions WHERE state = 'active'"
        ) as cur:
            assert (await cur.fetchone()) == (len(REGISTRY),)
    finally:
        for c in connections:
            await c.close()


async def test_fifty_concurrent_explicit_reservations_have_one_winner(
    db_path: Path, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    connections = [await open_database(db_path) for _ in range(5)]
    try:
        ids = session_ids()
        services = [make_service(c, fake_adb, clock, new_session_id=ids) for c in connections]
        results = await asyncio.gather(
            *(
                services[i % 5].reserve(LeaseRequest(owner=f"a{i}", device_id=device_id("pixel_7")))
                for i in range(50)
            ),
            return_exceptions=True,
        )
        assert sum(not isinstance(r, BaseException) for r in results) == 1
        assert all(
            isinstance(r, DeviceUnavailable) for r in results if isinstance(r, BaseException)
        )
    finally:
        for c in connections:
            await c.close()


async def test_heartbeat_extends_lease(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    service = make_service(conn, fake_adb, clock)
    session, _ = await service.reserve(LeaseRequest(owner="a", device_id=device_id("pixel_7")))
    clock.advance(timedelta(minutes=10))
    lease = await service.heartbeat(session)
    assert lease.expires_at == clock.now() + TTL
    clock.advance(timedelta(minutes=10))  # past the original expiry, inside the extended one
    assert await service.sweep_expired() == []
    assert await device_row(conn, device_id("pixel_7")) == ("leased", session)


async def test_heartbeat_after_expiry_or_release_raises(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    service = make_service(conn, fake_adb, clock)
    expiring, _ = await service.reserve(LeaseRequest(owner="a", device_id=device_id("pixel_7")))
    released, _ = await service.reserve(LeaseRequest(owner="a", device_id=device_id("galaxy_a35")))
    await service.release(released)
    clock.advance(TTL)
    for session in (expiring, released, SessionId("ghost")):
        with pytest.raises(LeaseExpired) as raised:
            await service.heartbeat(session)
        assert raised.value.details["session_id"] == session


async def test_release_runs_cleanup_and_frees_device(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    async def restore_display(_: DeviceId, serial: AdbSerial) -> None:
        await fake_adb.set_display_size(serial, None)

    phone = fake_adb.phones[SERIALS["pixel_7"]]
    service = make_service(conn, fake_adb, clock, hooks=(restore_display,))
    session, _ = await service.reserve(LeaseRequest(owner="a", device_id=device_id("pixel_7")))
    phone.display = phone.display.model_copy(
        update={"override_size": phone.display.physical_size.model_copy(update={"width": 540})}
    )
    assert await service.release(session) is DeviceStatus.AVAILABLE
    assert phone.display.override_size is None
    assert await device_row(conn, device_id("pixel_7")) == ("available", None)
    assert await session_state(conn, session) == "released"
    with pytest.raises(LeaseExpired):
        await service.release(session)


async def test_expiry_sweep_cleans_up_and_frees_device(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    cleaned: list[DeviceId] = []

    async def record(device: DeviceId, _: AdbSerial) -> None:
        cleaned.append(device)

    service = make_service(conn, fake_adb, clock, hooks=(record,))
    session, _ = await service.reserve(LeaseRequest(owner="a", device_id=device_id("pixel_7")))
    clock.advance(TTL - timedelta(seconds=1))
    assert await service.sweep_expired() == []
    clock.advance(timedelta(seconds=1))
    assert await service.sweep_expired() == [session]
    assert cleaned == [device_id("pixel_7")]
    assert await device_row(conn, device_id("pixel_7")) == ("available", None)
    assert await session_state(conn, session) == "expired"
    assert await service.sweep_expired() == []


async def test_failed_cleanup_puts_device_in_maintenance_and_runs_remaining_hooks(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    ran: list[str] = []

    async def failing(device: DeviceId, serial: AdbSerial) -> None:
        raise DeviceFarmError("display restore failed", {"device_id": device})

    async def after(_: DeviceId, __: AdbSerial) -> None:
        ran.append("after")

    service = make_service(conn, fake_adb, clock, hooks=(failing, after))
    session, _ = await service.reserve(LeaseRequest(owner="a", device_id=device_id("pixel_7")))
    clock.advance(TTL)
    assert await service.sweep_expired() == [session]
    assert ran == ["after"]
    assert await device_row(conn, device_id("pixel_7")) == ("maintenance", None)
    with pytest.raises(DeviceUnavailable):
        await service.reserve(LeaseRequest(owner="b", device_id=device_id("pixel_7")))


async def test_failed_cleanup_on_release_reports_maintenance(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    async def failing(device: DeviceId, serial: AdbSerial) -> None:
        raise DeviceFarmError("boom")

    service = make_service(conn, fake_adb, clock, hooks=(failing,))
    session, _ = await service.reserve(LeaseRequest(owner="a", device_id=device_id("pixel_7")))
    assert await service.release(session) is DeviceStatus.MAINTENANCE
    assert await session_state(conn, session) == "released"


async def test_cancelled_cleanup_leaves_device_in_maintenance(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    started = asyncio.Event()

    async def hang(_: DeviceId, __: AdbSerial) -> None:
        started.set()
        await asyncio.Event().wait()

    service = make_service(conn, fake_adb, clock, hooks=(hang,))
    session, _ = await service.reserve(LeaseRequest(owner="a", device_id=device_id("pixel_7")))
    task = asyncio.create_task(service.release(session))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert await device_row(conn, device_id("pixel_7")) == ("maintenance", None)


async def test_database_failure_becomes_typed_error_and_leases_nothing(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    await conn.execute(
        "CREATE TRIGGER no_lease BEFORE UPDATE OF lease_id ON devices "
        "WHEN NEW.lease_id IS NOT NULL BEGIN SELECT RAISE(ABORT, 'disk full'); END"
    )
    await conn.commit()
    service = make_service(conn, fake_adb, clock)
    with pytest.raises(DeviceFarmError) as raised:
        await service.reserve(LeaseRequest(owner="a", device_id=device_id("pixel_7")))
    assert raised.value.details["device_id"] == "dev-pixel_7"
    assert await device_row(conn, device_id("pixel_7")) == ("available", None)


async def test_failed_session_insert_frees_the_device(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    service = make_service(conn, fake_adb, clock, new_session_id=lambda: SessionId("dup"))
    await service.reserve(LeaseRequest(owner="a", device_id=device_id("pixel_7")))
    await conn.execute(
        "UPDATE devices SET status = 'available', lease_id = NULL, "
        "lease_expires_at = NULL WHERE id = 'dev-pixel_7'"
    )
    await conn.commit()
    with pytest.raises(DeviceFarmError):
        await service.reserve(LeaseRequest(owner="b", device_id=device_id("pixel_7")))
    assert await device_row(conn, device_id("pixel_7")) == ("available", None)


async def test_release_refuses_to_free_a_device_leased_by_another_session(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    service = make_service(conn, fake_adb, clock)
    session, _ = await service.reserve(LeaseRequest(owner="a", device_id=device_id("pixel_7")))
    await conn.execute("UPDATE devices SET lease_id = 'other' WHERE id = 'dev-pixel_7'")
    await conn.commit()
    with pytest.raises(DeviceFarmError) as raised:
        await service.release(session)
    assert raised.value.details["device_id"] == "dev-pixel_7"
    assert (await device_row(conn, device_id("pixel_7")))[1] == "other"


async def test_heartbeat_without_device_lease_keeps_session_expiry(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    service = make_service(conn, fake_adb, clock)
    session, lease = await service.reserve(LeaseRequest(owner="a", device_id=device_id("pixel_7")))
    await conn.execute("UPDATE devices SET lease_id = NULL, lease_expires_at = NULL")
    await conn.commit()
    clock.advance(timedelta(minutes=5))
    with pytest.raises(DeviceFarmError):
        await service.heartbeat(session)
    async with conn.execute("SELECT expires_at FROM sessions WHERE id = ?", (session,)) as cur:
        row = await cur.fetchone()
    assert row is not None
    assert row[0] == lease.expires_at.isoformat()


async def test_reserve_keeps_original_error_when_cleanup_also_fails(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    service = make_service(conn, fake_adb, clock, new_session_id=lambda: SessionId("dup"))
    await service.reserve(LeaseRequest(owner="a", device_id=device_id("pixel_7")))
    await conn.execute(
        "UPDATE devices SET status = 'available', lease_id = NULL, lease_expires_at = NULL"
    )
    await conn.execute(
        "CREATE TRIGGER no_free BEFORE UPDATE OF lease_id ON devices "
        "WHEN NEW.lease_id IS NULL BEGIN SELECT RAISE(ABORT, 'locked'); END"
    )
    await conn.commit()
    with pytest.raises(DeviceFarmError, match="session open"):
        await service.reserve(LeaseRequest(owner="b", device_id=device_id("pixel_7")))


async def test_sweep_loop_reclaims_a_lease_its_owner_abandoned(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    """The loop, not a manual sweep, must return a dead agent's phone to the pool."""
    service = make_service(conn, fake_adb, clock)
    session, lease = await service.reserve(
        LeaseRequest(owner="dead-agent", device_id=device_id("galaxy_a35"))
    )
    stop = asyncio.Event()
    loop = asyncio.create_task(service.sweep_until_stopped(stop, 0))

    # Nothing is expired yet: the first pass must leave the lease alone, or a live agent
    # would lose its phone every interval.
    await asyncio.sleep(0)
    assert await session_state(conn, session) == "active"

    clock.advance(TTL + timedelta(seconds=1))
    await asyncio.sleep(0.05)
    assert await session_state(conn, session) == "expired"
    assert await device_row(conn, lease.device_id) == ("available", None)

    stop.set()
    await asyncio.wait_for(loop, 5)


async def test_sweep_loop_survives_a_failed_pass_and_keeps_sweeping(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    """A database failure must not end the loop; the next tick still reclaims the phone."""
    service = make_service(conn, fake_adb, clock)
    await service.reserve(LeaseRequest(owner="dead-agent", device_id=device_id("pixel_7")))
    stop = asyncio.Event()
    loop = asyncio.create_task(service.sweep_until_stopped(stop, 0))

    await conn.execute(
        "CREATE TRIGGER blocked BEFORE UPDATE OF state ON sessions "
        "BEGIN SELECT RAISE(ABORT, 'locked'); END"
    )
    await conn.commit()
    clock.advance(TTL + timedelta(seconds=1))
    await asyncio.sleep(0.05)
    assert loop.done() is False, "a failed sweep must not end the loop"
    assert await session_state(conn, SessionId("sess-1")) == "active"

    await conn.execute("DROP TRIGGER blocked")
    await conn.commit()
    await asyncio.sleep(0.05)
    assert await session_state(conn, SessionId("sess-1")) == "expired"

    stop.set()
    await asyncio.wait_for(loop, 5)


async def test_sweep_loop_stops_on_the_event(
    conn: aiosqlite.Connection, fake_adb: FakeAdbClient, clock: FakeClock
) -> None:
    service = make_service(conn, fake_adb, clock)
    stop = asyncio.Event()
    stop.set()
    await asyncio.wait_for(service.sweep_until_stopped(stop, 3_600), 5)
