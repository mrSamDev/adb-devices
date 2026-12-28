"""Versioned schema. Append new migrations; never edit an applied one.

CHECK lists mirror the StrEnums in `devicefarm.contracts.states`; a test keeps them equal.
Timestamps are ISO-8601 UTC text.
"""

from __future__ import annotations

from typing import Final

V1_INITIAL: Final = """
CREATE TABLE devices (
    id TEXT PRIMARY KEY,
    hardware_serial TEXT NOT NULL UNIQUE,
    adb_serial TEXT NOT NULL,
    model TEXT NOT NULL,
    manufacturer TEXT NOT NULL,
    api_level INTEGER NOT NULL,
    abi TEXT NOT NULL,
    status TEXT NOT NULL
        CHECK (status IN ('available', 'leased', 'offline', 'unauthorized', 'maintenance')),
    health TEXT NOT NULL CHECK (health IN ('healthy', 'degraded', 'unhealthy')),
    lease_id TEXT,  -- sessions.id of the holder; no FK so the lease can precede the row
    lease_expires_at TEXT,
    last_seen_at TEXT NOT NULL,
    CHECK ((lease_id IS NULL) = (lease_expires_at IS NULL))
);

CREATE TABLE device_observations (
    id INTEGER PRIMARY KEY,
    device_id TEXT NOT NULL REFERENCES devices (id),
    observed_at TEXT NOT NULL,
    adb_serial TEXT NOT NULL,
    adb_state TEXT NOT NULL CHECK (adb_state IN ('device', 'offline', 'unauthorized')),
    health TEXT NOT NULL CHECK (health IN ('healthy', 'degraded', 'unhealthy')),
    battery_level INTEGER CHECK (battery_level BETWEEN 0 AND 100)
);
CREATE INDEX device_observations_by_device ON device_observations (device_id, observed_at);

CREATE TABLE sessions (
    id TEXT PRIMARY KEY,
    device_id TEXT NOT NULL REFERENCES devices (id),
    owner TEXT NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('active', 'released', 'expired')),
    created_at TEXT NOT NULL,
    heartbeat_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    ended_at TEXT,
    font_scale REAL,
    density INTEGER,
    resolution TEXT
);
CREATE INDEX sessions_by_state ON sessions (state, expires_at);

CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    state TEXT NOT NULL
        CHECK (state IN ('queued', 'running', 'succeeded', 'failed', 'cancelled', 'timed_out')),
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    error_code TEXT,
    error_message TEXT
);
CREATE INDEX jobs_by_state ON jobs (state, created_at);

CREATE TABLE builds (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL UNIQUE REFERENCES jobs (id),
    framework TEXT NOT NULL
        CHECK (framework IN ('maui', 'android-native', 'react-native', 'flutter', 'prebuilt')),
    commit_sha TEXT NOT NULL,
    worktree TEXT NOT NULL,
    package_id TEXT,
    apk_path TEXT,
    apk_sha256 TEXT,
    manifest_json TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE artifacts (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL
        CHECK (kind IN ('screenshot', 'hierarchy', 'logcat', 'build_log', 'apk')),
    media_type TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    sha256 TEXT NOT NULL,
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    build_id TEXT NOT NULL REFERENCES builds (id),
    commit_sha TEXT NOT NULL,
    session_id TEXT REFERENCES sessions (id),
    label TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE nav_paths (
    id TEXT PRIMARY KEY,
    package_id TEXT NOT NULL,
    name TEXT NOT NULL,
    steps_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (package_id, name)
);

CREATE TABLE audit_events (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    session_id TEXT,
    device_id TEXT,
    build_id TEXT,
    details_json TEXT NOT NULL DEFAULT '{}'
);
"""

# adb_serial is NOT NULL, so an unregistered phone has no row; a displaced holder keeps
# a placeholder (`~lost:<hardware_serial>`) that is unique per hardware serial.
V2_UNIQUE_ADB_SERIAL: Final = """
CREATE UNIQUE INDEX devices_adb_serial_unique ON devices (adb_serial);
"""

# Jobs and builds are owned by the authenticated caller; a build's owner is its job's owner,
# so `builds` gets no column of its own. SQLite cannot add a NOT NULL column without a
# default, so jobs that predate this migration are tagged with the placeholder `~unowned`.
# No caller can match it only if the authenticator rejects caller names that start with `~`
# (the reserved-prefix idea of `~lost:`); that rule lives in the authenticator, not here.
# Writers must still pass `owner` explicitly. `payload_json` keeps the request parameters
# (timeout_seconds, project_file, target_framework) so queued jobs survive a restart.
V3_JOB_OWNER_AND_PAYLOAD: Final = """
ALTER TABLE jobs ADD COLUMN owner TEXT NOT NULL DEFAULT '~unowned';
ALTER TABLE jobs ADD COLUMN payload_json TEXT;
CREATE INDEX jobs_by_owner ON jobs (owner, created_at);
"""

# SQLite cannot alter a CHECK, so `builds` is rebuilt. `artifacts` references it and foreign
# keys cannot be switched off inside a transaction: deferring them lets the drop orphan the
# artifacts until the rows are back, and COMMIT still verifies every reference. The new table
# must be created under the name `builds`; renaming another one into place does not clear the
# deferred violations.
V4_IOS_SIMULATOR_BUILDS: Final = """
PRAGMA defer_foreign_keys = ON;
CREATE TEMP TABLE builds_v3 AS SELECT * FROM builds;
DROP TABLE builds;
CREATE TABLE builds (
    id TEXT PRIMARY KEY,
    job_id TEXT NOT NULL UNIQUE REFERENCES jobs (id),
    framework TEXT NOT NULL
        CHECK (framework IN
            ('maui', 'android-native', 'react-native', 'flutter', 'prebuilt', 'ios-simulator')),
    commit_sha TEXT NOT NULL,
    worktree TEXT NOT NULL,
    package_id TEXT,
    apk_path TEXT,
    apk_sha256 TEXT,
    manifest_json TEXT,
    created_at TEXT NOT NULL
);
INSERT INTO builds SELECT * FROM builds_v3;
DROP TABLE builds_v3;
"""

MIGRATIONS: Final[tuple[str, ...]] = (
    V1_INITIAL,
    V2_UNIQUE_ADB_SERIAL,
    V3_JOB_OWNER_AND_PAYLOAD,
    V4_IOS_SIMULATOR_BUILDS,
)
