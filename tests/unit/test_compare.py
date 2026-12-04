from __future__ import annotations

import struct
import zlib
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from devicefarm.contracts.models import Bounds
from devicefarm.diagnostics.compare import (
    MAX_SIDE_PX,
    ImageTooLargeError,
    ImageUndecodableError,
    InvalidComparisonError,
    MaskSpec,
    ScreenshotSizeMismatchError,
    compare_screenshots,
)

pytestmark = pytest.mark.unit

WIDTH, HEIGHT, STATUS_BAR = 100, 200, 20
MASK = MaskSpec(status_bar_px=STATUS_BAR)
# The tests draw into a synthetic screen: grey body, status bar with a "clock" at the left
# and a "battery" at the right.
CLOCK = (4, 4, 30, 14)
BATTERY = (80, 4, 96, 14)


def _screen(*, clock: str = "black", battery: str = "green", body: str = "#dddddd") -> Image.Image:
    image = Image.new("RGB", (WIDTH, HEIGHT), body)
    draw = ImageDraw.Draw(image)
    draw.rectangle((0, 0, WIDTH, STATUS_BAR - 1), fill="white")
    draw.rectangle(CLOCK, fill=clock)
    draw.rectangle(BATTERY, fill=battery)
    return image


def _png(image: Image.Image) -> bytes:
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def test_identical_screens_do_not_differ() -> None:
    diff = compare_screenshots(_png(_screen()), _png(_screen()), MASK)
    assert diff.changed_pixels == 0
    assert diff.changed_area is None


def test_clock_and_battery_changes_are_ignored() -> None:
    before = _png(_screen(clock="black", battery="green"))
    after = _png(_screen(clock="#444444", battery="red"))
    assert compare_screenshots(before, after, MASK).changed_pixels == 0


def test_without_status_bar_mask_the_clock_change_is_seen() -> None:
    before = _png(_screen(clock="black"))
    after = _png(_screen(clock="#444444"))
    diff = compare_screenshots(before, after, MaskSpec(status_bar_px=0))
    assert diff.changed_area == Bounds(left=4, top=4, right=31, bottom=15)


def test_body_change_is_reported_with_its_bounding_box() -> None:
    after = _screen()
    ImageDraw.Draw(after).rectangle((10, 50, 19, 59), fill="red")
    diff = compare_screenshots(_png(_screen()), _png(after), MASK)
    assert diff.changed_pixels == 100
    assert diff.changed_area == Bounds(left=10, top=50, right=20, bottom=60)
    assert diff.compared_pixels == WIDTH * (HEIGHT - STATUS_BAR)


def test_dynamic_region_is_ignored_but_the_rest_is_not() -> None:
    after = _screen()
    draw = ImageDraw.Draw(after)
    draw.rectangle((10, 50, 19, 59), fill="red")
    draw.rectangle((60, 150, 69, 159), fill="blue")
    mask = MaskSpec(
        status_bar_px=STATUS_BAR, regions=(Bounds(left=0, top=40, right=40, bottom=70),)
    )
    diff = compare_screenshots(_png(_screen()), _png(after), mask)
    assert diff.changed_area == Bounds(left=60, top=150, right=70, bottom=160)


def test_difference_within_tolerance_is_ignored() -> None:
    before = _png(_screen(body="#dddddd"))
    after = _png(_screen(body="#dedddd"))
    assert compare_screenshots(before, after, MASK, tolerance=1).changed_pixels == 0
    assert compare_screenshots(before, after, MASK).changed_pixels > 0


def test_size_mismatch_raises_with_both_sizes() -> None:
    other = Image.new("RGB", (WIDTH, HEIGHT + 1))
    with pytest.raises(ScreenshotSizeMismatchError) as err:
        compare_screenshots(_png(_screen()), _png(other), MASK)
    assert err.value.details["before"] == f"{WIDTH}x{HEIGHT}"
    assert err.value.details["after"] == f"{WIDTH}x{HEIGHT + 1}"


def test_non_png_bytes_raise_a_typed_error() -> None:
    with pytest.raises(ImageUndecodableError):
        compare_screenshots(b"not an image", _png(_screen()), MASK)


