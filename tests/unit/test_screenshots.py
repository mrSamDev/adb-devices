from __future__ import annotations

import struct
import zlib
from io import BytesIO

import pytest
from PIL import Image

from devicefarm.contracts.models import Bounds
from devicefarm.diagnostics.compare import MAX_SIDE_PX, ImageTooLargeError, ImageUndecodableError
from devicefarm.diagnostics.screenshots import CropOutsideScreenError, crop_screenshot

pytestmark = pytest.mark.unit

WIDTH, HEIGHT = 120, 200
RED, BLUE = (255, 0, 0), (0, 0, 255)


def _screen() -> bytes:
    image = Image.new("RGB", (WIDTH, HEIGHT), BLUE)
    image.paste(RED, (20, 40, 60, 90))
    buffer = BytesIO()
    image.save(buffer, format="PNG")
    return buffer.getvalue()


def _open(png: bytes) -> Image.Image:
    return Image.open(BytesIO(png)).convert("RGB")


def test_crop_returns_exactly_the_element_pixels() -> None:
    cropped = _open(crop_screenshot(_screen(), Bounds(left=20, top=40, right=60, bottom=90)))
    assert cropped.size == (40, 50)
    assert cropped.getcolors() == [(40 * 50, RED)]


def test_crop_excludes_pixels_outside_the_element() -> None:
    cropped = _open(crop_screenshot(_screen(), Bounds(left=0, top=0, right=20, bottom=40)))
    assert cropped.getcolors() == [(20 * 40, BLUE)]


def test_element_hanging_off_the_screen_is_clipped_to_it() -> None:
    cropped = _open(crop_screenshot(_screen(), Bounds(left=100, top=150, right=500, bottom=900)))
    assert cropped.size == (WIDTH - 100, HEIGHT - 150)


@pytest.mark.parametrize(
    "area",
    [
        Bounds(left=10, top=10, right=10, bottom=50),
        Bounds(left=10, top=10, right=50, bottom=10),
        Bounds(left=WIDTH, top=0, right=WIDTH + 10, bottom=50),
        Bounds(left=0, top=HEIGHT + 5, right=50, bottom=HEIGHT + 50),
    ],
)
def test_empty_or_off_screen_area_is_rejected(area: Bounds) -> None:
    with pytest.raises(CropOutsideScreenError) as raised:
        crop_screenshot(_screen(), area)
    assert raised.value.details["width"] == WIDTH


def test_non_png_bytes_are_a_typed_error() -> None:
    with pytest.raises(ImageUndecodableError):
        crop_screenshot(b"not a png", Bounds(left=0, top=0, right=1, bottom=1))


def test_oversized_image_is_refused() -> None:
    buffer = BytesIO()
    Image.new("RGB", (MAX_SIDE_PX + 1, 1)).save(buffer, format="PNG")
    with pytest.raises(ImageTooLargeError):
        crop_screenshot(buffer.getvalue(), Bounds(left=0, top=0, right=1, bottom=1))


def test_decompression_bomb_header_is_a_typed_error() -> None:
    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))

    header = struct.pack(">IIBBBBB", 100_000, 100_000, 8, 2, 0, 0, 0)
    bomb = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IEND", b"")
    with pytest.raises((ImageUndecodableError, ImageTooLargeError)):
        crop_screenshot(bomb, Bounds(left=0, top=0, right=1, bottom=1))
