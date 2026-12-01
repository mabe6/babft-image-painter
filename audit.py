"""Classify painted cells from screen samples.

No Windows calls and no input here. The caller supplies one screen pixel per
cell; this module decides whether that pixel shows the colour the cell was
supposed to receive.

The game does not show the typed RGB (tone mapping lifts it by up to ~40 per
channel), so a cell is compared with its colour's *look*: the pixel the color
probe read after painting that colour on the top-left cell. Without a look
(probe unavailable) the typed RGB is used, and a cell that visibly changed
since the pre-paint scan is accepted, because its colour cannot be judged.
"""
from __future__ import annotations

OK = "ok"
UNPAINTED = "unpainted"
WRONG = "wrong"

FIX_REASONS = frozenset({UNPAINTED, WRONG})


def distance(first, second):
    return max(abs(first[channel] - second[channel]) for channel in range(3))


def classify(pixel, expected, look=None, tolerance=12, baseline_pixel=None):
    """Return ``ok``, ``unpainted`` or ``wrong`` for one cell."""
    target = tuple(look) if look is not None else tuple(expected)
    if distance(pixel, target) <= tolerance:
        return OK
    changed = baseline_pixel is not None and distance(pixel, baseline_pixel) > tolerance
    if look is None and changed:
        return OK
    if baseline_pixel is not None and not changed:
        return UNPAINTED
    return WRONG


def audit(samples, looks, tolerance=12, baseline=None):
    """Return the flagged cells of ``samples`` (``(index, pixel, expected)``).

    A flagged entry is ``{"index", "expected", "sample", "reason"}``.
    """
    flagged = []
    seen = set()
    for index, pixel, expected in samples:
        if index in seen:
            continue
        seen.add(index)
        expected = tuple(expected)
        reason = classify(pixel, expected, looks.get(expected), tolerance,
                          baseline.get(index) if baseline else None)
        if reason in FIX_REASONS:
            flagged.append({"index": index, "expected": expected,
                            "sample": tuple(pixel), "reason": reason})
    return flagged
