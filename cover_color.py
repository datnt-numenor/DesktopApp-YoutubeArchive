"""Pick page colours from a cover image.

Each cover gives two colours: a dark `tint` behind white text and a light `accent` for buttons on
the near-black page. Both are shifted until their contrast reaches MIN_CONTRAST, so any cover stays
readable. Covers with almost no colour (black and white photos, piano keys) use NEUTRAL.
"""

from __future__ import annotations

import colorsys
import logging
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import Image

logger = logging.getLogger(__name__)

PAGE_BACKGROUND = (0x12 / 255, 0x12 / 255, 0x12 / 255)
WHITE = (1.0, 1.0, 1.0)
MIN_CONTRAST = 7.0
MIN_CHROMA = 0.10  # below this a palette entry reads as grey
MIN_SHARE = 0.02  # ignore specks such as a small logo
SAMPLE_SIZE = (64, 36)
SAMPLE_PIXELS = SAMPLE_SIZE[0] * SAMPLE_SIZE[1]

Rgb = tuple[float, float, float]


@dataclass(frozen=True)
class CoverColors:
    accent: str
    tint: str


NEUTRAL = CoverColors(accent="#e6e6e6", tint="#404040")


def _luminance(color: Rgb) -> float:
    red, green, blue = (
        channel / 12.92 if channel <= 0.03928 else ((channel + 0.055) / 1.055) ** 2.4 for channel in color
    )
    return 0.2126 * red + 0.7152 * green + 0.0722 * blue


def contrast(first: Rgb, second: Rgb) -> float:
    lighter, darker = sorted((_luminance(first), _luminance(second)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def _to_hex(color: Rgb) -> str:
    return "#" + "".join(f"{round(channel * 255):02x}" for channel in color)


def _dominant_hue(image: Image.Image) -> tuple[float, float] | None:
    """Hue and saturation of the most prominent colourful palette entry, or None for a grey cover."""
    width, height = image.size
    # Skip the edges, where letterbox bars and channel frames sit.
    box = (int(width * 0.1), int(height * 0.14), max(1, int(width * 0.9)), max(1, int(height * 0.86)))
    sample = image.convert("RGB").crop(box).resize(SAMPLE_SIZE).quantize(12)
    palette = sample.getpalette() or []
    best_score, best = 0.0, None
    for count, index in sample.getcolors() or []:
        red, green, blue = (value / 255 for value in palette[index * 3 : index * 3 + 3])
        chroma = max(red, green, blue) - min(red, green, blue)
        share = count / SAMPLE_PIXELS
        if chroma < MIN_CHROMA or share < MIN_SHARE:
            continue
        score = share**0.5 * chroma
        if score > best_score:
            hue, _lightness, saturation = colorsys.rgb_to_hls(red, green, blue)
            best_score, best = score, (hue, saturation)
    return best


def colors_from_image(image: Image.Image) -> CoverColors:
    dominant = _dominant_hue(image)
    if dominant is None:
        return NEUTRAL
    hue, saturation = dominant
    saturation = min(max(saturation, 0.45), 0.85)

    lightness = 0.60
    accent = colorsys.hls_to_rgb(hue, lightness, saturation)
    while contrast(accent, PAGE_BACKGROUND) < MIN_CONTRAST and lightness < 0.95:
        lightness += 0.02
        accent = colorsys.hls_to_rgb(hue, lightness, saturation)

    lightness, tint_saturation = 0.34, min(saturation, 0.60)
    tint = colorsys.hls_to_rgb(hue, lightness, tint_saturation)
    while contrast(tint, WHITE) < MIN_CONTRAST and lightness > 0.05:
        lightness -= 0.01
        tint = colorsys.hls_to_rgb(hue, lightness, tint_saturation)
    return CoverColors(accent=_to_hex(accent), tint=_to_hex(tint))


@lru_cache(maxsize=1024)
def _cached_colors(path: Path, _mtime_ns: int) -> CoverColors:
    try:
        with Image.open(path) as image:
            return colors_from_image(image)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        logger.warning("Could not read colours from cover %s", path, exc_info=True)
        return NEUTRAL


def cover_colors(path: Path) -> CoverColors:
    """Colours for a cover file; missing or unreadable files get the neutral pair."""
    try:
        return _cached_colors(path, path.stat().st_mtime_ns)
    except OSError:
        return NEUTRAL
