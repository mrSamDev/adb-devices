from __future__ import annotations

import io
from pathlib import Path

import pytest
import structlog

from devicefarm import __main__ as entry

pytestmark = pytest.mark.unit


def test_log_lines_go_to_the_given_stream_and_never_to_stdout(
    capsys: pytest.CaptureFixture[str],
) -> None:
    stream = io.StringIO()
    entry.configure_logging(stream)

    structlog.get_logger().warning("adb_listing_entry_rejected", entry="x")

    assert "adb_listing_entry_rejected" in stream.getvalue()
    assert capsys.readouterr().out == ""


def test_a_missing_config_file_exits_2_with_a_message_on_stderr(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status = entry.main(["mcp", "--config", str(tmp_path / "absent.toml")])

    captured = capsys.readouterr()
    assert status == 2
    assert "cannot read" in captured.err
    assert captured.out == ""


def test_the_mcp_command_requires_a_config_path() -> None:
    with pytest.raises(SystemExit) as caught:
        entry.main(["mcp"])
    assert caught.value.code == 2


def test_the_serve_command_requires_a_config_path() -> None:
    with pytest.raises(SystemExit) as caught:
        entry.main(["serve"])
    assert caught.value.code == 2


def test_serve_refuses_a_public_address_before_reading_the_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status = entry.main(["serve", "--config", str(tmp_path / "absent.toml"), "--host", "0.0.0.0"])  # noqa: S104  # the refused value under test

    captured = capsys.readouterr()
    assert status == 2
    assert "0.0.0.0" in captured.err  # noqa: S104  # asserting the refused value
    assert "cannot read" not in captured.err


def test_a_missing_config_file_for_serve_exits_2(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status = entry.main(["serve", "--config", str(tmp_path / "absent.toml")])

    assert status == 2
    assert "cannot read" in capsys.readouterr().err