def test_mask_covering_everything_compares_nothing() -> None:
    full = MaskSpec(status_bar_px=HEIGHT)
    diff = compare_screenshots(_png(_screen()), _png(_screen(body="red")), full)
    assert (diff.compared_pixels, diff.changed_pixels) == (0, 0)


def test_negative_status_bar_is_rejected() -> None:
    with pytest.raises(InvalidComparisonError, match="status_bar_px"):
        MaskSpec(status_bar_px=-1)


def test_recorded_screencap_compares_equal_to_itself() -> None:
    png = (Path(__file__).parents[1] / "fixtures" / "adb" / "screencap.png").read_bytes()
    assert compare_screenshots(png, png, MaskSpec(status_bar_px=1)).changed_pixels == 0


def test_image_wider_than_the_limit_is_refused_before_pixels_are_loaded() -> None:
    wide = _png(Image.new("RGB", (MAX_SIDE_PX + 1, 1)))
    with pytest.raises(ImageTooLargeError) as err:
        compare_screenshots(wide, wide, MaskSpec(status_bar_px=0))
    assert err.value.details["width"] == MAX_SIDE_PX + 1


def test_decompression_bomb_header_is_a_typed_error() -> None:
    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))

    header = struct.pack(">IIBBBBB", 100_000, 100_000, 8, 2, 0, 0, 0)
    bomb = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IEND", b"")
    with pytest.raises((ImageUndecodableError, ImageTooLargeError)):
        compare_screenshots(bomb, bomb, MaskSpec(status_bar_px=0))


def test_non_png_format_is_refused() -> None:
    buffer = BytesIO()
    _screen().save(buffer, format="BMP")
    with pytest.raises(ImageUndecodableError):
        compare_screenshots(buffer.getvalue(), _png(_screen()), MASK)


@pytest.mark.parametrize(
    "region",
    [
        Bounds(left=50, top=10, right=40, bottom=20),
        Bounds(left=0, top=0, right=WIDTH + 1, bottom=10),
        Bounds(left=0, top=0, right=10, bottom=HEIGHT + 1),
    ],
)
def test_invalid_mask_region_is_a_typed_error(region: Bounds) -> None:
    mask = MaskSpec(status_bar_px=0, regions=(region,))
    with pytest.raises(InvalidComparisonError):
        compare_screenshots(_png(_screen()), _png(_screen()), mask)


@pytest.mark.parametrize("tolerance", [-1, 256])
def test_tolerance_outside_byte_range_is_rejected(tolerance: int) -> None:
    with pytest.raises(InvalidComparisonError):
        compare_screenshots(_png(_screen()), _png(_screen()), MASK, tolerance=tolerance)


def test_status_bar_taller_than_the_screen_is_rejected() -> None:
    with pytest.raises(InvalidComparisonError):
        compare_screenshots(_png(_screen()), _png(_screen()), MaskSpec(status_bar_px=HEIGHT + 1))


def test_oversized_text_chunks_are_a_typed_error() -> None:
    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))

    header = chunk(b"IHDR", struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0))
    text = b"".join(chunk(b"tEXt", b"k\x00" + b"v" * 60_000) for _ in range(2000))
    idat = chunk(b"IDAT", zlib.compress(b"\x00\x00\x00\x00"))
    bomb = b"\x89PNG\r\n\x1a\n" + header + text + idat + chunk(b"IEND", b"")
    with pytest.raises(ImageUndecodableError):
        compare_screenshots(bomb, bomb, MaskSpec(status_bar_px=0))


def test_corrupt_zlib_stream_is_a_typed_error() -> None:
    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))

    header = chunk(b"IHDR", struct.pack(">IIBBBBB", 4, 4, 8, 2, 0, 0, 0))
    broken = (
        b"\x89PNG\r\n\x1a\n" + header + chunk(b"IDAT", b"not a zlib stream") + chunk(b"IEND", b"")
    )
    with pytest.raises(ImageUndecodableError):
        compare_screenshots(broken, _png(_screen()), MASK)
