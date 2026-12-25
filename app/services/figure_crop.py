"""Figure-crop edits: only the stand-in child is redrawn, the rest of the page is kept.

An approved *scene* is a finished picture of a page with a stand-in child in it
and the box that child stands in (`TemplateStore.add_premade` with a figure).
A book that may use it does not send the whole page to be drawn again: it cuts
out the stand-in with room around them (`cut`), the image model turns them into
the book's child — face, skin and hair — and what was painted is put back into
the scene (`blend_back`), after a mean
colour shift so the crop's light matches the page around it (audit 11-15 A5,
after one of the other implementations).

Everything outside the crop is the scene's own pixels, so the background, the
supporting characters and the framing are identical in every book, and the
call is smaller than a whole-page edit.

The crop has the page's own shape, so the image model's picture, drawn at the
book's aspect ratio, maps back onto it without stretching.
"""

from __future__ import annotations

import io
from collections.abc import Sequence
from dataclasses import dataclass

from PIL import Image, ImageChops, ImageFilter, ImageStat

from app.services.plate_paste import painted_mask

__all__ = [
    "CROP_MARGIN",
    "SceneCrop",
    "blend_back",
    "crop_box",
    "cut",
    "valid_figure",
]

Box = tuple[float, float, float, float]

#: Room left around the figure on each side, as a share of its own size: the
#: model needs the figure's surroundings to light and shadow them, and the
#: a child
#: larger than the stand-in needs somewhere to be drawn.
CROP_MARGIN = 0.35

#: How far past the figure's box the new drawing is always taken, as a
#: share of the box: a pose that moved a hand a little is still kept whole.
_SOLID_PAST_BOX = 0.12

#: How far past the figure's box, as a share of the box, the new child may
#: reach. Painting beyond that is the model adding things of its own (a second
#: wolf, half a tree), and then only the figure's box is taken.
_REACH = 0.25

#: How much painting past the reach, as a share of the figure's box, is let by.
_SPILL = 0.03

#: The softness of the seam, as a share of the crop's width.
_SEAM = 0.008

#: The largest mean-colour correction applied, per channel (of 255). A shift
#: larger than this is the model having repainted the light, which the review
#: is there to fail, not something to hide by recolouring.
_MAX_SHIFT = 24.0


@dataclass(frozen=True, slots=True)
class SceneCrop:
    """An approved scene and where its stand-in child is, as a book draws onto it."""

    image: bytes
    #: The stand-in's box: (x, y, width, height) as shares of the picture.
    figure: Box


def valid_figure(figure: Sequence[float]) -> Box | None:
    """`figure` as a box when it is one inside the picture, else None."""
    if len(figure) != 4:
        return None
    x, y, w, h = (float(v) for v in figure)
    if w <= 0 or h <= 0 or x < 0 or y < 0 or x + w > 1.0001 or y + h > 1.0001:
        return None
    return (x, y, w, h)


def crop_box(figure: Box, size: tuple[int, int]) -> tuple[int, int, int, int]:
    """The crop (left, top, right, bottom) in pixels around `figure` on a page of `size`.

    The figure plus `CROP_MARGIN` on every side, widened or heightened to the
    page's own shape, and slid (never shrunk) to stay inside the page.
    """
    width, height = size
    x, y, w, h = figure
    need_w = w * width * (1 + 2 * CROP_MARGIN)
    need_h = h * height * (1 + 2 * CROP_MARGIN)
    ratio = width / height
    if need_w / need_h < ratio:
        need_w = need_h * ratio
    else:
        need_h = need_w / ratio
    scale = min(1.0, width / need_w, height / need_h)
    crop_w = max(1, round(need_w * scale))
    crop_h = max(1, round(need_h * scale))
    centre_x = (x + w / 2) * width
    centre_y = (y + h / 2) * height
    left = min(max(0, round(centre_x - crop_w / 2)), width - crop_w)
    top = min(max(0, round(centre_y - crop_h / 2)), height - crop_h)
    return (left, top, left + crop_w, top + crop_h)


def cut(scene: bytes, figure: Box) -> bytes:
    """The part of the scene the model redraws, as a JPEG."""
    with Image.open(io.BytesIO(scene)) as opened:
        picture = opened if opened.mode == "RGB" else opened.convert("RGB")
        crop = picture.crop(crop_box(figure, picture.size))
    out = io.BytesIO()
    crop.save(out, format="JPEG", quality=95, subsampling=0)
    return out.getvalue()


