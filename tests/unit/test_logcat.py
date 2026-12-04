from __future__ import annotations

from datetime import UTC, datetime

import pytest

from devicefarm.diagnostics.logcat import capture_logcat, window_logcat
from devicefarm.testing.fakes import FakeAdbClient
from tests.conftest import SERIALS

pytestmark = pytest.mark.unit

SAMPLE = """\
12-04 10:15:01.000  1  1 I Alpha: one
12-04 10:15:02.000  1  1 D Beta: two
12-04 10:15:03.000  1  1 E Alpha: three
12-04 10:15:04.000  1  1 I Gamma: four a@b.example
"""


def test_tag_filter_keeps_only_listed_tags() -> None:
    window = window_logcat(SAMPLE, tags={"Alpha"}, max_bytes=10_000)
    assert [line.split(": ")[1] for line in window.text.splitlines()] == ["one", "three"]
    assert not window.truncated


def test_no_tag_filter_keeps_everything() -> None:
    assert len(window_logcat(SAMPLE, tags=None, max_bytes=10_000).text.splitlines()) == 4


def test_cap_keeps_the_newest_whole_lines() -> None:
    plain = "\n".join(SAMPLE.splitlines()[:3])
    line_len = len(plain.splitlines()[0]) + 1
    window = window_logcat(plain, tags=None, max_bytes=line_len * 2 + 5)
    assert window.truncated
    assert [line.split(": ")[1] for line in window.text.splitlines()] == ["two", "three"]


def test_cap_smaller_than_one_line_yields_empty_truncated_window() -> None:
    window = window_logcat(SAMPLE, tags=None, max_bytes=5)
    assert window.text == ""
    assert window.truncated


def test_window_is_redacted_before_the_cap_applies() -> None:
    assert "a@b.example" not in window_logcat(SAMPLE, tags=None, max_bytes=10_000).text


def test_non_log_lines_are_dropped_when_filtering_by_tag() -> None:
    window = window_logcat("--------- beginning of main\n" + SAMPLE, tags={"Beta"}, max_bytes=999)
    assert window.text.splitlines() == ["12-04 10:15:02.000  1  1 D Beta: two"]


def test_nonpositive_cap_is_rejected() -> None:
    with pytest.raises(ValueError, match="max_bytes"):
        window_logcat(SAMPLE, tags=None, max_bytes=0)


async def test_capture_reads_from_the_device(fake_adb: FakeAdbClient) -> None:
    window = await capture_logcat(
        fake_adb, SERIALS["pixel_7"], datetime(2026, 12, 4, tzinfo=UTC), {"AndroidRuntime"}, 10_000
    )
    assert "FATAL EXCEPTION" in window.text
    assert "ActivityManager" not in window.text


def test_truncated_is_false_when_redaction_would_have_merged_lines() -> None:
    text = "12-04 10:15:01.000  1  1 I A: password=\n12-04 10:15:02.000  1  1 I A: next\n"
    window = window_logcat(text, tags=None, max_bytes=10_000)
    assert len(window.text.splitlines()) == 2
    assert not window.truncated


def test_private_key_block_spanning_lines_is_removed() -> None:
    begin = "-----BEGIN " + "PRIVATE KEY-----"
    end = "-----END " + "PRIVATE KEY-----"
    text = "\n".join(
        f"12-04 10:15:0{i}.000  1  1 I A: {body}"
        for i, body in enumerate([begin, "SYNTHbody", end, "after"])
    )
    window = window_logcat(text, tags=None, max_bytes=10_000)
    assert "SYNTHbody" not in window.text
    assert window.text.splitlines()[-1].endswith("after")
