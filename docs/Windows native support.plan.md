# Windows native support: plan

Branch: `architect/native-windows`. Status: plan only. No source file has been changed.

## Goal

Run `devicefarm serve` and the MCP stdio entry point directly on Windows (no WSL). It must
drive phones through a Windows `adb.exe` and build through Docker Desktop. The security
properties that the POSIX code gets from file descriptors, modes and process groups
must be kept on Windows, or the report must say where they get weaker.

Out of scope: WSL, running without Docker, and Windows-specific build providers.

## Why it fails today

A grep of `src/` found these POSIX-only calls. Each one fails at import time or at run
time on Windows, or quietly checks nothing there.

| Concern | Call sites | Failure on Windows |
| --- | --- | --- |
| Kill the process tree | `adb/runner.py:226`, `build/process.py:68` (`os.killpg`, `start_new_session=True`) | `os.killpg` does not exist. `start_new_session` is ignored. A timed-out adb or docker leaves child processes behind. |
| Open without following links | `build/files.py`, `artifacts/store.py:273-387`, `automation/display.py:190-220`, `app.py:300` (`O_NOFOLLOW`, `O_DIRECTORY`, `O_NONBLOCK`, `dir_fd=`) | These flags are `AttributeError`, and `dir_fd` raises `NotImplementedError`. |
| Owner and mode checks | `os.geteuid` in `farm.py:221`, `serve.py:113`, `app.py:130`, `build/providers.py:98`. `os.getuid` in `automation/display.py:241`. `st_uid`/`st_mode & 0o077` in `app.py:273-293`, `build/paths.py:83-101`, `artifacts/store.py:400`, `automation/display.py:241` | `geteuid`/`getuid` do not exist. `st_uid` is always 0. Mode bits only reflect the read-only flag, so `0o077` checks pass or fail for reasons unrelated to privacy. |
| Deleting read-only trees | `build/store.py:78-82`, `jobs/runner.py:71-74`, `build/providers.py:186,204` | `chmod(0o500)` on a directory does nothing useful. A read-only *file* makes `shutil.rmtree` fail with `PermissionError`. |
| adb environment | `farm.py:175` (`environ["HOME"]`), `adb/runner.py:35` (`_ENV_ALLOWED`) | `HOME` is usually unset, so this raises `KeyError`. adb also needs `SYSTEMROOT` (Winsock) and `USERPROFILE`/`TEMP`, and the allow-list strips them. |
| Docker bind mounts | `build/docker.py:143` (`--mount=type=bind,src=...`) | Windows paths (`C:\...`) in `src=` are not verified to work with Docker Desktop. |

## Design

### 1. New module `src/devicefarm/hostfs.py`

This is the one place where the platform differences live. Callers stop checking
`sys.platform` themselves. The module stays small: it contains only what the call sites
above need.

- `IS_WINDOWS: Final = sys.platform == "win32"`.
- **Open flags.** `NOFOLLOW`, `NONBLOCK`, `CLOEXEC` are `getattr(os, name, 0)`, and
  `BINARY` is `O_BINARY` on Windows. Callers build flags from these names.
- **`open_nofollow(path, flags, mode=0o600) -> int`.**
  - POSIX: a plain `os.open`.
  - Windows: `lstat` first, and refuse if the path is a symlink or junction
    (`st_file_attributes & FILE_ATTRIBUTE_REPARSE_POINT`). Then `os.open` and `fstat` the
    handle. Require the handle's `(st_dev, st_ino)` to equal the `lstat` result, and
    require the final path (`GetFinalPathNameByHandleW` through `ctypes`, or
    `os.path.realpath` on the open path) to equal the expected resolved path. On a
    mismatch, close the handle and raise `OSError(ELOOP)`, so each caller's existing
    `except OSError` turns it into its typed error.