def blend_back(scene: Image.Image, drawn: Image.Image, figure: Box) -> Image.Image:
    """`drawn` (the model's crop) blended into `scene` around the figure.

    The drawing is fitted to the crop and its mean colour outside the figure is
    shifted to the scene's there. It is then taken whole over the stand-in's
    box and wherever it was plainly painted touching that box, however far the
    new child reaches past it; everywhere else stays the scene's own pixels.
    Nothing is half of each but the seam, so no head or hand is see-through.
    """
    box = crop_box(figure, scene.size)
    left, top, right, bottom = box
    size = (right - left, bottom - top)
    original = scene.crop(box)
    fitted = drawn.convert("RGB").resize(size, Image.Resampling.LANCZOS)
    inner = _figure_in_crop(figure, scene.size, box)
    fitted = _match_colour(fitted, original, inner)
    merged = Image.composite(fitted, original, _blend_mask(fitted, original, inner))
    result = scene.copy()
    result.paste(merged, (left, top))
    return result


def _blend_mask(
    drawn: Image.Image, original: Image.Image, inner: tuple[float, float, float, float]
) -> Image.Image:
    """255 where the drawing is taken, 0 at the crop's border, a short seam between."""
    width, height = drawn.size
    x0, y0, x1, y1 = inner
    pad_x, pad_y = (x1 - x0) * _SOLID_PAST_BOX / 2, (y1 - y0) * _SOLID_PAST_BOX / 2
    kept = (
        (x0 - pad_x) / width,
        (y0 - pad_y) / height,
        (x1 - x0 + 2 * pad_x) / width,
        (y1 - y0 + 2 * pad_y) / height,
    )
    seam = max(1, round(width * _SEAM))
    painted = painted_mask(drawn, original, [kept])
    painted = painted.resize(drawn.size, Image.Resampling.BILINEAR)
    if _spills(painted, inner):
        painted = Image.new("L", drawn.size, 0)
        painted.paste(255, _grown(inner, _SOLID_PAST_BOX / 2))
    mask = painted.filter(ImageFilter.GaussianBlur(seam))
    # The crop's own border is always the scene, faded to over a seam's width.
    border = Image.new("L", drawn.size, 0)
    border.paste(255, (2 * seam, 2 * seam, width - 2 * seam, height - 2 * seam))
    return ImageChops.multiply(mask, border.filter(ImageFilter.GaussianBlur(seam)))


def _grown(
    inner: tuple[float, float, float, float], share: float
) -> tuple[int, int, int, int]:
    """`inner` grown on every side by `share` of its own size."""
    x0, y0, x1, y1 = inner
    pad_x, pad_y = (x1 - x0) * share, (y1 - y0) * share
    return (round(x0 - pad_x), round(y0 - pad_y), round(x1 + pad_x), round(y1 + pad_y))


def _spills(painted: Image.Image, inner: tuple[float, float, float, float]) -> bool:
    """Whether much was painted further from the figure than a child reaches."""
    outside = painted.copy()
    outside.paste(0, _grown(inner, _REACH))
    x0, y0, x1, y1 = inner
    return ImageStat.Stat(outside).sum[0] / 255 > _SPILL * (x1 - x0) * (y1 - y0)


def _figure_in_crop(
    figure: Box, size: tuple[int, int], box: tuple[int, int, int, int]
) -> tuple[float, float, float, float]:
    """The figure's box in the crop's own pixels (left, top, right, bottom)."""
    width, height = size
    x, y, w, h = figure
    return (
        x * width - box[0],
        y * height - box[1],
        (x + w) * width - box[0],
        (y + h) * height - box[1],
    )


def _match_colour(
    drawn: Image.Image, original: Image.Image, inner: tuple[float, float, float, float]
) -> Image.Image:
    """`drawn` with its mean colour around the figure moved to the scene's there."""
    ring = Image.new("L", drawn.size, 255)
    ring.paste(0, tuple(round(v) for v in inner))  # type: ignore[arg-type]
    if ImageStat.Stat(ring).sum[0] == 0:
        return drawn
    want = ImageStat.Stat(original, ring).mean
    have = ImageStat.Stat(drawn, ring).mean
    bands = []
    for band, target, current in zip(drawn.split(), want, have, strict=True):
        shift = max(-_MAX_SHIFT, min(_MAX_SHIFT, target - current))
        bands.append(band.point(lambda v, s=shift: max(0, min(255, round(v + s)))))
    return Image.merge("RGB", bands)
