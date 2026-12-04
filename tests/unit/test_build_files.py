import hashlib
import os
from pathlib import Path

import pytest

from devicefarm.build import files
from devicefarm.build.files import copy_regular, read_regular, require_exact_files
from devicefarm.contracts.errors import BuildFailed

pytestmark = pytest.mark.unit


def test_copy_returns_sha256_of_the_bytes_copied(tmp_path: Path) -> None:
    source = tmp_path / "src"
    source.write_bytes(b"x" * 3_000_000)
    assert (
        copy_regular(source, tmp_path / "dst", 10_000_000)
        == hashlib.sha256(b"x" * 3_000_000).hexdigest()
    )
    assert (tmp_path / "dst").read_bytes() == b"x" * 3_000_000


def test_copy_refuses_a_symlink_source(tmp_path: Path) -> None:
    secret = tmp_path / "secret"
    secret.write_text("s")
    (tmp_path / "link").symlink_to(secret)
    with pytest.raises(BuildFailed):
        copy_regular(tmp_path / "link", tmp_path / "dst", 100)
    assert not (tmp_path / "dst").exists()


def test_copy_refuses_a_fifo_without_blocking(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(BuildFailed):
        copy_regular(tmp_path / "pipe", tmp_path / "dst", 100)


def test_copy_refuses_a_hardlinked_source(tmp_path: Path) -> None:
    (tmp_path / "a").write_text("a")
    os.link(tmp_path / "a", tmp_path / "b")
    with pytest.raises(BuildFailed):
        copy_regular(tmp_path / "b", tmp_path / "dst", 100)


def test_copy_refuses_oversize_and_existing_target(tmp_path: Path) -> None:
    (tmp_path / "a").write_bytes(b"123456")
    with pytest.raises(BuildFailed):
        copy_regular(tmp_path / "a", tmp_path / "dst", 5)
    (tmp_path / "dst").write_text("old")
    with pytest.raises(BuildFailed):
        copy_regular(tmp_path / "a", tmp_path / "dst", 100)
    assert (tmp_path / "dst").read_text() == "old"


def test_read_regular_refuses_symlink(tmp_path: Path) -> None:
    (tmp_path / "t").write_text("x")
    (tmp_path / "l").symlink_to(tmp_path / "t")
    with pytest.raises(BuildFailed):
        read_regular(tmp_path / "l", 100)


def test_exact_files_rejects_total_size_over_cap(tmp_path: Path) -> None:
    (tmp_path / "a").write_bytes(b"123")
    (tmp_path / "b").write_bytes(b"456")
    require_exact_files(tmp_path, ("a", "b"), 6)
    with pytest.raises(BuildFailed):
        require_exact_files(tmp_path, ("a", "b"), 5)


def test_copy_fails_and_cleans_up_when_the_file_grows_past_the_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "src"
    source.write_bytes(b"x" * 10)
    # Simulates a file that passed the size check at open and kept being appended to.
    real_open = files._open_regular
    monkeypatch.setattr(
        files, "_open_regular", lambda path, _max, dir_fd=None: real_open(path, 100, dir_fd)
    )
    with pytest.raises(BuildFailed):
        copy_regular(source, tmp_path / "dst", 5)
    assert not (tmp_path / "dst").exists()


@pytest.mark.parametrize("relative", [".", ""])
def test_source_that_is_the_root_itself_is_a_typed_error(tmp_path: Path, relative: str) -> None:
    with pytest.raises(BuildFailed):
        copy_regular(tmp_path / relative, tmp_path / "dst", 100, source_root=tmp_path)
