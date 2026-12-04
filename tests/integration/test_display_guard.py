from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from devicefarm.automation.display import DisplayChange, DisplayGuard, DisplayRestoreError
from devicefarm.contracts.errors import AdbCommandFailed
from devicefarm.contracts.ids import AdbSerial
from devicefarm.contracts.models import DisplaySize
from devicefarm.testing.fakes import FakeAdbClient
from tests.conftest import SERIALS, load_phone

pytestmark = pytest.mark.integration

PIXEL = SERIALS["pixel_7"]
GALAXY = SERIALS["galaxy_a35"]
SMALL = DisplaySize(width=720, height=1600)
CHANGE = DisplayChange(size=SMALL, density=320, font_scale=1.5)


class _FlakyDensity(FakeAdbClient):
    """Fails the next density change, like a phone that drops off mid-sequence."""

    failures_left = 1

    async def set_density(self, serial: AdbSerial, dpi: int | None) -> None:
        if self.failures_left:
            self.failures_left -= 1
            raise AdbCommandFailed("density change failed", {"serial": serial})
        await super().set_density(serial, dpi)


def _guard(adb: FakeAdbClient, tmp_path: Path) -> DisplayGuard:
    return DisplayGuard(adb, tmp_path / "display-journal")


async def test_apply_changes_every_requested_setting(
    fake_adb: FakeAdbClient, tmp_path: Path
) -> None:
    await _guard(fake_adb, tmp_path).apply(PIXEL, CHANGE)
    settings = await fake_adb.display_settings(PIXEL)
    assert settings.override_size == SMALL
    assert settings.override_density == 320
    assert settings.font_scale == 1.5


async def test_restore_returns_the_phone_to_what_it_was(
    fake_adb: FakeAdbClient, tmp_path: Path
) -> None:
    before = await fake_adb.display_settings(PIXEL)
    guard = _guard(fake_adb, tmp_path)
    await guard.apply(PIXEL, CHANGE)
    await guard.restore(PIXEL)
    assert await fake_adb.display_settings(PIXEL) == before


async def test_restore_keeps_an_override_the_phone_already_had(
    fake_adb: FakeAdbClient, tmp_path: Path
) -> None:
    await fake_adb.set_display_size(PIXEL, DisplaySize(width=900, height=2000))
    await fake_adb.set_density(PIXEL, 400)
    before = await fake_adb.display_settings(PIXEL)
    guard = _guard(fake_adb, tmp_path)
    await guard.apply(PIXEL, CHANGE)
    await guard.restore(PIXEL)
    assert await fake_adb.display_settings(PIXEL) == before


async def test_second_change_does_not_overwrite_the_original(
    fake_adb: FakeAdbClient, tmp_path: Path
) -> None:
    before = await fake_adb.display_settings(PIXEL)
    guard = _guard(fake_adb, tmp_path)
    await guard.apply(PIXEL, CHANGE)
    await guard.apply(PIXEL, DisplayChange(font_scale=2.0))
    assert (await fake_adb.display_settings(PIXEL)).font_scale == 2.0
    await guard.restore(PIXEL)
    assert await fake_adb.display_settings(PIXEL) == before


async def test_restore_after_a_process_crash_uses_the_journal(
    fake_adb: FakeAdbClient, tmp_path: Path
) -> None:
    before = await fake_adb.display_settings(PIXEL)
    await _guard(fake_adb, tmp_path).apply(PIXEL, CHANGE)
    restarted = _guard(fake_adb, tmp_path)
    assert await restarted.restore_pending() == [PIXEL]
    assert await fake_adb.display_settings(PIXEL) == before


async def test_restore_pending_covers_every_phone_and_clears_the_journal(
    fake_adb: FakeAdbClient, tmp_path: Path
) -> None:
    originals = {s: await fake_adb.display_settings(s) for s in (PIXEL, GALAXY)}
    guard = _guard(fake_adb, tmp_path)
    await guard.apply(PIXEL, CHANGE)
    await guard.apply(GALAXY, DisplayChange(density=300))
    assert sorted(await _guard(fake_adb, tmp_path).restore_pending()) == sorted([PIXEL, GALAXY])
    for serial, original in originals.items():
        assert await fake_adb.display_settings(serial) == original
    assert await _guard(fake_adb, tmp_path).restore_pending() == []


async def test_restore_without_a_change_is_a_no_op(fake_adb: FakeAdbClient, tmp_path: Path) -> None:
    before = await fake_adb.display_settings(PIXEL)
    await _guard(fake_adb, tmp_path).restore(PIXEL)
    assert await fake_adb.display_settings(PIXEL) == before


async def test_a_change_that_fails_midway_is_still_undone_by_restore(tmp_path: Path) -> None:
    adb = _FlakyDensity(devices_l="", phones={PIXEL: load_phone("pixel_7")}, apk_packages={})
    before = await adb.display_settings(PIXEL)
    guard = _guard(adb, tmp_path)
    with pytest.raises(AdbCommandFailed):
        await guard.apply(PIXEL, CHANGE)
    assert (await adb.display_settings(PIXEL)).override_size == SMALL
    await guard.restore(PIXEL)
    assert await adb.display_settings(PIXEL) == before


async def test_failed_restore_keeps_the_journal_so_it_can_be_retried(tmp_path: Path) -> None:
    adb = _FlakyDensity(devices_l="", phones={PIXEL: load_phone("pixel_7")}, apk_packages={})
    adb.failures_left = 0
    before = await adb.display_settings(PIXEL)
    guard = _guard(adb, tmp_path)
    await guard.apply(PIXEL, CHANGE)
    adb.failures_left = 1
    with pytest.raises(DisplayRestoreError) as raised:
        await guard.restore(PIXEL)
    assert raised.value.details["serial"] == PIXEL
    await guard.restore(PIXEL)
    assert await adb.display_settings(PIXEL) == before


