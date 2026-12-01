"""Pure planning of mouse-drag strokes for one colour.

No Windows calls and no input here, so the planner can be tested anywhere.

A stroke is a list of ``(x, y, new)`` steps. ``new`` is True the first time a
cell is painted. Consecutive steps are Manhattan-adjacent; turns are allowed
only through their shared edge, never diagonally or across an empty cell.
"""
from __future__ import annotations


def plan_raster_strokes(indices, width, already_painted=(), skip_threshold=3,
                        bridgeable=(), max_bridge=0):
    """Bridge short prepainted runs; skip long runs and completed islands.

    ``bridgeable`` cells (painted over later by another colour) may join two
    consecutive strokes when at most ``max_bridge`` of them lie between the
    end of one and the start of the next: the drag goes through them
    (steps marked not new) instead of lifting and jumping.
    """
    if width < 1 or skip_threshold < 1:
        raise ValueError("width and skip_threshold must be positive")
    target = {(index % width, index // width) for index in indices}
    painted = {(index % width, index // width) for index in already_painted}
    if not target:
        return []

    unseen = set(target)
    component_size = {}
    forced_paint = set()
    while unseen:
        pending = [unseen.pop()]
        component = set(pending)
        while pending:
            x, y = pending.pop()
            for neighbor in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
                if neighbor in unseen:
                    unseen.remove(neighbor)
                    component.add(neighbor)
                    pending.append(neighbor)
        for point in component:
            component_size[point] = len(component)

    by_row = {}
    for x, y in target:
        by_row.setdefault(y, []).append(x)
    row_segments = []
    for y in sorted(by_row):
        values = sorted(by_row[y])
        runs, run = [], [values[0]]
        for value in values[1:]:
            if value == run[-1] + 1:
                run.append(value)
            else:
                runs.append(run)
                run = [value]
        runs.append(run)
        if y % 2:
            runs.reverse()
        for run in runs:
            ordered = list(reversed(run)) if y % 2 else list(run)
            position = 0
            while position < len(ordered):
                if (ordered[position], y) not in painted:
                    position += 1
                    continue
                end = position + 1
                while end < len(ordered) and (ordered[end], y) in painted:
                    end += 1
                if (end - position < skip_threshold
                        and component_size[(ordered[position], y)] > 2):
                    forced_paint.update((x, y) for x in ordered[position:end])
                position = end

            if all((x, y) in painted for x in run):
                # A short, already-correct row run directly above new cells
                # is driven through, so the drag enters the next row's new
                # cell from its neighbour instead of starting cold on it.
                if (all((x, y) in forced_paint for x in run)
                        and any((x, y + 1) in target and (x, y + 1) not in painted
                                for x in run)):
                    row_segments.append([(x, y, True) for x in ordered])
                continue
            pieces, piece, position = [], [], 0
            while position < len(ordered):
                painted_start = position
                while painted_start < len(ordered) and (ordered[painted_start], y) in painted:
                    painted_start += 1
                if (painted_start > position and position == 0
                        and painted_start - position >= skip_threshold):
                    # A long correct run before the first new cell needs
                    # nothing: jump straight to the first new cell. Short
                    # runs are still driven through so the drag enters the
                    # new cell from its neighbour.
                    position = painted_start
                    continue
                if painted_start > position:
                    length = painted_start - position
                    if length >= skip_threshold:
                        if piece:
                            piece.append((ordered[position], y, False))
                            pieces.append(piece)
                            piece = []
                    else:
                        piece.extend((x, y, (x, y) in forced_paint)
                                     for x in ordered[position:painted_start])
                    position = painted_start
                    continue
                piece.append((ordered[position], y, True))
                position += 1
            if piece:
                pieces.append(piece)
            row_segments.extend(piece for piece in pieces
                                if any(step[2] for step in piece))

    allowed = None
    if max_bridge > 0 and bridgeable:
        allowed = ({(index % width, index // width) for index in bridgeable}
                   | target)
    result = []
    for segment in row_segments:
        if (result and abs(result[-1][-1][0] - segment[0][0])
                + abs(result[-1][-1][1] - segment[0][1]) == 1):
            result[-1].extend(segment)
            continue
        if result and allowed is not None:
            bridge = _bridge_path(result[-1][-1][:2], segment[0][:2],
                                  allowed, max_bridge)
            if bridge is not None:
                result[-1].extend((x, y, False) for x, y in bridge)
                result[-1].extend(segment)
                continue
        result.append(segment)
    return result


def _bridge_path(start, end, allowed, max_bridge):
    """Cells strictly between ``start`` and ``end`` on a straight or L-shaped
    Manhattan path, if there are 1..max_bridge of them and all are allowed."""
    (x1, y1), (x2, y2) = start, end
    between = abs(x2 - x1) + abs(y2 - y1) - 1
    if not 1 <= between <= max_bridge:
        return None
    step_x = (x2 > x1) - (x2 < x1)
    step_y = (y2 > y1) - (y2 < y1)
    for horizontal_first in (True, False):
        path = []
        x, y = x1, y1
        legs = ((step_x, 0, abs(x2 - x1)), (0, step_y, abs(y2 - y1)))
        if not horizontal_first:
            legs = legs[::-1]
        for dx, dy, count in legs:
            for _ in range(count):
                x, y = x + dx, y + dy
                path.append((x, y))
        path = path[:-1]
        if all(point in allowed for point in path):
            return path
    return None


def count_new(strokes):
    return sum(1 for stroke in strokes for step in stroke if step[2])


def trim_strokes(strokes, skip_new):
    """Drop what was already painted; resume at the first unpainted cell."""
    if skip_new <= 0:
        return strokes
    remaining = skip_new
    result = []
    for stroke in strokes:
        if remaining <= 0:
            result.append(stroke)
            continue
        fresh = sum(1 for step in stroke if step[2])
        if fresh <= remaining:
            remaining -= fresh
            continue
        seen = 0
        for position, step in enumerate(stroke):
            if step[2]:
                if seen == remaining:
                    result.append(stroke[position:])
                    break
                seen += 1
        remaining = 0
    return result
