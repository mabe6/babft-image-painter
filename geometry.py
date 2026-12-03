from __future__ import annotations

import math
from functools import lru_cache
from typing import List, Tuple

Rectangle = Tuple[int, int, int, int]
CellCenter = Tuple[int, int, int, int]
Quad = tuple[tuple[int, int], tuple[int, int], tuple[int, int], tuple[int, int]]


def normalize_rectangle(
    top_left: tuple[int, int], bottom_right: tuple[int, int]
) -> Rectangle:
    """Return an ordered rectangle from two opposing outer corners."""
    left = min(top_left[0], bottom_right[0])
    top = min(top_left[1], bottom_right[1])
    right = max(top_left[0], bottom_right[0])
    bottom = max(top_left[1], bottom_right[1])

    if right <= left:
        raise ValueError("rectangle must have positive width")
    if bottom <= top:
        raise ValueError("rectangle must have positive height")

    return left, top, right, bottom


def normalize_quad(points) -> Quad:
    """Return screen points in top-left, top-right, bottom-right, bottom-left order."""
    if len(points) != 4 or any(len(point) != 2 for point in points):
        raise ValueError("four canvas corner points are required")
    result = tuple((int(point[0]), int(point[1])) for point in points)
    area = sum(result[i][0] * result[(i + 1) % 4][1]
               - result[(i + 1) % 4][0] * result[i][1] for i in range(4))
    if abs(area) < 1:
        raise ValueError("canvas corners must form a positive area")
    # The homography assumes the points describe a convex quadrilateral in the
    # documented TL, TR, BR, BL order. Reject concave/self-crossing input before
    # a calibration can produce a denominator singularity or folded grid.
    turns = []
    for index in range(4):
        first = result[index]
        second = result[(index + 1) % 4]
        third = result[(index + 2) % 4]
        turns.append((second[0] - first[0]) * (third[1] - second[1])
                     - (second[1] - first[1]) * (third[0] - second[0]))
    if any(turn == 0 for turn in turns) or not (all(turn > 0 for turn in turns)
                                                 or all(turn < 0 for turn in turns)):
        raise ValueError("canvas corners must form a convex quadrilateral")
    return result  # type: ignore[return-value]


def offset_quad(points, offsets) -> Quad:
    """Apply integer pixel offsets to the four named calibrated corners."""
    quad = normalize_quad(points)
    names = ("top_left", "top_right", "bottom_right", "bottom_left")
    if not isinstance(offsets, dict):
        raise ValueError("corner offsets must be an object")
    result = []
    for name, (x, y) in zip(names, quad):
        offset = offsets.get(name, (0, 0))
        if (not isinstance(offset, (list, tuple)) or len(offset) != 2
                or any(not isinstance(value, int) or isinstance(value, bool)
                       for value in offset)):
            raise ValueError(f"invalid pixel offset for {name}")
        result.append((x + offset[0], y + offset[1]))
    return normalize_quad(result)


@lru_cache(maxsize=32)
def _homography(quad: Quad):
    """Solve the projective map from unit-square coordinates to screen pixels."""
    matrix, values = [], []
    for (u, v), (x, y) in zip(((0, 0), (1, 0), (1, 1), (0, 1)), quad):
        matrix += [[u, v, 1, 0, 0, 0, -u * x, -v * x],
                   [0, 0, 0, u, v, 1, -u * y, -v * y]]
        values += [x, y]
    for pivot in range(8):
        row = max(range(pivot, 8), key=lambda candidate: abs(matrix[candidate][pivot]))
        if abs(matrix[row][pivot]) < 1e-10:
            raise ValueError("canvas corners cannot define a perspective map")
        matrix[pivot], matrix[row] = matrix[row], matrix[pivot]
        values[pivot], values[row] = values[row], values[pivot]
        divisor = matrix[pivot][pivot]
        matrix[pivot] = [item / divisor for item in matrix[pivot]]
        values[pivot] /= divisor
        for row in range(8):
            if row == pivot:
                continue
            factor = matrix[row][pivot]
            if factor:
                matrix[row] = [a - factor * b for a, b in zip(matrix[row], matrix[pivot])]
                values[row] -= factor * values[pivot]
    return values + [1.0]


