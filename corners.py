"""Find where the canvas really ends next to the four corners the player set.

Pure geometry on a screen snapshot: no Windows calls and no input. For each of
the four edges the canvas colour is separated from what lies outside by the
strongest colour step along a line across the edge, read at several places; a
straight line is fitted to those steps (readings that disagree are dropped) and
neighbouring lines meet in the corrected corners. The corners keep the
meaning they have everywhere else: continuous screen positions on the pixel
grid, so the first canvas pixel starts at the left/top corner and the right and
bottom corners lie just after the last canvas pixel.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .geometry import normalize_quad

# How far (px) from a set edge the real edge is looked for.
SEARCH_PX = 30
# Places along each edge where the edge is read.
SAMPLES = 11
# Pixels averaged on each side of a candidate edge (and along the edge).
SIDE_PX = 3
# A colour step smaller than this (largest channel) is not an edge.
MIN_STEP = 30
# Of the steps across an edge, the outermost one at least this share of the
# strongest counts as the canvas edge.
OUTER_SHARE = 0.6
# A reading this far (px) from the fitted line is dropped.
INLIER_PX = 1.5
# Share of the readings that must agree for an edge to count as found.
MIN_AGREEING = 0.6
# The corrected canvas may not differ in area by more than this share.
MAX_AREA_CHANGE = 0.25

EDGE_NAMES = ("top", "right", "bottom", "left")
CORNER_NAMES = ("top_left", "top_right", "bottom_right", "bottom_left")


class CornerError(ValueError):
    """The corners could not be corrected; the message is for the player."""


@dataclass(frozen=True)
class CornerFix:
    corners: tuple          # four (x, y) integer points: TL, TR, BR, BL
    moved: tuple            # px each corner moved: (dx, dy) in the same order
    agreeing: tuple         # readings that agreed, per edge


def _line_through(first, second):
    return first, (second[0] - first[0], second[1] - first[1])


def _meet(line_a, line_b):
    (ax, ay), (adx, ady) = line_a
    (bx, by), (bdx, bdy) = line_b
    cross = adx * bdy - ady * bdx
    if abs(cross) < 1e-9:
        raise CornerError("Two canvas edges came out parallel; set the corners again (F5)")
    t = ((bx - ax) * bdy - (by - ay) * bdx) / cross
    return ax + t * adx, ay + t * ady


def _median(values):
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def _fit(readings):
    """Straight line ``offset = a + b * f`` through the readings that agree.

    Returns ``(a, b, agreeing)``; ``agreeing`` is the number of readings the
    line passes within INLIER_PX.
    """
    slopes = [(o2 - o1) / (f2 - f1)
              for i, (f1, o1) in enumerate(readings)
              for f2, o2 in readings[i + 1:] if f2 - f1 >= 0.1]
    slope = _median(slopes) if slopes else 0.0
    base = _median([o - slope * f for f, o in readings])
    inliers = [(f, o) for f, o in readings if abs(o - (base + slope * f)) <= INLIER_PX]
    if len(inliers) >= 3:
        n = len(inliers)
        mean_f = sum(f for f, _ in inliers) / n
        mean_o = sum(o for _, o in inliers) / n
        spread = sum((f - mean_f) ** 2 for f, _ in inliers)
        if spread > 1e-9:
            slope = sum((f - mean_f) * (o - mean_o) for f, o in inliers) / spread
            base = mean_o - slope * mean_f
    agreeing = sum(abs(o - (base + slope * f)) <= INLIER_PX for f, o in readings)
    return base, slope, agreeing


def refine_corners(quad, grab, search: int = SEARCH_PX) -> CornerFix:
    """Move the four set corners onto the canvas edges next to them.

    ``quad`` holds the corners in TL, TR, BR, BL order; ``grab(left, top, right,
    bottom)`` returns an RGB snapshot of that screen rectangle. Raises
    ``CornerError`` (nothing is changed) when an edge cannot be found clearly.
    """
    quad = normalize_quad(quad)
    margin = search + SIDE_PX + 3
    left = min(p[0] for p in quad) - margin
    top = min(p[1] for p in quad) - margin
    right = max(p[0] for p in quad) + margin + 1
    bottom = max(p[1] for p in quad) + margin + 1
    image = grab(left, top, right, bottom)
    pixels = image.load()
    width, height = image.size

    def colour(x, y):
        # (x, y) is a continuous screen position; pixel i covers [i, i + 1).
        column, row = math.floor(x) - left, math.floor(y) - top
        if not (0 <= column < width and 0 <= row < height):
            return None
        return pixels[column, row][:3]

    centre = (sum(p[0] for p in quad) / 4, sum(p[1] for p in quad) / 4)
    lines = []
    agreeing = []
    for edge in range(4):
        start, end = quad[edge], quad[(edge + 1) % 4]
        length = math.dist(start, end)
        along = ((end[0] - start[0]) / length, (end[1] - start[1]) / length)
        normal = (-along[1], along[0])
        if ((centre[0] - start[0]) * normal[0] + (centre[1] - start[1]) * normal[1]) < 0:
            normal = (-normal[0], -normal[1])  # points into the canvas
        readings = []
        for k in range(SAMPLES):
            f = 0.08 + 0.84 * k / (SAMPLES - 1)
            # Pixel centres sit half a pixel after their index.
            base = (start[0] + f * (end[0] - start[0]) + 0.5,
                    start[1] + f * (end[1] - start[1]) + 0.5)
            profile = {}
            for s in range(-search - SIDE_PX, search + SIDE_PX):
                samples = [colour(base[0] + s * normal[0] + step * along[0],
                                  base[1] + s * normal[1] + step * along[1])
                           for step in (-1, 0, 1)]
                if any(sample is None for sample in samples):
                    continue
                profile[s] = tuple(sum(sample[c] for sample in samples) / 3
                                   for c in range(3))
            # Colour step between the SIDE_PX pixels outside and inside each
            # candidate edge. The window's own ends are never taken (the edge
            # would lie beyond it).
            steps = {}
            for t in range(-search + 1, search):
                outside = [profile.get(t - i) for i in range(1, SIDE_PX + 1)]
                inside = [profile.get(t + i) for i in range(SIDE_PX)]
                if any(p is None for p in outside + inside):
                    continue
                steps[t] = max(abs(sum(a[c] for a in inside) - sum(b[c] for b in outside))
                               / SIDE_PX for c in range(3))
            strongest = max(steps.values(), default=0.0)
            if strongest >= MIN_STEP:
                # The outermost clear step: whatever is painted inside the
                # canvas lies deeper than the canvas edge itself.
                peaks = [t for t, step in sorted(steps.items())
                         if step >= max(MIN_STEP, OUTER_SHARE * strongest)
                         and step >= steps.get(t - 1, 0) and step > steps.get(t + 1, 0)]
                readings.append((f, peaks[0] - 0.5))
        edge_name = EDGE_NAMES[edge]
        if len(readings) < max(5, math.ceil(MIN_AGREEING * SAMPLES)):
            raise CornerError(
                f"No clear canvas edge found at the {edge_name} side (within {search} px of "
                "the corners you set). Make sure the whole canvas is visible, "
                "or set the corners again (F5).")
        offset, slope, agree = _fit(readings)
        if agree < math.ceil(MIN_AGREEING * SAMPLES):
            raise CornerError(
                f"The {edge_name} side of the canvas is not a clear straight edge "
                f"({agree} of {SAMPLES} readings agree). Set the corners again (F5).")
        origin = (start[0] + 0.5 + offset * normal[0], start[1] + 0.5 + offset * normal[1])
        far = (end[0] + 0.5 + (offset + slope) * normal[0],
               end[1] + 0.5 + (offset + slope) * normal[1])
        lines.append(_line_through(origin, far))
        agreeing.append(agree)

    # Corner k joins the edge that ends in it and the edge that starts from it.
    found = [_meet(lines[(k - 1) % 4], lines[k]) for k in range(4)]
    corrected = tuple((round(x), round(y)) for x, y in found)
    try:
        corrected = normalize_quad(corrected)
    except ValueError:
        raise CornerError("The corrected corners do not form a canvas; "
                          "set the corners again (F5)") from None

    def area(points):
        return abs(sum(points[i][0] * points[(i + 1) % 4][1]
                       - points[(i + 1) % 4][0] * points[i][1] for i in range(4))) / 2

    if abs(area(corrected) / area(quad) - 1) > MAX_AREA_CHANGE:
        raise CornerError("The edges found are far from the corners you set; "
                          "set the corners again (F5)")
    moved = tuple((new[0] - old[0], new[1] - old[1]) for new, old in zip(corrected, quad))
    return CornerFix(corrected, moved, tuple(agreeing))