- **`Directory`**: a context manager that replaces each raw `dir_fd`. Its methods are
  `open(name, flags, mode)`, `child(name) -> Directory`, `stat(name)`, `unlink(name)`,
  `listdir()`, `fsync()` and `fstat()`.
  - POSIX: wraps a real `O_DIRECTORY|O_NOFOLLOW` descriptor, so behaviour stays exactly
    as it is today.
  - Windows: holds the verified resolved path. Each operation joins one validated name
    component (no separators, no `..`, no drive letters) and goes through
    `open_nofollow`. `fsync()` does nothing, because Windows cannot fsync a directory
    handle.
- **`current_owner() -> int`**: `os.geteuid()` on POSIX, `0` on Windows.
- **`is_private(info, owner) -> bool`** and **`writable_by_others(info) -> bool`**:
  the existing uid and `0o077` tests on POSIX. On Windows they return "private" and
  "not writable", and the reason is documented: privacy comes from the directory's
  inherited ACL, which this module does not check (see Limits).
- **`make_private(path)`**: `chmod(0o700)` on POSIX. Does nothing on Windows.
- **`remove_tree(path)`**: `shutil.rmtree(path, onexc=...)`. On `PermissionError` the
  handler sets `S_IWRITE` on the entry and retries once. This is a bounded retry with a
  reason: read-only files. It replaces the `chmod(0o700); rmtree` pairs.
- **`async kill_process_tree(process)`**:
  - POSIX: `os.killpg(pid, SIGKILL)`, suppressing `ProcessLookupError`, as today.
  - Windows: start the child with `creationflags=CREATE_NEW_PROCESS_GROUP`, then kill it
    with `taskkill.exe /PID <pid> /T /F` via `asyncio.create_subprocess_exec` (argv list,
    no shell) and a fixed timeout. If taskkill times out or fails, fall back to
    `process.kill()` and log it.
  - The full path to `taskkill.exe` comes from `SystemRoot`, which is passed in by the
    caller. `PATH` is never searched, because a `taskkill.exe` in the working directory
    would be run instead.
- **`spawn_options() -> dict`**: `{"start_new_session": True}` on POSIX and
  `{"creationflags": CREATE_NEW_PROCESS_GROUP}` on Windows. Both subprocess sites splat it.

### 2. adb environment (`farm.py`, `adb/runner.py`)

- Replace the inline dict at `farm.py:175` with `adb_environment(environ)`:
  - POSIX: `PATH` and `HOME`. A missing `HOME` raises `ConfigInvalid`, not `KeyError`.
  - Windows: `PATH`, `SYSTEMROOT`, `USERPROFILE`, `TEMP`, `TMP`, `LOCALAPPDATA`. A
    missing `SYSTEMROOT` raises `ConfigInvalid`.
- Extend `_ENV_ALLOWED` in `adb/runner.py` with the Windows names.

**Unverified:** exactly which variables `adb.exe` needs. List them with a
`needs hardware` note until someone runs it on Windows.

### 3. Move callers onto `hostfs`

| File | Change |
| --- | --- |
| `adb/runner.py` | `spawn_options()`. `_kill_group` calls `kill_process_tree`. |
| `build/process.py` | Same. |
| `build/files.py` | `_open_regular` and `create_exclusive` use `open_nofollow`. `_open_beneath` walks with `Directory.child`. |
| `artifacts/store.py` | `_open_root` returns a `Directory`. `_write_new`, `_read`, `_unlink`, `_remove_files` use its methods. `_require_private` uses `is_private`. |
| `automation/display.py` | `_read` and `_write` use `open_nofollow`. The directory fsync goes through `Directory.fsync()`. `_secure_directory` uses `current_owner`/`is_private`/`make_private`. |
| `app.py` | `os.geteuid()` becomes `current_owner()`. The mode and uid checks use `is_private`. `_open` uses `hostfs` flags. |
| `build/paths.py` | `require_private_root` uses `current_owner`/`writable_by_others`. The sticky-bit exemption becomes POSIX-only. |
| `build/providers.py` | `current_owner()`, and `remove_tree` for staging. |
| `build/store.py` | Keep marking stored builds read-only (on Windows this sets only the file read-only attribute). Cleanup uses `remove_tree`. |
| `jobs/runner.py` | `_remove_build_dir` becomes `remove_tree`. |
| `farm.py`, `serve.py` | `current_owner()` and `adb_environment()`. |
| `build/docker.py` | Turn Windows host paths into a form Docker Desktop accepts in `--mount src=`. Check whether Docker needs any conversion before writing it. |

