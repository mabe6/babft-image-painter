"""Turning an image file into the grid of colours that gets painted."""
from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path


def open_resized_image(path: str | Path, width: int, height: int):
    """The image as RGBA, resized to ``width`` x ``height`` cells.

    Shrinking averages each cell's area (a photo stays smooth instead of
    noisy); enlarging and the same size keep every pixel crisp.
    """
    if width <= 0 or height <= 0:
        raise ValueError("the grid size must be positive")
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError("Image support requires Pillow: py -m pip install Pillow") from exc
    with Image.open(path) as source:
        image = source.convert("RGBA")
    if image.size == (width, height):
        return image
    shrinking = width * height < image.size[0] * image.size[1]
    resample = Image.Resampling.BOX if shrinking else Image.Resampling.NEAREST
    # Premultiplied, so the colour of invisible pixels never bleeds into the edge cells.
    return image.convert("RGBa").resize((width, height), resample).convert("RGBA")


def load_image_with_background(path: str | Path, width: int, height: int,
                               background: tuple[int, int, int] = (255, 255, 255),
                               keep_color: bool = False):
    """Return an RGB target image with alpha composited onto the chosen color.

    With ``keep_color`` the pixels keep their own colour (alpha is ignored):
    used when transparent cells are skipped, so a soft edge is not washed out
    towards the fill color.
    """
    from PIL import Image

    image = open_resized_image(path, width, height)
    if keep_color:
        return image.convert("RGB")
    canvas = Image.new("RGBA", image.size, tuple(background) + (255,))
    return Image.alpha_composite(canvas, image).convert("RGB")


def transparent_cells(path: str | Path, width: int, height: int, percent: int = 100) -> frozenset[int]:
    """Indices of the cells that are at least ``percent`` % transparent.

    100 means fully transparent only. Cell 0 is never listed: the painter
    measures every colour on it, so it is always painted.
    """
    alpha = open_resized_image(path, width, height).getchannel("A").tobytes()
    percent = max(1, min(100, int(percent)))
    limit = (255 * (100 - percent) + 50) // 100  # alpha at or below this is skipped
    return frozenset(index for index, value in enumerate(alpha)
                     if index and value <= limit)


def prepare_image(path: str | Path, width: int, height: int,
                  background: tuple[int, int, int] = (255, 255, 255),
                  merge_strength: int = 0, keep_color: bool = False):
    """The picture exactly as it will be painted.

    Resized to the grid, transparent areas filled with ``background`` and,
    when ``merge_strength`` > 0, similar colours merged. Returns
    ``(image, colors_before_merge, colors_after_merge)``.
    """
    image = load_image_with_background(path, width, height, background, keep_color)
    return simplify_palette(image, background, merge_strength)


def image_pixels(image) -> list[tuple[int, ...]]:
    """Every pixel in row-major order as RGB(A) tuples (any Pillow version)."""
    bands = len(image.getbands())
    data = image.tobytes()
    return list(zip(*(data[band::bands] for band in range(bands))))


def rgb_pixel(pixel: tuple[int, ...], background: tuple[int, int, int]) -> tuple[int, int, int]:
    if len(pixel) == 3:
        return tuple(max(0, min(255, int(v))) for v in pixel)
    if len(pixel) != 4:
        raise ValueError("pixels must be RGB or RGBA")
    r, g, b, alpha = (int(v) for v in pixel)
    alpha = max(0, min(255, alpha))
    return tuple((foreground * alpha + base * (255 - alpha) + 127) // 255
                 for foreground, base in zip((r, g, b), background))


def simplify_palette(image, background: tuple[int, int, int] = (255, 255, 255),
                     threshold: int = 0):
    """Merge similar colours (fewer RGB entries means faster painting).

    Colours are grouped on an RGB grid with a step of ``2 * threshold + 1``.
    Each group is painted with the existing colour of the group that is
    closest to all its pixels (frequency-weighted squared RGB error), so no
    washed-out averaged colours appear. Threshold 0 keeps every colour.
    Returns ``(image, colors_before, colors_after)``.
    """
    from PIL import Image

    width, height = image.size
    if image.mode == "RGB":
        source = image_pixels(image)
    else:
        source = [rgb_pixel(pixel, background)
                  for pixel in image_pixels(image.convert("RGBA"))]
    counts = Counter(source)
    before = len(counts)
    threshold = max(0, int(threshold))
    merged = Image.new("RGB", (width, height))
    if threshold == 0:
        merged.putdata(source)
        return merged, before, before

    step = 2 * threshold + 1
    buckets: dict[tuple[int, int, int], dict] = defaultdict(dict)
    for color, count in counts.items():
        bucket = tuple(int(round(channel / step)) for channel in color)
        buckets[bucket][color] = count

    color_map = {}
    for members in buckets.values():
        # sum_c w_c * |x - c|^2 = W*|x|^2 - 2*x.S + const, so the candidate
        # with the smallest W*|x|^2 - 2*x.S has the smallest error (exact
        # integers; ties: the more frequent colour, then the lower RGB).
        total = sum(members.values())
        sums = [sum(count * color[channel] for color, count in members.items())
                for channel in range(3)]
        best = min(members, key=lambda x: (
            total * (x[0] * x[0] + x[1] * x[1] + x[2] * x[2])
            - 2 * (x[0] * sums[0] + x[1] * sums[1] + x[2] * sums[2]),
            -members[x], x))
        for color in members:
            color_map[color] = best

    output = [color_map[color] for color in source]
    merged.putdata(output)
    return merged, before, len(set(output))
