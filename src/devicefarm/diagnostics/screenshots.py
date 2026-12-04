"""Crop a device screenshot to one element, so evidence shows only what matters."""

from __future__ import annotations

import zlib
from io import BytesIO
from typing import ClassVar

from PIL import Image, UnidentifiedImageError

from devicefarm.contracts.errors import DeviceFarmError
from devicefarm.contracts.models import Bounds
from devicefarm.diagnostics.compare import MAX_SIDE_PX, ImageTooLargeError, ImageUndecodableError


class CropOutsideScreenError(DeviceFarmError):
    """The crop area is empty or lies entirely outside the screenshot."""

    code: ClassVar[str] = "crop_outside_screen"


def crop_screenshot(png: bytes, area: Bounds) -> bytes:
    """Return a PNG of `area`, clipped to the screenshot.

    An element partly scrolled off screen is cropped to its visible part. Decoding goes
    through the size-bounded decoder shared with screenshot comparison.

    Raises:
        ImageUndecodableError: `png` is not a decodable PNG.
        ImageTooLargeError: A side exceeds the decoder's limit.
        CropOutsideScreenError: Nothing of `area` is on the screen.
    """
    image = _decode(png)
    visible = (area.left, area.top, min(area.right, image.width), min(area.bottom, image.height))
    if visible[0] >= visible[2] or visible[1] >= visible[3]:
        raise CropOutsideScreenError(
            f"crop area [{area.left},{area.top}][{area.right},{area.bottom}] has no pixels on the "
            f"{image.width}x{image.height} screen; the element may be off screen or empty",
            {"width": image.width, "height": image.height},
        )
    buffer = BytesIO()
    image.crop(visible).save(buffer, format="PNG")
    return buffer.getvalue()


def _decode(png: bytes) -> Image.Image:
    # Same limits as screenshot comparison: PNG only, side checked from the header.
    try:
        with Image.open(BytesIO(png), formats=("PNG",)) as image:
            if max(image.size) > MAX_SIDE_PX:
                raise ImageTooLargeError(
                    f"the screenshot is {image.width}x{image.height}; "
                    f"the limit is {MAX_SIDE_PX} pixels per side",
                    {"width": image.width, "height": image.height},
                )
            return image.convert("RGB")
    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        SyntaxError,
        zlib.error,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as err:
        raise ImageUndecodableError("the screenshot is not a decodable PNG") from err
