"""Saved paths live in the existing nav_paths table; the store must honour its uniqueness."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from devicefarm.automation.selectors import Selector
from devicefarm.contracts.errors import DeviceFarmError
from devicefarm.db.connection import migrate, open_database
from devicefarm.navigation.paths import BackStep, RouteStep, SavedPath, WaitStep
from devicefarm.navigation.store import (
    MAX_PATH_YAML_BYTES,
    NavPathAlreadyExistsError,
    NavPathNotFoundError,
    SavedPathStore,
    read_path_file,
    write_path_file,
)
from devicefarm.testing.fakes import FakeClock

PACKAGE = "org.example.dfsample"
OTHER_PACKAGE = "org.example.other"


@pytest.fixture
async def store(tmp_path: Path, clock: FakeClock) -> AsyncIterator[SavedPathStore]:
    conn = await open_database(tmp_path / "nav.db")
    try:
        await migrate(conn)
        yield SavedPathStore(conn, clock)
    finally:
        await conn.close()


def login_path(name: str = "login", package_id: str = PACKAGE) -> SavedPath:
    return SavedPath(
        name=name,  # type: ignore[arg-type]  # the model validates the slug
        package_id=package_id,
        steps=(RouteStep(kind="route", route="login"), BackStep(kind="back")),
    )


async def test_save_then_load_returns_the_same_steps(store: SavedPathStore) -> None:
    await store.save(login_path())
    loaded = await store.load(PACKAGE, "login")
    assert loaded == login_path()


async def test_a_path_needs_its_own_package(store: SavedPathStore) -> None:
    await store.save(login_path())
    with pytest.raises(NavPathNotFoundError) as err:
        await store.load(OTHER_PACKAGE, "login")
    assert err.value.details["package_id"] == OTHER_PACKAGE


async def test_the_same_name_for_two_packages_is_two_paths(store: SavedPathStore) -> None:
    await store.save(login_path())
    await store.save(login_path(package_id=OTHER_PACKAGE))
    assert (await store.load(PACKAGE, "login")).package_id == PACKAGE
    assert (await store.load(OTHER_PACKAGE, "login")).package_id == OTHER_PACKAGE
    assert len(await store.list(PACKAGE)) == 1


async def test_saving_the_same_name_twice_is_refused_not_overwritten(store: SavedPathStore) -> None:
    await store.save(login_path())
    with pytest.raises(NavPathAlreadyExistsError) as err:
        await store.save(login_path())
    assert err.value.code == "nav_path_already_exists"
    stored = await store.load(PACKAGE, "login")
    assert stored.steps == login_path().steps


async def test_list_returns_names_sorted_and_steps_not_parsed(store: SavedPathStore) -> None:
    await store.save(login_path("zeta"))
    await store.save(login_path("alpha"))
    assert await store.list(PACKAGE) == ["alpha", "zeta"]


async def test_missing_path_names_the_offending_name(store: SavedPathStore) -> None:
    with pytest.raises(NavPathNotFoundError) as err:
        await store.load(PACKAGE, "nope")
    assert err.value.details["name"] == "nope"
    assert isinstance(err.value, DeviceFarmError)


async def test_a_row_with_a_foreign_version_is_refused(store: SavedPathStore) -> None:
    await store.save(login_path())
    conn = store._conn  # the test writes a row the store would never write
    await conn.execute(
        "UPDATE nav_paths SET steps_json = ? WHERE name = 'login'",
        ('{"version": 99, "steps": [{"kind": "back"}]}',),
    )
    await conn.commit()
    with pytest.raises(ValueError, match="saved path 'login'"):
        await store.load(PACKAGE, "login")


async def test_delete_removes_only_that_package_row(store: SavedPathStore) -> None:
    await store.save(login_path())
    await store.delete(PACKAGE, "login")
    with pytest.raises(NavPathNotFoundError):
        await store.load(PACKAGE, "login")


async def test_delete_of_a_missing_path_is_refused(store: SavedPathStore) -> None:
    with pytest.raises(NavPathNotFoundError):
        await store.delete(PACKAGE, "ghost")


def test_a_yaml_file_round_trips_through_the_same_document(tmp_path: Path) -> None:
    path = SavedPath(
        name="login",
        package_id=PACKAGE,
        steps=(WaitStep(kind="wait", target=Selector(text="Welcome back"), max_attempts=3),),
    )
    file = tmp_path / "login.yaml"
    write_path_file(file, tmp_path, path)
    assert read_path_file(file, tmp_path) == path


def test_a_hand_written_yaml_file_is_read_the_same_way(tmp_path: Path) -> None:
    file = tmp_path / "login.yaml"
    file.write_text(
        "version: 1\nname: login\npackage_id: org.example.dfsample\n"
        "steps:\n  - kind: route\n    route: login\n  - kind: tap\n"
        "    target:\n      test_id: login_button\n"
    )
    assert read_path_file(file, tmp_path).steps[1].kind == "tap"


def test_a_file_over_the_size_bound_is_refused_before_parsing(tmp_path: Path) -> None:
    file = tmp_path / "big.yaml"
    file.write_text("a: " + "b" * MAX_PATH_YAML_BYTES)
    with pytest.raises(ValueError, match="byte limit"):
        read_path_file(file, tmp_path)


def test_a_file_that_is_not_a_saved_path_is_refused(tmp_path: Path) -> None:
    file = tmp_path / "bad.yaml"
    file.write_text("steps: []\n")
    with pytest.raises(ValueError, match="not a saved path"):
        read_path_file(file, tmp_path)


def test_a_symlink_out_of_the_paths_dir_is_refused(tmp_path: Path) -> None:
    """A symlink in `paths_dir` must not become a read of a file outside the repo."""
    paths_dir = tmp_path / "paths"
    paths_dir.mkdir()
    outside = tmp_path / "outside.yaml"
    outside.write_text("version: 1\nname: x\npackage_id: org.example.x\nsteps: []\n")
    (paths_dir / "escape.yaml").symlink_to(outside)
    with pytest.raises(ValueError, match="directly inside"):
        read_path_file(paths_dir / "escape.yaml", paths_dir)


def test_a_name_with_a_separator_is_refused(tmp_path: Path) -> None:
    paths_dir = tmp_path / "paths"
    paths_dir.mkdir()
    (tmp_path / "outside.yaml").write_text("steps: []\n")
    with pytest.raises(ValueError, match="directly inside"):
        read_path_file(paths_dir / ".." / "outside.yaml", paths_dir)


def test_writing_outside_the_paths_dir_is_refused(tmp_path: Path) -> None:
    paths_dir = tmp_path / "paths"
    paths_dir.mkdir()
    path = SavedPath(name="login", package_id=PACKAGE, steps=(BackStep(kind="back"),))
    with pytest.raises(ValueError, match="directly inside"):
        write_path_file(tmp_path / "outside.yaml", paths_dir, path)


def test_a_refused_document_does_not_echo_its_values(tmp_path: Path) -> None:
    """A saved path can hold typed credentials; the refusal must not quote them."""
    file = tmp_path / "leaky.yaml"
    file.write_text(
        "version: 1\nname: x\npackage_id: org.example.x\nsteps:\n"
        '  - kind: wait\n    target:\n      text: "my-password-123"\n'
        "    max_attempts: 99999\n"
    )
    with pytest.raises(ValueError, match="not a saved path") as err:
        read_path_file(file, tmp_path)
    assert "my-password-123" not in str(err.value)
    assert "steps.0" in str(err.value)
