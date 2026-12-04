"""File operations on directories an untrusted build can write into.

A build container controls everything under `/out`, so any entry there may be a symlink
or hardlink aimed at a host file. Every read goes through a descriptor opened with
`O_NOFOLLOW` and checked with `fstat`; nothing is ever opened by a path that a build
could have swapped.
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Iterable
from pathlib import Path
from typing import BinaryIO, Final

from devicefarm.contracts.errors import BuildFailed

MAX_APK_BYTES: Final = 1024 * 1024 * 1024
# Matches the 4 MiB the runner keeps of a build's output, so a stored log is never larger.
MAX_LOG_BYTES: Final = 4 * 1024 * 1024
_CHUNK: Final = 1024 * 1024
# O_NONBLOCK so opening a FIFO planted as a source file returns at once instead of
# blocking a worker thread; fstat then rejects it as not a regular file.
_READ_FLAGS: Final = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC


def _open_regular(path: Path, max_bytes: int, dir_fd: int | None = None) -> int:
    try:
        fd = os.open(path, _READ_FLAGS, dir_fd=dir_fd)
    except OSError as err:
        raise BuildFailed(
            f"cannot open {path} as a regular file (symlink, missing or unreadable)",
            {"path": str(path)},
        ) from err
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > max_bytes:
        os.close(fd)
        raise BuildFailed(
            f"{path} is not a single-link regular file of at most {max_bytes} bytes",
            {"path": str(path), "size": info.st_size},
        )
    return fd


def read_regular(path: Path, max_bytes: int) -> bytes:
    """Read a regular file without following symlinks, refusing files over `max_bytes`.

    Raises:
        BuildFailed: `path` is a symlink, not a regular file, or too large.
    """
    fd = _open_regular(path, max_bytes)
    with os.fdopen(fd, "rb") as stream:
        return stream.read(max_bytes + 1)


def copy_regular(
    source: Path, target: Path, max_bytes: int, source_root: Path | None = None
) -> str:
    """Copy a regular file into a new file, never following symlinks on either side.

    When `source_root` is given, `source` (which must be under it) is opened one path
    component at a time with `O_NOFOLLOW`, so no directory along the way can be a
    symlink either. A partly written `target` is removed on failure.

    Returns:
        The hex SHA-256 of the bytes copied, so the checksum belongs to this exact read.

    Raises:
        BuildFailed: The source is a symlink, FIFO, hardlinked, not regular or over
            `max_bytes`; or `target` already exists.
    """
    fd = (
        _open_regular(source, max_bytes)
        if source_root is None
        else _open_beneath(source_root, source, max_bytes)
    )
    try:
        out_fd = os.open(
            target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
        )
    except OSError as err:
        os.close(fd)
        raise BuildFailed(
            f"cannot create {target}; remove it first", {"path": str(target)}
        ) from err
    try:
        with os.fdopen(fd, "rb") as src, os.fdopen(out_fd, "wb") as dst:
            return _stream(src, dst, source, max_bytes)
    except BaseException:
        target.unlink(missing_ok=True)
        raise


def _stream(src: BinaryIO, dst: BinaryIO, source: Path, max_bytes: int) -> str:
    digest = hashlib.sha256()
    copied = 0
    while block := src.read(_CHUNK):
        copied += len(block)
        if copied > max_bytes:
            raise BuildFailed(
                f"{source} grew past {max_bytes} bytes while being copied", {"path": str(source)}
            )
        digest.update(block)
        dst.write(block)
    return digest.hexdigest()


def _open_beneath(root: Path, path: Path, max_bytes: int) -> int:
    parts = path.relative_to(root).parts
    if not parts:
        raise BuildFailed(f"{path} does not name a file under {root}", {"path": str(path)})
    dir_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for part in parts[:-1]:
            try:
                next_fd = os.open(
                    part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd
                )
            except OSError as err:
                raise BuildFailed(
                    f"{path} passes through a symlink or missing directory {part!r}",
                    {"path": str(path)},
                ) from err
            os.close(dir_fd)
            dir_fd = next_fd
        return _open_regular(Path(parts[-1]), max_bytes, dir_fd)
    finally:
        os.close(dir_fd)


def create_exclusive(path: Path, data: bytes) -> None:
    """Write `data` to a brand-new 0600 file; fail if anything already exists at `path`.

    Raises:
        BuildFailed: `path` exists (including as a symlink).
    """
    try:
        fd = os.open(
            path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600
        )
    except OSError as err:
        raise BuildFailed(f"cannot create {path}; remove it first", {"path": str(path)}) from err
    with os.fdopen(fd, "wb") as stream:
        stream.write(data)


def require_exact_files(directory: Path, names: Iterable[str], max_total_bytes: int) -> None:
    """Require `directory` to hold exactly `names`, each a single-link regular file.

    Also bounds the total size, since a bind-mounted output directory has no quota.

    Raises:
        BuildFailed: An entry is missing, extra, not a regular file, hardlinked, or the
            files together exceed `max_total_bytes`.
    """
    expected = set(names)
    found = {entry.name for entry in directory.iterdir()}
    if found != expected:
        raise BuildFailed(
            f"build output must contain exactly {sorted(expected)}, found {sorted(found)}",
            {"directory": str(directory)},
        )
    total = 0
    for name in expected:
        info = (directory / name).lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise BuildFailed(
                f"build output {name} is not a regular single-link file",
                {"directory": str(directory), "name": name},
            )
        total += info.st_size
    if total > max_total_bytes:
        raise BuildFailed(
            f"build output is {total} bytes, over the {max_total_bytes} byte limit",
            {"directory": str(directory), "size": total},
        )