async def test_one_failing_phone_does_not_stop_the_others_from_being_restored(
    fake_adb: FakeAdbClient, tmp_path: Path
) -> None:
    before = await fake_adb.display_settings(GALAXY)
    guard = _guard(fake_adb, tmp_path)
    await guard.apply(PIXEL, CHANGE)
    await guard.apply(GALAXY, CHANGE)
    fake_adb.phones[PIXEL].online = False
    with pytest.raises(DisplayRestoreError):
        await guard.restore_pending()
    assert await fake_adb.display_settings(GALAXY) == before
    fake_adb.phones[PIXEL].online = True
    assert await guard.restore_pending() == [PIXEL]


async def test_unreadable_journal_is_reported_not_skipped(
    fake_adb: FakeAdbClient, tmp_path: Path
) -> None:
    guard = _guard(fake_adb, tmp_path)
    await guard.apply(PIXEL, CHANGE)
    (journal,) = (tmp_path / "display-journal").glob("*.json")
    journal.write_text("{not json")
    with pytest.raises(DisplayRestoreError, match=journal.name):
        await guard.restore_pending()


async def test_journal_that_is_a_symlink_is_refused(
    fake_adb: FakeAdbClient, tmp_path: Path
) -> None:
    guard = _guard(fake_adb, tmp_path)
    await guard.apply(PIXEL, CHANGE)
    (journal,) = (tmp_path / "display-journal").glob("*.json")
    secret = tmp_path / "elsewhere.json"
    secret.write_text(journal.read_text())
    journal.unlink()
    journal.symlink_to(secret)
    with pytest.raises(DisplayRestoreError):
        await guard.restore_pending()


@pytest.mark.parametrize(
    "fields",
    [
        {},
        {"density": 0},
        {"density": 5000},
        {"font_scale": 0},
        {"font_scale": 9.0},
        {"size": {"width": 0, "height": 100}},
        {"size": {"width": 100000, "height": 100}},
    ],
)
def test_implausible_changes_are_rejected(fields: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        DisplayChange.model_validate(fields)


async def test_old_journal_from_a_crashed_process_keeps_the_old_original(
    fake_adb: FakeAdbClient, tmp_path: Path
) -> None:
    before = await fake_adb.display_settings(PIXEL)
    await _guard(fake_adb, tmp_path).apply(PIXEL, CHANGE)
    await _guard(fake_adb, tmp_path).apply(PIXEL, DisplayChange(font_scale=2.0))
    await _guard(fake_adb, tmp_path).restore(PIXEL)
    assert await fake_adb.display_settings(PIXEL) == before


async def test_journal_under_another_serials_name_is_rejected(
    fake_adb: FakeAdbClient, tmp_path: Path
) -> None:
    guard = _guard(fake_adb, tmp_path)
    await guard.apply(PIXEL, CHANGE)
    await guard.apply(GALAXY, CHANGE)
    pixel_journal = guard._journal_path(PIXEL)
    pixel_journal.write_text(guard._journal_path(GALAXY).read_text())
    pixel_changed = await fake_adb.display_settings(PIXEL)
    with pytest.raises(DisplayRestoreError):
        await guard.restore_pending()
    assert await fake_adb.display_settings(PIXEL) == pixel_changed
    assert (await fake_adb.display_settings(GALAXY)).override_size is None


@pytest.mark.parametrize(
    "tamper",
    [
        lambda d: d["original"].update(physical_density=100000, override_density=100000),
        lambda d: d["original"].update(font_scale=50.0),
        lambda d: d["original"].update(override_size={"width": 99999, "height": 10}),
    ],
)
async def test_journal_with_out_of_range_values_is_rejected(
    fake_adb: FakeAdbClient, tmp_path: Path, tamper: Callable[[dict[str, Any]], None]
) -> None:
    guard = _guard(fake_adb, tmp_path)
    await guard.apply(PIXEL, CHANGE)
    (journal,) = (tmp_path / "display-journal").glob("*.json")
    content = json.loads(journal.read_text())
    tamper(content)
    journal.write_text(json.dumps(content))
    changed = await fake_adb.display_settings(PIXEL)
    with pytest.raises(DisplayRestoreError):
        await guard.restore_pending()
    assert await fake_adb.display_settings(PIXEL) == changed


async def test_symlinked_journal_directory_is_refused(
    fake_adb: FakeAdbClient, tmp_path: Path
) -> None:
    target = tmp_path / "elsewhere"
    target.mkdir(mode=0o700)
    (tmp_path / "display-journal").symlink_to(target)
    with pytest.raises(DisplayRestoreError, match="symlink"):
        await _guard(fake_adb, tmp_path).apply(PIXEL, CHANGE)
    assert list(target.iterdir()) == []


async def test_journal_directory_with_loose_permissions_is_refused(
    fake_adb: FakeAdbClient, tmp_path: Path
) -> None:
    directory = tmp_path / "display-journal"
    directory.mkdir(mode=0o755)
    directory.chmod(0o755)
    with pytest.raises(DisplayRestoreError, match="0o700"):
        await _guard(fake_adb, tmp_path).apply(PIXEL, CHANGE)
    assert (await fake_adb.display_settings(PIXEL)).override_size is None


async def test_restore_pending_refuses_an_unsafe_directory(
    fake_adb: FakeAdbClient, tmp_path: Path
) -> None:
    directory = tmp_path / "display-journal"
    directory.mkdir()
    directory.chmod(0o777)
    with pytest.raises(DisplayRestoreError):
        await _guard(fake_adb, tmp_path).restore_pending()
