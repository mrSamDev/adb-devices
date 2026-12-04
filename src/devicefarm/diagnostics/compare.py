"""Before/after screenshot comparison that ignores volatile screen regions.

The status bar carries the clock and battery icon and changes between any two captures,
so it is masked by height; app-specific moving content (ads, timestamps) is masked with
explicit regions. Pillow is used only to decode PNGs and difference them.
"""

from __future__ import annotations

import zlib
from dataclasses import dataclass
from io import BytesIO
from typing import ClassVar, Final

from PIL import Image, ImageChops, ImageDraw, UnidentifiedImageError

from devicefarm.contracts.errors import DeviceFarmError
from devicefarm.contracts.models import Bounds

# Checked from the header, before any pixel buffer is allocated.
MAX_SIDE_PX: Final = 4096
MAX_TOLERANCE: Final = 255


class ScreenshotSizeMismatchError(DeviceFarmError):
    """The screenshots differ in size, so the device rotated or its display changed."""

    code: ClassVar[str] = "screenshot_size_mismatch"


class ImageTooLargeError(DeviceFarmError):
    """An image side exceeds `MAX_SIDE_PX`; screenshots from real phones are far smaller."""

    code: ClassVar[str] = "image_too_large"


class InvalidComparisonError(DeviceFarmError):
    """The mask or tolerance is outside what the screenshots allow."""

    code: ClassVar[str] = "invalid_comparison"


class ImageUndecodableError(DeviceFarmError):
    """The bytes are not a decodable image."""

    code: ClassVar[str] = "image_undecodable"


@dataclass(frozen=True, slots=True)
class MaskSpec:
    """Areas excluded from comparison.

    Args:
        status_bar_px: Height of the status bar in physical pixels; the caller reads it
            from the device because it differs per phone and density.
        regions: Extra dynamic regions, in physical pixels.
    """

    status_bar_px: int
    regions: tuple[Bounds, ...] = ()

    def __post_init__(self) -> None:
        if self.status_bar_px < 0:
            raise InvalidComparisonError(
                f"status_bar_px must not be negative, got {self.status_bar_px}",
                {"status_bar_px": self.status_bar_px},
            )


@dataclass(frozen=True, slots=True)
class ScreenDiff:
    """Outcome of a comparison; `changed_area` is the bounding box of all changed pixels."""

    changed_pixels: int
    compared_pixels: int
    changed_area: Bounds | None


def compare_screenshots(
    before: bytes, after: bytes, mask: MaskSpec, tolerance: int = 0
) -> ScreenDiff:
    """Compare two PNGs outside `mask`.

    A pixel changed when any channel differs by more than `tolerance`.

    Raises:
        ImageUndecodableError: Either input is not a PNG Pillow can decode.
        ImageTooLargeError: A side exceeds `MAX_SIDE_PX`.
        InvalidComparisonError: Tolerance or mask does not fit the screenshots.
        ScreenshotSizeMismatchError: The images have different dimensions.
    """
    if not 0 <= tolerance <= MAX_TOLERANCE:
        raise InvalidComparisonError(
            f"tolerance must be 0-255, got {tolerance}", {"tolerance": tolerance}
        )
    first, second = _decode(before, "before"), _decode(after, "after")
    if first.size != second.size:
        raise ScreenshotSizeMismatchError(
            "screenshots differ in size; recapture both at the same orientation and display",
            {"before": "x".join(map(str, first.size)), "after": "x".join(map(str, second.size))},
        )
    width = first.width
    _check_mask(mask, first.size)
    changed = _any_channel_over(ImageChops.difference(first, second), tolerance)
    visible = Image.new("L", first.size, 255)
    draw = ImageDraw.Draw(visible)
    if mask.status_bar_px > 0:
        draw.rectangle((0, 0, width, mask.status_bar_px - 1), fill=0)
    for region in mask.regions:
        draw.rectangle((region.left, region.top, region.right - 1, region.bottom - 1), fill=0)
    changed = ImageChops.multiply(changed, visible)
    box = changed.getbbox()
    return ScreenDiff(
        changed_pixels=changed.histogram()[255],
        compared_pixels=visible.histogram()[255],
        changed_area=None
        if box is None
        else Bounds(left=box[0], top=box[1], right=box[2], bottom=box[3]),
    )


def _check_mask(mask: MaskSpec, size: tuple[int, int]) -> None:
    width, height = size
    if mask.status_bar_px > height:
        raise InvalidComparisonError(
            f"status_bar_px {mask.status_bar_px} exceeds the screenshot height {height}",
            {"status_bar_px": mask.status_bar_px, "height": height},
        )
    for region in mask.regions:
        if not (
            0 <= region.left < region.right <= width and 0 <= region.top < region.bottom <= height
        ):
            raise InvalidComparisonError(
                f"mask region {region.left},{region.top},{region.right},{region.bottom} is empty "
                f"or outside the {width}x{height} screenshot",
                {"width": width, "height": height},
            )


def _decode(content: bytes, which: str) -> Image.Image:
    try:
        with Image.open(BytesIO(content), formats=("PNG",)) as image:
            if max(image.size) > MAX_SIDE_PX:
                raise ImageTooLargeError(
                    f"the {which} screenshot is {image.width}x{image.height}; "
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
        raise ImageUndecodableError(f"the {which} screenshot is not a decodable PNG") from err


def _any_channel_over(difference: Image.Image, tolerance: int) -> Image.Image:
    red, green, blue = difference.split()
    strongest = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    return strongest.point(lambda value: 255 if value > tolerance else 0)