def map_pixel_center(
    rectangle: Rectangle | Quad, column: int, row: int, columns: int, rows: int,
) -> tuple[int, int]:
    """Map an image pixel to its cell center.

    F5 always stores the outer canvas edges, so the first/last centers sit half
    a cell inside. This is the same mapping as the working Color Pasting Tool,
    including half-up rounding.
    """
    if columns <= 0 or rows <= 0 or not (0 <= column < columns and 0 <= row < rows):
        raise ValueError("pixel coordinates must be inside a positive image grid")
    if len(rectangle) == 4 and isinstance(rectangle[0], (tuple, list)):
        quad = normalize_quad(rectangle)
        u = (column + 0.5) / columns
        v = (row + 0.5) / rows
        h = _homography(quad)
        denominator = h[6] * u + h[7] * v + 1
        x = (h[0] * u + h[1] * v + h[2]) / denominator
        y = (h[3] * u + h[4] * v + h[5]) / denominator
        return int(math.floor(x + 0.5)), int(math.floor(y + 0.5))
    left, top, right, bottom = normalize_rectangle((rectangle[0], rectangle[1]), (rectangle[2], rectangle[3]))
    width, height = right - left, bottom - top
    x = left + (column + 0.5) * width / columns
    y = top + (row + 0.5) * height / rows
    return int(math.floor(x + 0.5)), int(math.floor(y + 0.5))


def _axis_boundaries(start, end, count):
    """Return cell edges along one untransformed axis."""
    return [start + i * (end - start) / count for i in range(count + 1)]


def preview_layout(
    rectangle: Rectangle | Quad, columns: int, rows: int,
) -> dict:
    """Return exact click points and cell edges for the on-screen preview.

    ``points`` contains the exact transformed click point for every cell.
    The four calibrated corners define a projective map for the complete grid.
    """
    if columns <= 0 or rows <= 0:
        raise ValueError("grid dimensions must be positive")
    if len(rectangle) == 4 and isinstance(rectangle[0], (tuple, list)):
        quad = normalize_quad(rectangle)
        rect = quad
        left = min(point[0] for point in quad); top = min(point[1] for point in quad)
        right = max(point[0] for point in quad); bottom = max(point[1] for point in quad)
    else:
        left, top, right, bottom = normalize_rectangle((rectangle[0], rectangle[1]), (rectangle[2], rectangle[3]))
        rect = (left, top, right, bottom)
    points = ([[map_pixel_center(rect, column, row, columns, rows)
                for column in range(columns)] for row in range(rows)]
              if columns * rows <= 4000 else [])
    xs = [map_pixel_center(rect, column, 0, columns, rows)[0]
          for column in range(columns)]
    ys = [map_pixel_center(rect, 0, row, columns, rows)[1]
          for row in range(rows)]
    x_lines = _axis_boundaries(left, right, columns)
    y_lines = _axis_boundaries(top, bottom, rows)
    def map_grid(u, v):
        if len(rect) == 4 and isinstance(rect[0], (tuple, list)):
            h = _homography(rect)
            denominator = h[6] * u + h[7] * v + 1
            return (int(math.floor((h[0] * u + h[1] * v + h[2]) / denominator + .5)),
                    int(math.floor((h[3] * u + h[4] * v + h[5]) / denominator + .5)))
        return (int(math.floor(left + u * (right - left) + 0.5)),
                int(math.floor(top + v * (bottom - top) + 0.5)))
    vertical_lines = [(map_grid(i / columns, 0), map_grid(i / columns, 1)) for i in range(columns + 1)]
    horizontal_lines = [(map_grid(0, i / rows), map_grid(1, i / rows)) for i in range(rows + 1)]
    endpoints = [point for line in vertical_lines + horizontal_lines for point in line]
    all_points = [point for row_points in points for point in row_points]
    bounds_points = all_points + endpoints
    return {
        "x_centers": xs,
        "y_centers": ys,
        "x_lines": x_lines,
        "y_lines": y_lines,
        "points": points,
        "vertical_lines": vertical_lines,
        "horizontal_lines": horizontal_lines,
        "bounds": (min(point[0] for point in bounds_points),
                   min(point[1] for point in bounds_points),
                   max(point[0] for point in bounds_points),
                   max(point[1] for point in bounds_points)),
    }


def cell_centers(
    rectangle: Rectangle, columns: int = 5, rows: int = 5
) -> List[CellCenter]:
    """Return row-major cell centers for the calibrated rectangle."""
    if columns <= 0 or rows <= 0:
        raise ValueError("grid dimensions must be positive")

    left, top, right, bottom = normalize_rectangle(
        (rectangle[0], rectangle[1]), (rectangle[2], rectangle[3])
    )
    width = right - left
    height = bottom - top

    centers: List[CellCenter] = []
    for row in range(rows):
        for column in range(columns):
            x, y = map_pixel_center((left, top, left + width, top + height), column, row,
                                    columns, rows)
            centers.append((row, column, x, y))
    return centers


def cell_shape(points, columns, rows):
    """Average cell size on screen as ``(width_px, height_px)`` for a calibrated quad."""
    top_left, top_right, bottom_right, bottom_left = points
    width = (math.dist(top_left, top_right) + math.dist(bottom_left, bottom_right)) / 2
    height = (math.dist(top_left, bottom_left) + math.dist(top_right, bottom_right)) / 2
    return width / columns, height / rows
