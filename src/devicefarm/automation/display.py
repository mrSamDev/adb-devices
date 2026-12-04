"""Change a phone's display for a test and always put it back.

A shell `finally` cannot run when the farm process dies, so the original settings are
journaled to disk before the first change. Release calls `restore`; start-up calls
`restore_pending` to undo whatever a crashed process left behind. The journal directory
must be outside any git worktree and writable only by the farm.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
from functools import partial
from pathlib import Path
from typing import ClassVar, Final, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from devicefarm.adb.parsers import ADB_SERIAL
from devicefarm.contracts.errors import AdbCommandFailed, AdbTimeout, DeviceFarmError
from devicefarm.contracts.ids import AdbSerial
from devicefarm.contracts.models import DisplaySettings, DisplaySize
from devicefarm.contracts.protocols import AdbClient

# Plausibility limits for what an agent may request; not read from a device.
MAX_SIDE_PX: Final = 8192
MIN_DENSITY_DPI: Final = 80
MAX_DENSITY_DPI: Final = 800
MAX_FONT_SCALE: Final = 3.0
_MAX_JOURNAL_BYTES: Final = 64 * 1024
_JOURNAL_SUFFIX: Final = ".json"


class DisplayRestoreError(DeviceFarmError):
    """Display settings could not be restored; the journal is kept so it can be retried."""

    code: ClassVar[str] = "display_restore_failed"


class DisplayChange(BaseModel):
    """Settings to override; a `None` field is left alone."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    size: DisplaySize | None = None
    density: int | None = Field(default=None, ge=MIN_DENSITY_DPI, le=MAX_DENSITY_DPI)
    font_scale: float | None = Field(default=None, gt=0, le=MAX_FONT_SCALE)

    @model_validator(mode="after")
    def _is_plausible(self) -> Self:
        if self.size is None and self.density is None and self.font_scale is None:
            raise ValueError("a display change needs at least one of size, density or font_scale")
        if self.size is not None and max(self.size.width, self.size.height) > MAX_SIDE_PX:
            raise ValueError(f"display size sides must not exceed {MAX_SIDE_PX} pixels")
        return self


class _Journal(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    serial: str = Field(pattern=ADB_SERIAL.pattern)
    original: DisplaySettings


class DisplayGuard:
    """Applies display overrides with a durable record of how to undo them."""

    def __init__(self, adb: AdbClient, journal_dir: Path) -> None:
        self._adb = adb
        self._journal_dir = journal_dir

    async def apply(self, serial: AdbSerial, change: DisplayChange) -> None:
        """Override the requested settings.

        The settings found before the first change of a session stay as the original, so
        later changes never become the thing `restore` returns to. If a step fails the
        earlier ones stay applied; the caller's release path still calls `restore`.
        """
        path = self._journal_path(serial)
        if await asyncio.to_thread(self._read, path) is None:
            original = await self._adb.display_settings(serial)
            await asyncio.to_thread(self._write, path, _Journal(serial=serial, original=original))
        if change.size is not None:
            await self._adb.set_display_size(serial, change.size)
        if change.density is not None:
            await self._adb.set_density(serial, change.density)
        if change.font_scale is not None:
            await self._adb.set_font_scale(serial, change.font_scale)

    async def restore(self, serial: AdbSerial) -> None:
        """Return the phone to its journaled settings; no journal means nothing to undo.

        Raises:
            DisplayRestoreError: A setting could not be restored or the journal is
                unreadable. The journal stays so a later call retries.
        """
        path = self._journal_path(serial)
        try:
            journal = await asyncio.to_thread(self._read, path)
        except (OSError, ValidationError) as err:
            raise DisplayRestoreError(
                f"display journal {path.name} for {serial} is unreadable; reset the phone "
                "with `wm size reset`, `wm density reset` and the font scale by hand",
                {"serial": serial},
            ) from err
        if journal is not None:
            await self._restore(journal, path)

    async def restore_pending(self) -> list[AdbSerial]:
        """Restore every phone with a journal, as after a farm crash.

        Every journal is attempted even when one fails.

        Returns:
            Serials restored, sorted.

        Raises:
            DisplayRestoreError: At least one journal could not be restored; the message
                names each failing journal file.
        """
        paths = await asyncio.to_thread(self._journal_paths)
        restored: list[AdbSerial] = []
        failures: list[str] = []
        for path in paths:
            try:
                journal = await asyncio.to_thread(self._read, path)
                if journal is not None:
                    await self._restore(journal, path)
                    restored.append(AdbSerial(journal.serial))
            except (OSError, ValidationError, DisplayRestoreError):
                failures.append(path.name)
        if failures:
            raise DisplayRestoreError(
                f"could not restore display settings from journals {', '.join(failures)}; "
                "fix the phone or remove the journal by hand",
                {"failed": len(failures), "restored": len(restored)},
            )
        return sorted(restored)

    async def _restore(self, journal: _Journal, path: Path) -> None:
        serial, original = AdbSerial(journal.serial), journal.original
        errors: list[DeviceFarmError] = []
        steps = (
            partial(self._adb.set_display_size, serial, original.override_size),
            partial(self._adb.set_density, serial, original.override_density),
            partial(self._adb.set_font_scale, serial, original.font_scale),
        )
        for step in steps:
            try:
                await step()
            except (AdbCommandFailed, AdbTimeout) as err:
                errors.append(err)
        if errors:
            raise DisplayRestoreError(
                f"could not restore every display setting of {serial}: {errors[0].message}",
                {"serial": serial, "failed_steps": len(errors)},
            ) from errors[0]
        await asyncio.to_thread(path.unlink, missing_ok=True)

    def _journal_path(self, serial: AdbSerial) -> Path:
        digest = hashlib.sha256(serial.encode()).hexdigest()
        return self._journal_dir / f"{digest}{_JOURNAL_SUFFIX}"

    def _journal_paths(self) -> list[Path]:
        if not self._journal_dir.is_dir():
            return []
        return sorted(self._journal_dir.glob(f"*{_JOURNAL_SUFFIX}"))

    def _read(self, path: Path) -> _Journal | None:
        try:
            descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return None
        with os.fdopen(descriptor, "rb") as stream:
            content = stream.read(_MAX_JOURNAL_BYTES + 1)
        if len(content) > _MAX_JOURNAL_BYTES:
            raise OSError(f"display journal {path.name} is larger than {_MAX_JOURNAL_BYTES} bytes")
        return _Journal.model_validate_json(content)

    def _write(self, path: Path, journal: _Journal) -> None:
        self._journal_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        staging = path.with_suffix(".tmp")
        staging.unlink(missing_ok=True)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(staging, flags, 0o600), "w", encoding="utf-8") as stream:
            stream.write(journal.model_dump_json())
            stream.flush()
            os.fsync(stream.fileno())
        staging.replace(path)