No contract change is expected. `hostfs` is an internal module and no `Protocol` needs it.
If one turns out to need it, stop and use `/contract-request`.

### 4. Ownership

`architect/*` acts as WP01 and is unrestricted, which is why this work is on that branch.
The PR touches paths owned by WP03, 05, 06, 09 and 10, so the Integrator should ask the
owners of open branches in those areas to rebase after the merge.

## Order of work (test-first, one commit each)

1. `hostfs` with unit tests on POSIX: `open_nofollow` refuses symlinks, `Directory`
   refuses `..` and separators, `remove_tree` deletes a read-only tree, and `spawn_options`
   and `kill_process_tree` kill a grandchild. Windows branches are tested by
   monkeypatching `IS_WINDOWS` only where the code path is pure, such as
   `adb_environment` and `spawn_options`. Windows filesystem behaviour is not faked.
2. Process kill: `adb/runner.py` and `build/process.py`. Existing timeout and
   cancellation tests must stay green unchanged.
3. Filesystem: `build/files.py`, `artifacts/store.py`, `automation/display.py`.
4. Owner and privacy checks: `app.py`, `build/paths.py`, `build/providers.py`, `farm.py`,
   `serve.py`.
5. Tree removal: `build/store.py`, `jobs/runner.py`, `build/providers.py`.
6. adb environment, then Docker mount paths.
7. Tests that assume POSIX (the 13 files under `tests/` that use `chmod`, `st_uid` or
   `killpg`): skip only the asserts that are POSIX-specific, with
   `pytest.mark.skipif(IS_WINDOWS, reason=...)`. Every skipped test must have a matching
   Windows assertion or a `needs hardware` entry in the report.
8. CI: add a `windows-latest` job running `pytest -m "not hardware"`, mypy and ruff. Run
   mypy with `--platform win32` as well, so Windows-only branches are type-checked on the
   Mac.

Before each commit: `uv run pytest -m "not hardware"`, `uv run mypy src`,
`uv run ruff check`, `uv run ruff format --check`.

## Limits on Windows (go in the report)

- **Detection, not prevention.** There is no `O_NOFOLLOW`/`dir_fd`. A link swapped into an
  intermediate directory between the `lstat` and the `open` is detected by the
  post-open identity and final-path check, not prevented. A file can still be opened
  briefly before it is refused.
- **Privacy comes from ACLs.** The `0700`/`0600` and owner checks are not enforced, and
  `hostfs` does not inspect ACLs. Put `data_dir` under the user's profile, where the
  inherited ACL is already private. The startup log says these checks were skipped.
- **Hardlinks.** `st_nlink` is reported on NTFS, so the single-link check still runs.
  Confirm this on a real NTFS volume.
- **Directory fsync.** Does nothing, so durability of a rename depends on NTFS
  journaling.

## Needs hardware (never marked passed by an agent)

- `adb.exe` device discovery, install and UI flow on Windows with a real phone.
- `taskkill /T /F` really killing adb and docker children on timeout and cancel.
- Docker Desktop bind mounts from `C:\` paths, read-only and read-write, including the
  Gradle cache.
- `open_nofollow` refusing a symlink and a junction on NTFS, which needs Developer Mode or
  admin rights to create.
- Read-only build directories deleting cleanly with `remove_tree`.

## Risks

- **Security review.** `hostfs` changes subprocess, path and symlink handling. The PR goes
  to the `security-reviewer` agent.
- **Wide diff.** The change touches about 13 source files. Keep POSIX behaviour
  identical, and keep the existing tests unchanged as the proof.
- **`GetFinalPathNameByHandleW` via `ctypes`** needs a typed wrapper that mypy accepts.
  If that turns out messy, comparing `os.path.realpath` of the opened path is weaker.
  Choose between the two during step 1 and record the choice in the report.
