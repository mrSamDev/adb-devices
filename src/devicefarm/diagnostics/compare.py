"""Before/after screenshot comparison that ignores volatile screen regions.

The status bar carries the clock and battery icon and changes between any two captures,
so it is masked by height; app-specific moving content (ads, timestamps) is masked with
explicit regions. Pillow is used only to decode PNGs and difference them.
"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from typing import ClassVar

from PIL import Image, ImageChops, ImageDraw, UnidentifiedImageError

from devicefarm.contracts.errors import DeviceFarmError
from devicefarm.contracts.models import Bounds


class ScreenshotSizeMismatchError(DeviceFarmError):
    """The screenshots differ in size, so the device rotated or its display changed."""

    code: ClassVar[str] = "screenshot_size_mismatch"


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
            raise ValueError(f"status_bar_px must not be negative, got {self.status_bar_px}")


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
        ImageUndecodableError: Either input is not an image.
        ScreenshotSizeMismatchError: The images have different dimensions.
    """
    first, second = _decode(before, "before"), _decode(after, "after")
    if first.size != second.size:
        raise ScreenshotSizeMismatchError(
            "screenshots differ in size; recapture both at the same orientation and display",
            {"before": "x".join(map(str, first.size)), "after": "x".join(map(str, second.size))},
        )
    width = first.width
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


def _decode(content: bytes, which: str) -> Image.Image:
    try:
        return Image.open(BytesIO(content)).convert("RGB")
    except (UnidentifiedImageError, OSError) as err:
        raise ImageUndecodableError(f"the {which} screenshot is not a decodable image") from err


def _any_channel_over(difference: Image.Image, tolerance: int) -> Image.Image:
    red, green, blue = difference.split()
    strongest = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    return strongest.point(lambda value: 255 if value > tolerance else 0)
