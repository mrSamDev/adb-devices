"""SQLite connection setup and migration runner."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Final

import aiosqlite

from devicefarm.db.migrations import MIGRATIONS

# Bounded wait (sqlite busy timeout) for the write lock; concurrent lease attempts
# queue here instead of failing with SQLITE_BUSY.
BUSY_TIMEOUT_SECONDS: Final = 5.0


async def open_database(path: Path) -> aiosqlite.Connection:
    """Open `path` in WAL mode with foreign keys enforced.

    WAL lets readers proceed while one writer holds the lock, which is the access
    pattern of the discovery loop plus API handlers.
    """
    conn = await aiosqlite.connect(path, timeout=BUSY_TIMEOUT_SECONDS)
    try:
        await conn.execute("PRAGMA journal_mode = WAL")
        await conn.execute("PRAGMA foreign_keys = ON")
    except BaseException:
        # A corrupt file fails here; the worker thread is non-daemon and would hang exit.
        await conn.close()
        raise
    return conn


async def migrate(conn: aiosqlite.Connection) -> int:
    """Apply pending migrations, each in its own transaction; return the schema version."""
    await conn.execute("CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY)")
    await conn.commit()
    async with conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations") as cur:
        row = await cur.fetchone()
    current = row[0] if row is not None else 0
    for version, script in enumerate(MIGRATIONS[current:], start=current + 1):
        # executescript commits first, so BEGIN opens a transaction that the version
        # insert joins; rolling back on error leaves neither tables nor version behind.
        try:
            await conn.executescript("BEGIN;\n" + script)
            await conn.execute("INSERT INTO schema_migrations (version) VALUES (?)", (version,))
        except sqlite3.Error:
            await conn.rollback()
            raise
        await conn.commit()
    return len(MIGRATIONS)
