import itertools
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from babft_image_painter.checkpoint import default_state
from babft_image_painter.geometry import map_pixel_center
from babft_image_painter.painting import (
    AUDIT_EARLY_SETTLE_MS, AUDIT_EARLY_STALE_MIN, AUDIT_SETTLE_MS,
    PACE_START_INTERVAL_MS, SWATCH_TOLERANCE, DesktopBackend,
    PaintInterrupted, PaintPace,
    _audit_read_radius, _dominant_exact_rgb, dropped_streaks, estimate_seconds_left,
    run_paint, validate_calibration, work_units,
)


class AuditReadRadiusTests(unittest.TestCase):
    def test_patch_radius_is_capped_to_keep_samples_inside_small_cells(self):
        quad = lambda width, height: ((0, 0), (width, 0), (width, height), (0, height))
        self.assertEqual(_audit_read_radius(20, 20, quad(100, 100)), 1)
        self.assertEqual(_audit_read_radius(40, 40, quad(100, 100)), 0)
        self.assertEqual(_audit_read_radius(20, 80, quad(100, 240)), 1)
        self.assertEqual(_audit_read_radius(100, 100, quad(100, 100)), 0)

    def test_center_sample_wins_a_tie_between_background_and_paint(self):
        background = (0, 0, 0)
        painted = (220, 40, 60)
        patch = [background] * 12 + [painted] * 12 + [painted]
        self.assertEqual(_dominant_exact_rgb(patch, center_pixel=painted), painted)


class FakeBackend:
    """Protocol-complete stand-in that remembers what it painted where."""

    def __init__(self):
        self.events = []
        self.painted = {}
        self.colors = []
        self.rgb_delays = []
        self.channels = []
        self.rgb_targets = []
        self.swatch_reads = []
        self.swatch_positions = []
        self.swatch_results = {}
        self.waits = []
        self.drag_event_interval_ms = 16
        self.stroke_intervals = []
        self.drag_intervals = []
        self.clicks = []
        self.pos = (0, 0)
        self.color = None
        self.initial_bounds = None
        self.button_is_down = False
        self.button_violations = 0
        self.paint_snapshots_at_reads = []
        self.area_reach = 4

    def position(self):
        return self.pos

    def move_to(self, x, y, settle_ms=0, **kwargs):
        self.pos = (x, y)

    def teleport_to(self, x, y):
        self.events.append(("teleport", (x, y)))
        self.pos = (x, y)

    def _drag_to(self, x, y, movement_delay_ms=None):
        self.events.append(("paced_move", (x, y, movement_delay_ms)))
        self.pos = (x, y)

    def left_down(self):
        self.button_is_down = True
        self.stroke_intervals.append(self.drag_event_interval_ms)
        self.events.append(("down", self.pos))
        self._paint(self.pos)
        self.events.append(("paint", self.pos))

    def left_up(self):
        self.button_is_down = False
        self.events.append(("up", self.pos))

    def wait(self, milliseconds):
        self.waits.append(milliseconds)

    def click(self, x, y, hold_ms=20, settle_ms=None, **kwargs):
        self.clicks.append((x, y))
        self.pos = (x, y)
        self._paint((x, y))
        self.events.append(("paint", (x, y)))

    def paint_path(self, targets, on_target=None):
        if not self.button_is_down:
            self.button_violations += 1
        self.drag_intervals.append(self.drag_event_interval_ms)
        for index, target in enumerate(targets):
            self.pos = target
            self._paint(target)
            self.events.append(("paint", target))
            if on_target is not None:
                on_target(index)

    def _paint(self, point):
        self.painted[point] = self.color

    def enter_rgb(self, fields, color, delay_ms, next_target, channels=(0, 1, 2)):
        self.color = color
        self.colors.append(color)
        self.rgb_delays.append(delay_ms)
        self.channels.append(tuple(channels))
        self.rgb_targets.append(next_target)
        self.events.append(("rgb", color))
        self.pos = next_target

    def read_swatch(self, point, settle_ms=0, expected=None, tolerance=0):
        self.swatch_reads.append((point, expected, tolerance))
        self.swatch_positions.append(self.pos)
        queued = self.swatch_results.get(expected)
        if queued:
            return queued.pop(0)
        return expected

    def read_pixel(self, x, y):
        return self.painted.get((x, y), (0, 0, 0))

    def read_area(self, x, y):
        # A painted cell shows its colour over its whole area, not one pixel.
        near = [point for point in self.painted
                if abs(point[0] - x) <= self.area_reach
                and abs(point[1] - y) <= self.area_reach]
        if not near:
            return (0, 0, 0)
        return self.painted[min(near, key=lambda p: (p[0] - x) ** 2 + (p[1] - y) ** 2)]

    def read_cells(self, points, radius=1):
        self.paint_snapshots_at_reads.append(dict(self.painted))
        self.events.append(("read_corners" if radius == 0 else "read_cells", tuple(points)))
        read = self.read_area if radius == 0 else self.read_pixel
        return [read(x, y) for x, y in points]


class LiveProgressBackend(FakeBackend):
    """Reports every reached cell during a drag and counts them after it, like the desktop."""

    def __init__(self):
        super().__init__()
        self.progress_hook = None
        self.hook_calls = 0

    def paint_waypoints(self, waypoints, on_target=None, end_hold=True):
        if not self.button_is_down:
            self.button_violations += 1
        for position, (x, y, _is_cell) in enumerate(waypoints):
            self.pos = (x, y)
            self._paint((x, y))
            if self.progress_hook is not None:
                self.hook_calls += 1
                self.progress_hook(position)
        for position in range(len(waypoints)):
            if on_target is not None:
                on_target(position)


def drag_sample(pace, misses=0, cells=None):
    """One judged sample of dragged cells at the current speed."""
    return pace.update(pace.drag_trade.sample if cells is None else cells, misses, 0, 0)


def jump_sample(pace, misses=0, cells=None):
    """One judged sample of stroke-start cells at the current jump hold."""
    return pace.update(0, 0, pace.jump_trade.sample if cells is None else cells, misses)


def single_sample(pace, misses=0, cells=None):
    """One judged sample of single cells at the current press."""
    return pace.update_press(pace.single_trade.sample if cells is None else cells, misses)


def make_state(width, height, swatch=(5, 5)):
    state = default_state()
    state.update(
        top_left=[0, 0], top_right=[width * 10, 0],
        bottom_right=[width * 10, height * 10], bottom_left=[0, height * 10],
        columns=width, rows=height,
        rgb_fields=[[1, 1], [2, 2], [3, 3]],
        rgb_swatch=list(swatch) if swatch else None,
    )
    # The color probe has its own tests; keep the other scenarios focused.
    state["paint_settings"]["color_probe"] = False
    return state


def run(image, state, backend, skip=()):
    events = queue.Queue()
    with tempfile.TemporaryDirectory() as folder:
        run_paint(state, image, backend, threading.Event(), events,
                  Path(folder) / "state.json", skip=skip)
    drained = []
    while not events.empty():
        drained.append(events.get_nowait())
    return drained


def every_cell_shows(backend, width, height, color):
    quad = ((0, 0), (width * 10, 0), (width * 10, height * 10), (0, height * 10))
    return all(backend.painted.get(map_pixel_center(quad, x, y, width, height)) == color
               for x in range(width) for y in range(height))


def stripe_image(colors):
    image = Image.new("RGB", (len(colors), 1))
    for x, color in enumerate(colors):
        image.putpixel((x, 0), color)
    return image


class TimeLeftTests(unittest.TestCase):
    def test_painting_and_colors_are_timed_separately(self):
        totals = {"paint": 10.0, "units": 100, "fixed": 2.0, "colors": 4}
        # 0.1 s per unit of painting and 0.5 s per colour (RGB entry + audit).
        self.assertAlmostEqual(estimate_seconds_left(totals, 50, 3), 6.5)
        self.assertEqual(estimate_seconds_left(totals, 0, 0), 0)

    def test_no_estimate_before_the_first_color_is_done(self):
        totals = {"paint": 0.0, "units": 0, "fixed": 0.0, "colors": 0}
        self.assertIsNone(estimate_seconds_left(totals, 10, 2))

    def test_every_stroke_start_adds_half_a_cell_of_work(self):
        # Width 4: a full row is one run; scattered cells start a run each.
        self.assertEqual(work_units([0, 1, 2, 3], 4), 4.5)
        self.assertEqual(work_units([0, 2, 4, 6], 4), 6.0)
        # The end of one row and the start of the next are two strokes.
        self.assertEqual(work_units([3, 4], 4), 3.0)
        self.assertEqual(work_units([], 4), 0)

    def test_the_worker_sends_an_estimate_after_every_color(self):
        image = stripe_image([(210, 20, 20), (20, 210, 20), (20, 20, 210)])
        events = run(image, make_state(3, 1), FakeBackend())
        estimates = [event["seconds"] for event in events if event["type"] == "eta"]
        self.assertEqual(len(estimates), 3)
        self.assertTrue(all(seconds is not None and seconds >= 0 for seconds in estimates))
        self.assertEqual(estimates[-1], 0)


class DroppedInputTests(unittest.TestCase):
    def test_only_long_unbroken_streaks_count_as_dropped(self):
        runs = [list(range(100)), [200, 201, 202]]
        scattered = {5, 9, 30, 31, 70}
        tail = set(range(60, 100))
        self.assertEqual(dropped_streaks(runs, scattered), set())
        self.assertEqual(dropped_streaks(runs, scattered | tail), tail)
        self.assertEqual(dropped_streaks(runs, set(range(10, 26))), set(range(10, 26)))
        self.assertEqual(dropped_streaks(runs, set(range(10, 25))), set())
        self.assertEqual(dropped_streaks(runs, {200, 201, 202}), set())

    def test_a_drag_the_game_stopped_taking_does_not_slow_the_pace(self):
        class DroppingBackend(FakeBackend):
            """The game stops taking the first drag after 100 cells (focus flicker)."""
            dropped = False

            def paint_path(self, targets, on_target=None):
                if self.dropped:
                    return super().paint_path(targets, on_target)
                self.dropped = True
                for index, target in enumerate(targets):
                    self.pos = target
                    if index < 100:
                        self._paint(target)
                    if on_target is not None:
                        on_target(index)

        backend = DroppingBackend()
        state = make_state(20, 20)
        events = run(Image.new("RGB", (20, 20), (210, 20, 20)), state, backend)

        self.assertEqual(events[-1]["type"], "finished")
        self.assertTrue(every_cell_shows(backend, 20, 20, (210, 20, 20)))  # repaired
        self.assertLessEqual(state["learned_pace"]["interval"], PACE_START_INTERVAL_MS)

    def test_missed_single_cells_are_not_lost_presses(self):
        # A missed single pixel is a jump miss; only a stroke whose start
        # was ignored is a lost press. Counting single misses as lost presses
        # kept the click at ~50 ms at 144 FPS.
        class MissesSomeSingles(FakeBackend):
            visits = {}

            def _paint(self, point):
                count = self.visits.get(point, 0)
                self.visits[point] = count + 1
                if count == 0 and len(self.visits) % 4 == 0:
                    return                  # every 4th new cell misses once
                super()._paint(point)

        backend = MissesSomeSingles()
        state = make_state(20, 20)
        image = Image.new("RGB", (20, 20), (255, 255, 255))
        for y in range(0, 20, 2):
            for x in range(0, 20, 2):
                image.putpixel((x, y), (30, 140, 60))
        events = run(image, state, backend)
        self.assertEqual(events[-1]["type"], "finished")
        quad = ((0, 0), (200, 0), (200, 200), (0, 200))
        for y in range(0, 20, 2):
            for x in range(0, 20, 2):
                self.assertEqual(backend.painted.get(map_pixel_center(quad, x, y, 20, 20)),
                                 (30, 140, 60))
        from babft_image_painter.painting import SINGLE_PRESS_HOLD_MS
        self.assertLessEqual(state["learned_pace"]["press"], SINGLE_PRESS_HOLD_MS)

    def test_the_click_never_goes_below_one_game_step(self):
        # 15.33 ms left 2% of the stroke starts missed, 12 ms left 11% and
        # 6 ms a fifth, while the single cells themselves missed 1% at every
        # one of them: the cost of too short a click lands on the press that
        # comes after it, so the knob is not allowed to chase it down.
        from babft_image_painter.painting import PaintPace, GAME_STEP_MS
        saved = {"interval": 0.9, "hold": 12.0, "press": 6.0, "rgb_frame": 17.0,
                 "rgb_type": 6.0, "learning": []}
        pace = PaintPace(2, learned=saved)
        self.assertAlmostEqual(pace.press, GAME_STEP_MS, places=2)
        for _ in range(20):
            single_sample(pace)
        self.assertAlmostEqual(pace.press, GAME_STEP_MS, places=2)

    def test_a_single_cell_waits_a_whole_game_step(self):
        # A click shorter than the game's own step is dropped or picked up
        # late, and then the next stroke's press lands at the wrong place:
        # at 6 ms a fifth of the stroke starts missed as well.
        backend = LiveProgressBackend()      # nudges, like the desktop one
        state = make_state(3, 3)
        state["learned_pace"] = {"interval": 0.9, "hold": 20.0, "press": 6.0,
                                 "rgb_frame": 17.0, "rgb_type": 6.0, "learning": []}
        image = Image.new("RGB", (3, 3), (0, 0, 0))
        image.putpixel((1, 1), (30, 140, 60))    # one isolated cell
        run(image, state, backend)
        self.assertEqual(state["status"], "finished")
        self.assertIn(20.0, backend.waits)
        self.assertNotIn(6.0, backend.waits)

    def test_single_cells_that_miss_leave_the_jump_hold_alone(self):
        class MissesSingles(FakeBackend):
            visits = {}

            def _paint(self, point):
                count = self.visits.get(point, 0)
                self.visits[point] = count + 1
                if count == 0 and len(self.visits) % 3 == 0:
                    return              # every 3rd new cell misses once
                super()._paint(point)

        backend = MissesSingles()
        state = make_state(20, 20)
        state["learned_pace"] = {"interval": 0.9, "hold": 6.0, "press": 19.0,
                                 "rgb_frame": 17.0, "rgb_type": 6.0, "learning": []}
        # Black is what the bare canvas reads, so only the dots are painted;
        # four colours give the press enough colours to set its limit.
        image = Image.new("RGB", (20, 20), (0, 0, 0))
        for y in range(0, 20, 2):           # isolated cells: no multi-cell stroke
            for x in range(0, 20, 2):
                image.putpixel((x, y), (30, 140, 60 + 10 * (y // 6)))
        events = run(image, state, backend)
        self.assertEqual(events[-1]["type"], "finished")
        self.assertLessEqual(state["learned_pace"]["hold"], 6.0)
        self.assertGreater(state["learned_pace"]["press"], 19.0)

    def test_the_finished_event_reports_where_the_time_went(self):
        events = run(Image.new("RGB", (4, 2), (90, 40, 200)), make_state(4, 2), FakeBackend())
        timing = events[-1]["timing"]
        self.assertEqual(set(timing), {"paint", "rgb", "audit", "final"})
        self.assertTrue(all(value >= 0 for value in timing.values()))

    def test_a_pause_counts_only_the_cells_checked_right(self):
        stop = threading.Event()

        class DroppingBackend(FakeBackend):
            """The game drops the drag after 100 cells; the user pauses during the repair."""
            drags = 0

            def paint_path(self, targets, on_target=None):
                self.drags += 1
                if self.drags > 1:
                    stop.set()
                    return super().paint_path(targets, on_target)
                for index, target in enumerate(targets):
                    self.pos = target
                    if index < 100:
                        self._paint(target)
                    if on_target is not None:
                        on_target(index)

        state = make_state(20, 20)
        events = queue.Queue()
        with tempfile.TemporaryDirectory() as folder:
            run_paint(state, Image.new("RGB", (20, 20), (210, 20, 20)), DroppingBackend(),
                      stop, events, Path(folder) / "state.json")
        last = list(events.queue)[-1]

        self.assertEqual(last["type"], "stopped")
        # The mouse passed all 400 cells; the audit found the press cell and
        # the 100 dragged ones right before the pause. Not "400 / 400".
        self.assertEqual(last["index"], 101)
        self.assertEqual(state["next_index"], 101)
        self.assertEqual(state["status"], "paused")


class LiveProgressTests(unittest.TestCase):
    def test_a_long_drag_shows_progress_before_its_cells_are_counted(self):
        backend = LiveProgressBackend()
        clock = itertools.count(1000.0, 1.0)  # every 0.1 s throttle passes
        with patch("babft_image_painter.painting.time.monotonic",
                   side_effect=lambda: next(clock)):
            events = run(Image.new("RGB", (20, 20), (210, 20, 20)), make_state(20, 20),
                         backend)
        # One held drag: the press paints cell 1, the drag reaches the other 399.
        self.assertEqual(backend.hook_calls, 399)
        self.assertIsNone(backend.progress_hook)
        kinds = [event["type"] for event in events]
        shown = [event["shown"] for event in events if event["type"] == "progress"]
        self.assertEqual(shown, list(range(2, 401)))
        # All of it arrives before the drag's cells are counted.
        self.assertLess(kinds.index("progress"), kinds.index("painted", 2))
        self.assertEqual(backend.button_violations, 0)
        self.assertTrue(every_cell_shows(backend, 20, 20, (210, 20, 20)))

    def test_cells_already_right_are_not_shown_twice(self):
        color = (210, 20, 20)
        backend = LiveProgressBackend()
        points = [map_pixel_center(((0, 0), (60, 0), (60, 10), (0, 10)), x, 0, 6, 1)
                  for x in range(6)]
        for point in points[2:4]:
            backend.painted[point] = color
        clock = itertools.count(1000.0, 1.0)
        with patch("babft_image_painter.painting.time.monotonic",
                   side_effect=lambda: next(clock)):
            events = run(Image.new("RGB", (6, 1), color), make_state(6, 1), backend)
        shown = [event["shown"] for event in events if event["type"] == "progress"]
        self.assertTrue(shown)
        self.assertLessEqual(max(shown), 6)
        self.assertEqual(shown, sorted(shown))


class PaintRunTests(unittest.TestCase):
    def test_teleport_between_skipped_painted_runs_starts_drag_immediately(self):
        color = (40, 120, 200)
        image = Image.new("RGB", (8, 1), color)

        class MovementBackend(FakeBackend):
            def teleport_to(self, x, y):
                self.events.append(("teleport", (x, y)))
                super().teleport_to(x, y)

            def wait(self, milliseconds):
                self.events.append(("settle", milliseconds))
                super().wait(milliseconds)

        backend = MovementBackend()
        points = [map_pixel_center(((0, 0), (80, 0), (80, 10), (0, 10)), x, 0, 8, 1)
                  for x in range(8)]
        for point in points[3:6]:
            backend.painted[point] = color

        run(image, make_state(8, 1), backend)

        teleport_index = next(
            i for i, event in enumerate(backend.events[:-1])
            if event[0] == "teleport"
            and event[1] == points[6]
            and backend.events[i + 1][0] == "down")
        down_index = teleport_index + 1
        self.assertEqual(down_index, teleport_index + 1)

    def test_minimum_rgb_input_delay_is_passed_through(self):
        backend = FakeBackend()
        state = make_state(1, 1)
        state["paint_settings"]["rgb_input_delay_ms"] = 1

        run(Image.new("RGB", (1, 1), (30, 136, 229)), state, backend)

        self.assertEqual(backend.rgb_delays, [1])

    def test_full_restart_repaints_from_top_left_first_color(self):
        first, second = (210, 20, 20), (20, 20, 210)
        image = Image.new("RGB", (2, 2))
        image.putdata([first, second, first, second])
        backend = FakeBackend()
        state = make_state(2, 2)
        state["restart_from_beginning"] = True
        state["next_index"] = 0

        run(image, state, backend)

        self.assertEqual(backend.colors[0], first)
        rgb_index = backend.events.index(("rgb", first))
        first_down = next(index for index, event in enumerate(backend.events)
                          if event[0] == "down")
        self.assertLess(rgb_index, first_down)
        self.assertEqual(backend.events[first_down], ("down", map_pixel_center(
            ((0, 0), (20, 0), (20, 20), (0, 20)), 0, 0, 2, 2)))
        self.assertFalse(state["restart_from_beginning"])

    def test_dense_twenty_by_twenty_group_is_one_held_drag(self):
        color = (210, 20, 20)
        backend = FakeBackend()
        state = make_state(20, 20)
        image = Image.new("RGB", (20, 20), color)

        run(image, state, backend)

        self.assertEqual(len(backend.stroke_intervals), 1)
        self.assertEqual(len(backend.drag_intervals), 1)
        self.assertEqual(backend.button_violations, 0)
        self.assertEqual(len(backend.painted), 400)

    def test_multicell_drag_starts_immediately_after_mouse_down(self):
        color = (210, 20, 20)
        backend = FakeBackend()
        state = make_state(3, 1)

        run(Image.new("RGB", (3, 1), color), state, backend)

        down_index = next(i for i, event in enumerate(backend.events)
                          if event[0] == "down")
        first_drag_index = next(i for i, event in enumerate(backend.events)
                                if i > down_index and event[0] == "paint")
        self.assertEqual(first_drag_index, down_index + 1)
        self.assertNotIn(1000 / 60, backend.waits)

    def test_audit_parking_uses_instant_teleport_then_separate_settle(self):
        color = (210, 20, 20)

        class AuditMovementBackend(FakeBackend):
            def move_to(self, x, y, settle_ms=0, **kwargs):
                self.events.append(("ordinary_move", (x, y), settle_ms))
                super().move_to(x, y, settle_ms, **kwargs)

            def teleport_to(self, x, y):
                self.events.append(("teleport", (x, y), self.button_is_down))
                super().teleport_to(x, y)

            def wait(self, milliseconds):
                self.events.append(("settle", milliseconds))
                super().wait(milliseconds)

        backend = AuditMovementBackend()
        backend.initial_bounds = (100, 200, 500, 600)
        state = make_state(1, 1)

        run(Image.new("RGB", (1, 1), color), state, backend)

        self.assertEqual(
            [event for event in backend.events if event[0] == "ordinary_move"], [])
        parking_points = [event[1] for index, event in enumerate(backend.events[:-1])
                          if event[0] == "teleport"
                          and event[1] not in {(5, 5), (105, 205)}
                          and backend.events[index + 1][0] == "settle"]
        self.assertTrue(parking_points)
        self.assertEqual(set(parking_points), {(102, 202)})
        for index, event in enumerate(backend.events[:-1]):
            if event[0] == "teleport" and backend.events[index + 1][0] == "settle":
                self.assertEqual(backend.events[index + 1][0], "settle")

    def test_disconnected_same_color_parts_use_instant_teleport_between_strokes(self):
        color = (210, 20, 20)

        class MovementBackend(FakeBackend):
            def __init__(self):
                super().__init__()
                self.axis_moves = []
                self.teleports = []

            def move_to_axis_aligned(self, x, y, **kwargs):
                self.axis_moves.append((x, y, kwargs))
                self.pos = (x, y)

            def move_to(self, x, y, **kwargs):
                self.teleports.append((x, y, kwargs))
                super().move_to(x, y, **kwargs)

            def teleport_to(self, x, y):
                self.teleports.append((x, y, self.button_is_down))
                self.pos = (x, y)

        image = Image.new("RGB", (3, 1), (0, 0, 0))
        image.putpixel((0, 0), color)
        image.putpixel((2, 0), color)
        backend = MovementBackend()
        state = make_state(3, 1)

        run(image, state, backend)

        paint_teleports = [(entry[0], entry[1]) for entry in backend.teleports
                          if (entry[0], entry[1]) in {(5, 5), (25, 5)}]
        self.assertEqual(paint_teleports, [(5, 5), (25, 5)])
        self.assertEqual(backend.axis_moves, [])
        self.assertTrue(all(not entry[2] for entry in backend.teleports
                            if (entry[0], entry[1]) in {(5, 5), (25, 5)}))

    def test_full_restart_baseline_skips_cells_already_correctly_painted(self):
        color = (40, 120, 200)
        image = Image.new("RGB", (4, 2), color)
        state = make_state(4, 2)
        state["restart_from_beginning"] = True
        backend = FakeBackend()
        points = [map_pixel_center(((0, 0), (40, 0), (40, 20), (0, 20)), x, y, 4, 2)
                  for y in range(2) for x in range(4)]
        for point in points[:5]:
            backend.painted[point] = color

        run(image, state, backend)

        painted = {point for kind, point in backend.events if kind == "paint"}
        self.assertTrue(set(points[:4]).isdisjoint(painted))
        self.assertTrue(set(points[4:]) <= painted)

    def _kept_and_repainted(self, color, look, near):
        """4x2 canvas: cells 0-2 show the colour's look, cell 3 shows ``near``."""
        state = make_state(4, 2)
        state["restart_from_beginning"] = True
        state["color_probe"] = [[list(color), list(look)]]
        backend = ToneMappedBackend()
        points = [map_pixel_center(((0, 0), (40, 0), (40, 20), (0, 20)), x, y, 4, 2)
                  for y in range(2) for x in range(4)]
        for point in points[:3]:
            backend.painted[point] = color
        backend.painted[points[3]] = near
        run(Image.new("RGB", (4, 2), color), state, backend)
        painted = {point for kind, point in backend.events if kind == "paint"}
        return points, painted

    def test_dark_cell_that_only_looks_close_is_repainted(self):
        # Dark tints differ visibly at 8 per channel: kept only within 3.
        points, painted = self._kept_and_repainted((20, 20, 20), (40, 40, 40), (28, 20, 20))
        self.assertTrue(set(points[:3]).isdisjoint(painted))
        self.assertIn(points[3], painted)

    def test_bright_cell_within_canvas_tolerance_is_kept(self):
        points, painted = self._kept_and_repainted((200, 200, 200), (220, 220, 220),
                                                   (208, 200, 200))
        self.assertTrue(set(points[:4]).isdisjoint(painted))

    def test_full_restart_paints_correct_single_cell_joined_to_larger_component(self):
        color = (40, 120, 200)
        image = Image.new("RGB", (3, 3), (0, 0, 0))
        for y in range(3):
            image.putpixel((1, y), color)
        state = make_state(3, 3)
        state["restart_from_beginning"] = True
        backend = FakeBackend()
        points = [map_pixel_center(((0, 0), (30, 0), (30, 30), (0, 30)), 1, y, 3, 3)
                  for y in range(3)]
        backend.painted[points[0]] = color

        run(image, state, backend)

        painted = [point for kind, point in backend.events if kind == "paint"]
        self.assertEqual(painted, points)

    def test_full_restart_skips_correct_isolated_single_cell(self):
        color = (40, 120, 200)
        image = Image.new("RGB", (5, 1), (0, 0, 0))
        image.putpixel((0, 0), color)
        image.putpixel((4, 0), color)
        state = make_state(5, 1)
        state["restart_from_beginning"] = True
        backend = FakeBackend()
        points = [map_pixel_center(((0, 0), (50, 0), (50, 10), (0, 10)), x, 0, 5, 1)
                  for x in range(5)]
        backend.painted[points[0]] = color

        run(image, state, backend)

        painted = {point for kind, point in backend.events if kind == "paint"}
        self.assertNotIn(points[0], painted)
        self.assertIn(points[4], painted)

    def test_restart_requires_a_readable_baseline_before_any_paint(self):
        color = (40, 120, 200)
        state = make_state(2, 1)
        state["restart_from_beginning"] = True

        class UnreadableBackend(FakeBackend):
            read_cells = None

        backend = UnreadableBackend()
        events = run(Image.new("RGB", (2, 1), color), state, backend)

        self.assertFalse(any(event[0] == "paint" for event in backend.events))
        self.assertTrue(any(event["type"] == "stopped" for event in events))

    def test_restart_requires_two_stable_baseline_reads(self):
        color = (40, 120, 200)
        state = make_state(2, 1)
        state["restart_from_beginning"] = True

        class UnstableBackend(FakeBackend):
            read_count = 0

            def read_cells(self, points, radius=1):
                self.read_count += 1
                self.events.append(("read_cells", tuple(points)))
                value = (0, 0, 0) if self.read_count % 2 else (120, 120, 120)
                return [value for _ in points]

        backend = UnstableBackend()
        events = run(Image.new("RGB", (2, 1), color), state, backend)

        self.assertFalse(any(event[0] == "paint" for event in backend.events))
        self.assertTrue(any(event["type"] == "stopped" for event in events))

    def test_a_baseline_that_only_flickers_within_the_colour_tolerance_still_starts(self):
        # The scene shimmers by a level or two between reads, so a few cells
        # never read identically twice. That must not block painting: every
        # later comparison with the baseline already allows the colour tolerance.
        color = (40, 120, 200)
        state = make_state(4, 1)
        state["restart_from_beginning"] = True

        class ShimmerBackend(FakeBackend):
            read_count = 0

            def read_cells(self, points, radius=1):
                if self.painted:
                    return super().read_cells(points, radius)
                self.read_count += 1
                self.events.append(("read_cells", tuple(points)))
                shimmer = 2 if self.read_count % 2 else 0
                return [(shimmer, 0, 0) if index == 1 else (0, 0, 0)
                        for index in range(len(points))]

        backend = ShimmerBackend()
        events = run(Image.new("RGB", (4, 1), color), state, backend)

        self.assertEqual(state["status"], "finished")
        self.assertEqual(len(backend.painted), 4)
        self.assertFalse(any(event["type"] == "stopped" for event in events))

    def test_first_route_uses_available_top_left_cell(self):
        color = (210, 20, 20)
        image = Image.new("RGB", (3, 2), (20, 20, 210))
        image.putpixel((2, 1), color)
        state = make_state(3, 2)
        state["restart_from_beginning"] = True
        backend = FakeBackend()

        run(image, state, backend)

        first_paint = next(event for event in backend.events if event[0] == "down")
        self.assertEqual(first_paint[1], map_pixel_center(
            ((0, 0), (30, 0), (30, 20), (0, 20)), 0, 0, 3, 2))

    def test_every_cell_is_painted_and_colour_is_verified_first(self):
        red, blue = (200, 10, 10), (10, 10, 200)
        image = Image.new("RGB", (3, 2), red)
        for x in range(3):
            image.putpixel((x, 1), blue)
        backend = FakeBackend()
        state = make_state(3, 2)
        events = run(image, state, backend)

        self.assertEqual(state["status"], "finished")
        self.assertEqual(len(backend.painted), 6)
        self.assertEqual(set(backend.painted.values()), {red, blue})
        for color in (red, blue):
            first_rgb = backend.events.index(("rgb", color))
            first_paint = min(index for index, event in enumerate(backend.events)
                              if event[0] in {"paint"} and backend.painted[event[1]] == color)
            self.assertLess(first_rgb, first_paint)
        self.assertTrue(all(kind != "warning" for kind, *_ in events))

    def test_a_mismatch_reenters_the_complete_rgb_triplet(self):
        color = (200, 10, 10)
        backend = FakeBackend()
        backend.swatch_results[color] = [(250, 10, 10), color]
        state = make_state(2, 1)
        run(Image.new("RGB", (2, 1), color), state, backend)

        self.assertEqual(backend.channels, [(0, 1, 2), (0,)])
        self.assertEqual(state["status"], "finished")

    def test_nearby_rgb_values_are_not_reused_with_canvas_tolerance(self):
        first = (100, 100, 100)
        nearby = (117, 100, 100)
        backend = FakeBackend()
        state = make_state(2, 1)
        state["paint_settings"]["color_tolerance"] = 22
        image = Image.new("RGB", (2, 1), first)
        image.putpixel((1, 0), nearby)

        run(image, state, backend)

        self.assertEqual(backend.colors, [first, nearby])
        self.assertTrue(all(read[2] == SWATCH_TOLERANCE for read in backend.swatch_reads))
        self.assertEqual(state["status"], "finished")

    def test_active_color_reuse_uses_verified_swatch_value(self):
        first = (100, 100, 100)
        nearby = (128, 100, 100)
        backend = FakeBackend()
        backend.swatch_results[first] = [(110, 100, 100)]
        state = make_state(2, 1)
        state["paint_settings"]["color_tolerance"] = 22
        image = Image.new("RGB", (2, 1), first)
        image.putpixel((1, 0), nearby)

        run(image, state, backend)

        self.assertEqual(backend.colors, [first, first, nearby])
        self.assertEqual(state["status"], "finished")

    def test_custom_canvas_tolerance_does_not_change_rgb_swatch_readback(self):
        backend = FakeBackend()
        state = make_state(1, 1)
        state["paint_settings"]["color_tolerance"] = 11

        run(Image.new("RGB", (1, 1), (20, 40, 60)), state, backend)

        self.assertEqual(backend.swatch_reads[0][2], SWATCH_TOLERANCE)

    def test_next_color_retypes_only_the_channels_that_changed(self):
        first, second = (100, 50, 25), (100, 80, 25)
        backend = FakeBackend()
        state = make_state(2, 1)
        run(stripe_image([first, second]), state, backend)
        self.assertEqual(backend.channels[:2], [(0, 1, 2), (1,)])
        self.assertEqual(state["status"], "finished")

    def test_stale_preview_within_tolerance_is_read_again(self):
        # The preview still shows the old blue (39) one frame after typing 41,
        # which passes the 2 tolerance; the field really holds 255.
        first, second = (46, 88, 39), (46, 98, 41)
        backend = FakeBackend()
        backend.swatch_results[second] = [(46, 98, 39), (46, 98, 255), second]
        state = make_state(2, 1)
        run(stripe_image([first, second]), state, backend)
        self.assertIn((2,), backend.channels)
        self.assertEqual(state["status"], "finished")
        self.assertEqual(backend.color, second)

    def test_swatch_two_off_is_accepted_without_retyping(self):
        color = (30, 136, 229)
        backend = FakeBackend()
        backend.swatch_results[color] = [(32, 134, 229)]
        state = make_state(1, 1)
        run(Image.new("RGB", (1, 1), color), state, backend)
        self.assertEqual(backend.colors, [color])
        self.assertEqual(state["status"], "finished")

    def test_swatch_three_off_retypes_only_that_channel(self):
        color = (30, 136, 229)
        backend = FakeBackend()
        backend.swatch_results[color] = [(33, 136, 229)]
        state = make_state(1, 1)
        run(Image.new("RGB", (1, 1), color), state, backend)
        self.assertEqual(backend.channels[:2], [(0, 1, 2), (0,)])
        self.assertEqual(state["status"], "finished")

    def test_a_color_that_never_verifies_is_retried_until_paused_and_never_painted(self):
        color = (30, 136, 229)
        stop = threading.Event()

        class NeverMatches(FakeBackend):
            def read_swatch(self, point, settle_ms=0, expected=None, tolerance=0):
                if len(self.swatch_reads) >= 12:
                    stop.set()  # the person presses F6
                return super().read_swatch(point, settle_ms, expected, tolerance)

        backend = NeverMatches()
        backend.swatch_results[color] = [(102, 85, 85)] * 100
        state = make_state(1, 1)
        events = queue.Queue()
        with tempfile.TemporaryDirectory() as folder:
            run_paint(state, Image.new("RGB", (1, 1), color), backend, stop, events,
                      Path(folder) / "state.json")

        self.assertEqual(state["status"], "paused")
        self.assertGreater(len(backend.swatch_reads), 5)  # no longer stops at five tries
        self.assertNotIn(map_pixel_center(
            ((0, 0), (10, 0), (10, 10), (0, 10)), 0, 0, 1, 1), backend.painted)
        drained = []
        while not events.empty():
            drained.append(events.get_nowait())
        self.assertTrue(any(event["type"] == "warning" and "retrying" in event["message"]
                            for event in drained))
        self.assertFalse(any(event["type"] == "error" for event in drained))
        self.assertTrue(any(wait >= 100 for wait in backend.waits))  # backs off

    def test_a_color_that_verifies_on_a_later_try_is_painted(self):
        color = (30, 136, 229)
        backend = FakeBackend()
        backend.swatch_results[color] = [(102, 85, 85)] * 7
        state = make_state(1, 1)

        run(Image.new("RGB", (1, 1), color), state, backend)

        self.assertEqual(state["status"], "finished")
        self.assertEqual(len(backend.colors), 8)
        self.assertEqual(list(backend.painted.values()), [color])

    def test_missing_swatch_warns_once_and_paints_without_reads(self):
        backend = FakeBackend()
        state = make_state(2, 1, swatch=None)
        events = run(Image.new("RGB", (2, 1), (10, 120, 30)), state, backend)

        self.assertEqual(state["status"], "finished")
        self.assertEqual(backend.swatch_reads, [])
        warnings = [event for event in events if event["type"] == "warning"]
        self.assertEqual(len(warnings), 1)
        self.assertIn("Color swatch", warnings[0]["message"])

    def test_long_runs_use_drag_without_clicking_each_cell(self):
        red, green = (200, 10, 10), (10, 200, 10)
        image = stripe_image([red] * 18 + [green] * 2)
        backend = FakeBackend()
        state = make_state(20, 1)
        run(image, state, backend)

        self.assertEqual(backend.clicks, [])
        self.assertEqual(backend.colors, [red, green])
        # A value is judged on a sample of cells, so 20 cells keep the safe
        # starting speed for the whole run.
        self.assertEqual(backend.drag_intervals[0], PACE_START_INTERVAL_MS)
        self.assertEqual(backend.drag_intervals[1], PACE_START_INTERVAL_MS)
        self.assertEqual(len(backend.painted), 20)
    def test_checkpoint_resume_starts_after_finished_cells(self):
        color = (40, 120, 200)
        image = Image.new("RGB", (6, 1), color)
        backend = FakeBackend()
        # Simulate the previous session: the first three cells are already
        # painted. The startup scan confirms them, so the resume skips them.
        for x in range(3):
            backend.painted[(5 + 10 * x, 5)] = color
        state = make_state(6, 1)
        state["next_index"] = 3
        run(image, state, backend)

        first_paint = next(event for event in backend.events if event[0] == "paint")
        self.assertEqual(first_paint[1], (35, 5))
        self.assertEqual(len(backend.painted), 6)

    def test_startup_scan_repaints_cells_that_only_look_correct_under_shadow(self):
        color = (37, 141, 232)
        shadowed = (15, 118, 216)
        image = Image.new("RGB", (2, 1), color)
        points = [map_pixel_center(((0, 0), (20, 0), (20, 10), (0, 10)),
                                  x, 0, 2, 1) for x in range(2)]

        class ShadowedBackend(FakeBackend):
            def read_cells(self, locations, radius=1):
                return [shadowed for _point in locations]

        backend = ShadowedBackend()
        backend.painted.update({point: shadowed for point in points})
        state = make_state(2, 1)
        run(image, state, backend)

        painted_events = [event for event in backend.events if event[0] == "paint"]
        self.assertTrue(painted_events)
        self.assertEqual(backend.colors, [color])
        self.assertEqual(state["status"], "finished")

    def test_nearly_finished_canvas_only_paints_the_bad_cells(self):
        color = (40, 120, 200)
        image = Image.new("RGB", (10, 2), color)
        state = make_state(10, 2)

        class ReadableBackend(FakeBackend):
            def read_cells(self, points, radius=1):
                read = self.read_area if radius == 0 else self.read_pixel
                return [read(*point) for point in points]

        backend = ReadableBackend()
        points = [map_pixel_center(((0, 0), (100, 0), (100, 20), (0, 20)), x, y, 10, 2)
                  for y in range(2) for x in range(10)]
        for point in points:
            backend.painted[point] = color
        missing = {points[4], points[15]}
        for point in missing:
            backend.painted[point] = (0, 0, 0)

        events = run(image, state, backend)
        audit_done = [event for event in events if event["type"] == "audit_done"]

        # The pre-paint scan selects the two missing cells before painting.
        self.assertEqual(audit_done[0]["flagged"], 0)
        self.assertEqual(audit_done[0]["fixed"], 0)
        paint_events = {point for kind, point in backend.events if kind == "paint"}
        self.assertTrue(missing <= paint_events)
        self.assertEqual(backend.colors, [color])
        self.assertTrue(all(backend.painted[point] == color for point in points))
        self.assertEqual(state["next_index"], 20)
    def test_sparse_prepainted_cells_are_skipped_during_resume(self):
        color = (40, 120, 200)
        image = Image.new("RGB", (10, 2), color)
        state = make_state(10, 2)

        class ReadableBackend(FakeBackend):
            def read_cells(self, points, radius=1):
                read = self.read_area if radius == 0 else self.read_pixel
                return [read(*point) for point in points]

        backend = ReadableBackend()
        points = [map_pixel_center(((0, 0), (100, 0), (100, 20), (0, 20)), x, y, 10, 2)
                  for y in range(2) for x in range(10)]
        for point in points[:4]:
            backend.painted[point] = color
        state["next_index"] = 2

        run(image, state, backend)

        self.assertEqual(len(backend.painted), 20)
        self.assertEqual(state["status"], "finished")
        self.assertEqual(state["next_index"], 20)
        paint_events = {point for kind, point in backend.events if kind == "paint"}
        self.assertTrue(set(points[4:]) <= paint_events)
        self.assertFalse(paint_events & set(points[:4]))
    def test_audit_heals_cells_that_were_never_painted(self):
        color = (40, 120, 200)
        image = Image.new("RGB", (4, 1), color)
        backend = FakeBackend()
        state = make_state(4, 1)
        state["next_index"] = 2
        events = run(image, state, backend)

        color_audit = [event for event in events if event["type"] == "color_audit_done"]
        self.assertEqual(color_audit[0]["rounds"], 0)
        self.assertEqual(color_audit[0]["remaining"], 0)
        self.assertEqual(len(backend.painted), 4)

    def test_audit_repaints_a_cell_that_lost_its_colour(self):
        color = (140, 80, 40)
        image = Image.new("RGB", (2, 2), color)
        point = map_pixel_center(((0, 0), (20, 0), (20, 20), (0, 20)), 1, 0, 2, 2)

        class LyingBackend(FakeBackend):
            def __init__(self, liar):
                super().__init__()
                self.liar = liar
                self.lie = None
                self.paints = 0

            def read_pixel(self, x, y):
                if self.lie is not None and (x, y) == self.lie:
                    return (0, 0, 0)
                return super().read_pixel(x, y)

            def _paint(self, target):
                super()._paint(target)
                self.paints += 1
                if target == self.liar and self.paints > 4:
                    self.lie = None
                elif self.paints >= 4:
                    self.lie = self.liar

        backend = LyingBackend(point)
        state = make_state(2, 2)
        events = run(image, state, backend)
        color_audit = [event for event in events if event["type"] == "color_audit_done"]

        self.assertEqual(len(color_audit), 1)
        self.assertEqual(color_audit[0]["rounds"], 1)
        self.assertEqual(color_audit[0]["remaining"], 0)
        self.assertIn(("paint", point), backend.events)

    def test_audit_repeats_repairs_until_a_full_scan_is_clean(self):
        color = (60, 90, 120)
        image = Image.new("RGB", (10, 1), color)
        points = [map_pixel_center(((0, 0), (100, 0), (100, 10), (0, 10)), x, 0, 10, 1)
                  for x in range(10)]
        dropped = points[5]

        class IntermittentBackend(FakeBackend):
            def __init__(self):
                super().__init__()
                self.repair_attempts = 0

            def _paint(self, point):
                if point == getattr(self, "skip_point", None):
                    return
                super()._paint(point)

            def paint_path(self, targets, on_target=None):
                for index, target in enumerate(targets):
                    self.pos = target
                    if target == dropped and self.repair_attempts == 0:
                        self.repair_attempts += 1
                    else:
                        self._paint(target)
                    self.events.append(("paint", target))
                    if on_target is not None:
                        on_target(index)

        backend = IntermittentBackend()
        state = make_state(10, 1)
        events = run(image, state, backend)
        color_audit = [event for event in events if event["type"] == "color_audit_done"]

        self.assertEqual(state["status"], "finished")
        self.assertEqual(color_audit[0]["rounds"], 1)
        self.assertEqual(color_audit[0]["remaining"], 0)
        self.assertEqual(backend.painted[dropped], color)
        self.assertTrue(any(event["type"] == "finished" for event in events))

    def test_audit_with_unresolved_cells_never_reports_finished(self):
        color = (60, 90, 120)
        image = Image.new("RGB", (10, 1), color)
        points = [map_pixel_center(((0, 0), (100, 0), (100, 10), (0, 10)), x, 0, 10, 1)
                  for x in range(10)]
        unpaintable = points[5]

        class UnpaintableBackend(FakeBackend):
            def _paint(self, point):
                if point == unpaintable:
                    return
                super()._paint(point)

        backend = UnpaintableBackend()
        state = make_state(10, 1)
        events = run(image, state, backend)
        color_audit = [event for event in events if event["type"] == "color_audit_done"]

        self.assertEqual(state["status"], "finished")
        self.assertEqual(color_audit[0]["rounds"], 2)

        self.assertTrue(any(event["type"] == "finished" for event in events))
        warnings = [event for event in events if event["type"] == "warning"]
        self.assertTrue(any("still look wrong" in event["message"] for event in warnings))

    def test_audit_repairs_a_cell_missed_by_drag_after_color_finishes(self):
        color = (60, 90, 120)
        target = map_pixel_center(((0, 0), (100, 0), (100, 10), (0, 10)), 5, 0, 10, 1)

        class FirstDragMissBackend(FakeBackend):
            def __init__(self):
                super().__init__()
                self.missed = False

            def paint_path(self, targets, on_target=None):
                for index, point in enumerate(targets):
                    self.pos = point
                    if point == target and not self.missed:
                        self.missed = True
                    else:
                        self._paint(point)
                    self.events.append(("paint", point))
                    if on_target is not None:
                        on_target(index)

        backend = FirstDragMissBackend()
        state = make_state(10, 1)
        events = run(Image.new("RGB", (10, 1), color), state, backend)
        color_audit = [event for event in events if event["type"] == "color_audit_done"]

        self.assertEqual(color_audit[0]["rounds"], 1)
        self.assertEqual(color_audit[0]["remaining"], 0)
        self.assertEqual(backend.events.count(("paint", target)), 3)
        self.assertEqual(backend.button_violations, 0)
        self.assertTrue(all(interval == 8 for interval in backend.drag_intervals))
        self.assertEqual(len(backend.painted), 11)

    def test_repair_uses_one_pixel_nudge_at_teleported_stroke_entry(self):
        color = (60, 90, 120)
        target = map_pixel_center(((0, 0), (30, 0), (30, 10), (0, 10)), 1, 0, 3, 1)

        class MissFirstTargetBackend(FakeBackend):
            def __init__(self):
                super().__init__()
                self.missed = False

            def _paint(self, point):
                if point == target and not self.missed:
                    self.missed = True
                    return
                super()._paint(point)

        backend = MissFirstTargetBackend()
        events = run(Image.new("RGB", (3, 1), color), make_state(3, 1), backend)

        paint_points = {point for kind, point in backend.events if kind == "paint"}
        self.assertTrue({(target[0] - 1, target[1]), (target[0] + 1, target[1])} & paint_points)
        self.assertEqual(
            [event["remaining"] for event in events
             if event["type"] == "color_audit_done"][0], 0)

    def test_repair_does_not_nudge_when_cell_centers_are_extra_small(self):
        color = (60, 90, 120)
        target = map_pixel_center(((0, 0), (6, 0), (6, 2), (0, 2)), 1, 0, 3, 1)
        state = make_state(3, 1)
        state.update(top_right=[6, 0], bottom_right=[6, 2], bottom_left=[0, 2])

        class MissFirstTargetBackend(FakeBackend):
            def __init__(self):
                super().__init__()
                self.missed = False

            def _paint(self, point):
                if point == target and not self.missed:
                    self.missed = True
                    return
                super()._paint(point)

        backend = MissFirstTargetBackend()
        run(Image.new("RGB", (3, 1), color), state, backend)

        paint_points = {point for kind, point in backend.events if kind == "paint"}
        self.assertNotIn((target[0] - 1, target[1]), paint_points)
        self.assertNotIn((target[0] + 1, target[1]), paint_points)

    def test_color_corrections_use_their_own_drag_interval(self):
        color = (60, 90, 120)
        target = map_pixel_center(((0, 0), (30, 0), (30, 10), (0, 10)), 1, 0, 3, 1)

        class MissFirstTargetBackend(FakeBackend):
            def __init__(self):
                super().__init__()
                self.missed = False

            def left_down(self):
                self.stroke_intervals.append(self.drag_event_interval_ms)
                super().left_down()

            def _paint(self, point):
                if point == target and not self.missed:
                    self.missed = True
                    return
                super()._paint(point)

        backend = MissFirstTargetBackend()
        state = make_state(3, 1)
        state["paint_settings"]["drag_event_interval_ms"] = 7
        run(Image.new("RGB", (3, 1), color), state, backend)

        # Repairs move at 1.5x the learned paint speed.
        self.assertEqual(backend.stroke_intervals, [7, 7, 10.5, 10.5])

    def test_single_cell_repairs_use_paced_motion_without_teleporting(self):
        color = (60, 90, 120)
        point = map_pixel_center(((0, 0), (10, 0), (10, 10), (0, 10)),
                                0, 0, 1, 1)

        class MissFirstPaintBackend(FakeBackend):
            def __init__(self):
                super().__init__()
                self.missed = False

            def _paint(self, target):
                if target == point and not self.missed:
                    self.missed = True
                    return
                super()._paint(target)

        backend = MissFirstPaintBackend()
        state = make_state(1, 1)
        state["paint_settings"]["drag_event_interval_ms"] = 19
        run(Image.new("RGB", (1, 1), color), state, backend)

        repair_moves = [event for event in backend.events
                        if event[0] == "paced_move"]
        self.assertTrue(repair_moves)
        self.assertTrue(all(event[1][2] == 28.5 for event in repair_moves))
        # The first pass may jump onto the cell; the repair must glide in.
        first_up = next(i for i, event in enumerate(backend.events)
                        if event[0] == "up" and event[1] == point)
        self.assertFalse(any(event == ("teleport", point)
                             for event in backend.events[first_up:]))

    def test_color_is_scanned_after_each_repair_attempt(self):
        color = (60, 90, 120)
        class NeverPaintsBackend(FakeBackend):
            def _paint(self, point):
                pass

            def paint_path(self, targets, on_target=None):
                self.drag_intervals.append(self.drag_event_interval_ms)
                if on_target:
                    for index, _target in enumerate(targets):
                        on_target(index)

        backend = NeverPaintsBackend()
        state = make_state(2, 1)
        state["paint_settings"]["max_audit_rounds"] = 2
        events = run(Image.new("RGB", (2, 1), color), state, backend)
        scans = [event for event in backend.events if event[0] == "read_cells"]
        audits = [event for event in events if event["type"] == "color_audit_done"]
        # two baseline + three colour audits + final check + its one recheck
        self.assertEqual(len(scans), 7)
        self.assertEqual(audits[0]["rounds"], 2)
        self.assertEqual(audits[0]["remaining"], 2)
        self.assertEqual(state["status"], "finished")

    def test_final_check_repairs_a_cell_the_colour_audit_gave_up_on(self):
        color = (60, 90, 120)
        target = map_pixel_center(((0, 0), (20, 0), (20, 10), (0, 10)), 1, 0, 2, 1)

        class StubbornCell(FakeBackend):
            # The cell takes paint only once the final scan has been read:
            # two baseline reads, three colour audits, then the final scan.
            def _paint(self, point):
                scans = sum(1 for event in self.events if event[0] == "read_cells")
                near = abs(point[0] - target[0]) <= 4 and abs(point[1] - target[1]) <= 4
                if near and scans < 6:
                    return
                if near:
                    point = target  # a press aimed at another part paints the whole cell
                super()._paint(point)

        backend = StubbornCell()
        state = make_state(2, 1)
        state["paint_settings"]["max_audit_rounds"] = 2
        events = run(Image.new("RGB", (2, 1), color), state, backend)
        done = [e for e in events if e["type"] == "audit_done"][-1]
        self.assertEqual((done["fixed"], done["remaining"]), (1, 0))
        self.assertIn(target, backend.painted)

    def test_final_check_finds_a_cell_whose_centre_reads_the_painted_neighbour(self):
        color = (60, 90, 120)
        target = map_pixel_center(((0, 0), (100, 0), (100, 10), (0, 10)), 5, 0, 10, 1)

        class OffsetCell(FakeBackend):
            # Presses on the cell centre land on the neighbour, so the centre
            # read shows paint although the cell itself is still bare.
            def _paint(self, point):
                if point == target:
                    return
                super()._paint(point)
                if abs(point[0] - target[0]) <= 4 and abs(point[1] - target[1]) <= 4:
                    for dx, dy in ((-4, -4), (4, -4), (-4, 4), (4, 4)):
                        super()._paint((target[0] + dx, target[1] + dy))  # whole cell

            def read_cells(self, points, radius=1):
                shown = super().read_cells(points, radius)
                if radius and self.painted:
                    return [color if point == target else pixel
                            for point, pixel in zip(points, shown)]
                return shown

        backend = OffsetCell()
        state = make_state(10, 1)
        events = run(Image.new("RGB", (10, 1), color), state, backend)
        done = [e for e in events if e["type"] == "audit_done"][-1]
        self.assertEqual((done["flagged"], done["fixed"], done["remaining"]), (1, 1, 0))
        aimed = [p for p in backend.painted
                 if p != target and abs(p[0] - target[0]) <= 4 and abs(p[1] - target[1]) <= 4]
        self.assertTrue(aimed)

    def test_repair_paints_only_the_flagged_cell_not_its_correct_neighbours(self):
        color = (60, 90, 120)
        points = [map_pixel_center(((0, 0), (100, 0), (100, 10), (0, 10)), x, 0, 10, 1)
                  for x in range(10)]
        target = points[5]

        class MissOnce(FakeBackend):
            missed = False

            def _paint(self, point):
                if point == target and not self.missed:
                    self.missed = True
                    return
                super()._paint(point)

        backend = MissOnce()
        run(Image.new("RGB", (10, 1), color), make_state(10, 1), backend)
        self.assertEqual(backend.painted[target], color)
        for point in points:
            if point != target:
                self.assertEqual(backend.events.count(("paint", point)), 1, point)

    def test_color_entry_speeds_up_in_small_steps(self):
        # Eight ms in one step (14.6 to 6.5) made the game ignore every entry
        # and one colour took 21 tries.
        pace = PaintPace(2, learned={"interval": 1.48, "hold": 0.0, "press": 16.67,
                                     "rgb_frame": 17.55, "rgb_type": 6.0, "learning": []},
                         cell_px=5.35)
        before = pace.rgb_frame
        for _ in range(200):
            pace.update_rgb(True, 5.35)
            self.assertLessEqual(before - pace.rgb_frame, 1.0 + 1e-9)
            before = pace.rgb_frame
        self.assertLess(pace.rgb_frame, 17.55)

    def test_every_retry_of_a_color_entry_waits_longer(self):
        color = (60, 90, 120)

        class Recording(FakeBackend):
            rgb_frame_ms = 0.0
            rgb_type_ms = 0.0

            def __init__(self):
                super().__init__()
                self.entry_waits = []

            def enter_rgb(self, *args, **kwargs):
                self.entry_waits.append((self.rgb_frame_ms, self.rgb_type_ms))
                super().enter_rgb(*args, **kwargs)

        backend = Recording()
        backend.swatch_results[color] = [(0, 0, 0), (0, 0, 0)]  # two entries read wrong
        state = make_state(2, 1)
        state["learned_pace"] = {"interval": 3.0, "hold": 6.0, "press": 16.0,
                                 "rgb_frame": 6.5, "rgb_type": 4.0, "learning": []}
        run(Image.new("RGB", (2, 1), color), state, backend)
        waits = backend.entry_waits
        self.assertGreaterEqual(len(waits), 3)
        self.assertEqual(waits[0], (6.5, 4.0))
        for earlier, later in zip(waits, waits[1:]):
            self.assertGreater(later[0], earlier[0])
            self.assertGreater(later[1], earlier[1])

    def test_a_one_colour_picture_learns_the_pace_while_it_is_painted(self):
        color = (60, 90, 120)
        backend = FakeBackend()
        state = make_state(40, 30)
        with self.assertLogs("babft_painter.painting", level="INFO") as logs:
            run(Image.new("RGB", (40, 30), color), state, backend)
        paces = [line for line in logs.output if "Paint pace (60, 90, 120)" in line]
        self.assertGreaterEqual(len(paces), 2)  # once per chunk, not once per colour
        self.assertEqual(state["status"], "finished")
        self.assertEqual(len(backend.painted), 40 * 30)

    def test_long_strokes_split_at_row_ends_and_short_tails_stay(self):
        from babft_image_painter.painting import _split_strokes
        rows = [[(x if y % 2 == 0 else 9 - x, y, True) for x in range(10)] for y in range(10)]
        serpentine = [[step for row in rows for step in row]]
        head, rest = _split_strokes(serpentine, 25)
        self.assertEqual([sum(len(stroke) for stroke in part) for part in (head, rest)],
                         [30, 70])  # cut after a whole row
        self.assertEqual(head[-1][-1][:2], (9, 2))
        self.assertEqual(_split_strokes(serpentine, 95), (serpentine, []))  # short tail stays

    def test_a_colour_is_repaired_before_the_next_colour_starts(self):
        red, green = (220, 20, 20), (20, 220, 20)
        red_point = map_pixel_center(((0, 0), (20, 0), (20, 10), (0, 10)),
                                    0, 0, 2, 1)

        class MissFirstRedBackend(FakeBackend):
            def __init__(self):
                super().__init__()
                self.missed_red = False

            def _paint(self, point):
                if point == red_point and not self.missed_red:
                    self.missed_red = True
                    return
                super()._paint(point)

        backend = MissFirstRedBackend()
        run(stripe_image([red, green]), make_state(2, 1), backend)

        self.assertEqual(backend.painted[red_point], red)
        repair_paint_index = max(index for index, event in enumerate(backend.events)
                                 if event == ("paint", red_point))
        next_color_index = next(index for index, event in enumerate(backend.events)
                                if event == ("rgb", green))
        self.assertLess(repair_paint_index, next_color_index)
        self.assertEqual(backend.clicks, [])

    def test_swatch_check_happens_off_canvas_once_per_color(self):
        red, green = (220, 20, 20), (20, 220, 20)
        backend = FakeBackend()
        run(stripe_image([red, green, red]), make_state(3, 1), backend)

        # The first colour of a run is read twice (nothing known about the
        # preview before it); a colour far from the previous one once.
        self.assertEqual([expected for _point, expected, _tol in backend.swatch_reads],
                         [red, red, green])
        self.assertTrue(all(position != (5, 5)
                            for position in backend.swatch_positions))
        self.assertEqual(backend.clicks, [])

    def test_single_cell_uses_button_hold_not_click(self):
        backend = FakeBackend()
        state = make_state(1, 1)
        run(Image.new("RGB", (1, 1), (90, 40, 200)), state, backend)

        self.assertEqual(backend.clicks, [])
        self.assertTrue(any(event[0] == "down" for event in backend.events))
        self.assertTrue(any(event[0] == "up" for event in backend.events))
        self.assertEqual(len(backend.painted), 1)

    def test_first_pass_run_holds_on_its_first_cell(self):
        from babft_image_painter.painting import PACE_START_HOLD_MS

        class WaypointBackend(FakeBackend):
            def paint_waypoints(self, waypoints, on_target=None, end_hold=True):
                self.events.append(("waypoints", end_hold))
                for index, (x, y, is_cell) in enumerate(waypoints):
                    self.pos = (x, y)
                    if is_cell:
                        self._paint((x, y))
                        if on_target is not None:
                            on_target(index)

            def wait(self, milliseconds):
                super().wait(milliseconds)
                self.events.append(("wait", milliseconds))

        backend = WaypointBackend()
        state = make_state(4, 3)
        image = Image.new("RGB", (4, 3), (255, 255, 255))
        for x in (1, 2, 3):
            image.putpixel((x, 1), (90, 40, 200))
        run(image, state, backend)
        names = [event for event in backend.events if event[0] in ("waypoints", "wait")]
        nudge = names.index(("waypoints", False))
        self.assertEqual(names[nudge + 1], ("wait", PACE_START_HOLD_MS))
        self.assertEqual(names[nudge + 2], ("waypoints", True))

    def test_first_run_learns_with_coarse_steps_and_drops_back_to_last_good(self):
        from babft_image_painter.painting import PaintPace
        pace = PaintPace(2, cell_px=7.0)
        for _ in range(3):
            drag_sample(pace)                # clean samples: coarse steps
        self.assertAlmostEqual(pace.interval, 1.1)
        drag_sample(pace, cells=20)          # not a judged sample yet
        self.assertAlmostEqual(pace.interval, 1.1)
        drag_sample(pace, 2)                 # 2 of 400 cost less than the step
        self.assertAlmostEqual(pace.interval, 0.8)
        drag_sample(pace, 40)                # 10%: no step pays for that
        self.assertAlmostEqual(pace.interval, 1.12)
        for _ in range(30):
            drag_sample(pace)                # settled: never below the failing value
        self.assertGreater(pace.interval, 0.8)
        self.assertEqual(PaintPace(7).interval, 7)
    def test_a_saved_pace_starts_at_the_saved_value_and_probes_from_there(self):
        from babft_image_painter.painting import PaintPace
        saved = {"interval": 0.9, "hold": 1.0, "press": 20.0, "rgb_frame": 5.0,
                 "rgb_type": 5.0, "learning": []}
        pace = PaintPace(2, learned=saved, cell_px=7.0)
        self.assertEqual(pace.snapshot(), saved)
        drag_sample(pace)                    # one judged sample, one step
        self.assertAlmostEqual(pace.interval, 0.8)
        drag_sample(pace, 2)                 # still cheaper than the step
        self.assertAlmostEqual(pace.interval, 0.6)
        drag_sample(pace, 40)                # a tenth missing: 40% slower at once
        self.assertAlmostEqual(pace.interval, 0.84)
        # A knob that was still learning when the run stopped keeps coarse steps.
        partial = PaintPace(2, learned=dict(saved, learning=["press"]))
        single_sample(partial)
        from babft_image_painter.painting import GAME_STEP_MS
        # A coarse step down, but never below one game step.
        self.assertAlmostEqual(partial.press, GAME_STEP_MS, places=2)
        drag_sample(partial)
        self.assertAlmostEqual(partial.interval, 0.8)
    def test_the_typing_wait_starts_at_the_saved_rgb_wait_and_only_goes_down(self):
        from babft_image_painter.painting import PaintPace
        # Saved before the typing wait existed (e.g. at 60 FPS).
        saved = {"interval": 2.8, "hold": 4.0, "press": 30.0, "rgb_frame": 23.0,
                 "learning": []}
        pace = PaintPace(3, learned=saved)
        self.assertEqual(pace.rgb_type, 23.0)
        pace.update_rgb(True, 7)
        self.assertEqual(pace.rgb_type, 21.0)           # searching: coarse steps
        self.assertEqual(pace.rgb_frame, 23.0)          # the activation wait is settled
        pace.update_rgb(True, 7)
        self.assertEqual(pace.rgb_type, 19.0)
        pace.update_rgb(False, 7, typing_failed=True)   # a cut value: back to what worked
        self.assertEqual(pace.rgb_type, 21.0)
        for _ in range(40):
            pace.update_rgb(True, 7)
        self.assertGreaterEqual(pace.rgb_type, 19.0)    # never again at the failing wait
        self.assertLessEqual(pace.rgb_type, 23.0)

    def test_an_inactive_field_moves_only_the_activation_wait(self):
        from babft_image_painter.painting import PaintPace, RGB_FRAME_FAILURES
        saved = {"interval": 0.9, "hold": 6.0, "press": 19.0, "rgb_frame": 18.0,
                 "rgb_type": 6.0, "learning": []}
        pace = PaintPace(3, learned=saved)
        for _ in range(RGB_FRAME_FAILURES):
            pace.update_rgb(False, 7)                   # 255: digits added to old text
        self.assertGreater(pace.rgb_frame, 18.0)
        self.assertEqual(pace.rgb_type, 6.0)
        pace.update_rgb(False, 7, typing_failed=True)   # one rare cut value: noise
        self.assertEqual(pace.rgb_type, 6.0)
        pace.update_rgb(False, 7, typing_failed=True)   # two in ten: too short
        self.assertGreater(pace.rgb_type, 6.0)

    def test_a_cut_value_is_told_apart_from_an_inactive_field(self):
        color = (173, 40, 90)
        backend = FakeBackend()
        backend.rgb_frame_ms = backend.rgb_type_ms = 17
        backend.swatch_results[color] = [(17, 40, 90)]   # Enter came before the last digit
        state = make_state(1, 1)
        state["learned_pace"] = {"interval": 0.9, "hold": 6.0, "press": 19.0,
                                 "rgb_frame": 18.0, "rgb_type": 6.0, "learning": ["rgb_type"]}
        run(Image.new("RGB", (1, 1), color), state, backend)
        self.assertEqual(state["status"], "finished")
        self.assertEqual(state["learned_pace"]["rgb_frame"], 18.0)
        self.assertGreater(state["learned_pace"]["rgb_type"], 6.0)
        # The retry after the cut value waited longer than the learned wait.
        self.assertGreater(backend.rgb_type_ms, state["learned_pace"]["rgb_type"])

    def test_a_lag_at_a_proven_speed_does_not_lock_the_speed_out(self):
        from babft_image_painter.painting import PaintPace, KNOB_LAG_PROOF
        saved = {"interval": 0.5, "hold": 6.0, "press": 19.0, "rgb_frame": 17.0,
                 "rgb_type": 6.0, "learning": []}
        pace = PaintPace(2, learned=saved, cell_px=7.0)
        for _ in range(KNOB_LAG_PROOF):      # clean at the fastest it allows
            drag_sample(pace)
        self.assertAlmostEqual(pace.interval, 0.5)
        drag_sample(pace, 40)                # a lag at a speed that worked
        self.assertGreater(pace.interval, 0.5)
        self.assertNotIn("floors", pace.snapshot())
        drag_sample(pace)                    # lag over: straight back
        self.assertAlmostEqual(pace.interval, 0.5)
    def test_after_a_lag_the_speed_goes_straight_back(self):
        from babft_image_painter.painting import PaintPace
        saved = {"interval": 0.5, "hold": 6.0, "press": 19.0, "rgb_frame": 17.0,
                 "rgb_type": 6.0, "learning": []}
        pace = PaintPace(2, learned=saved, cell_px=7.0)
        for _ in range(3):
            drag_sample(pace)                # proven at the fastest it allows
        drag_sample(pace, 40)                # lag at the saved speed
        lagging = pace.interval
        self.assertGreater(lagging, 0.5)
        self.assertEqual(pace.snapshot()["interval"], 0.5)   # a stop now keeps 0.5
        drag_sample(pace)                    # lag over: back at once
        self.assertAlmostEqual(pace.interval, 0.5)
        self.assertNotIn("floors", pace.snapshot())
    def test_a_game_that_only_gets_slower_saves_the_slower_value(self):
        # Failures that keep coming are not one lag passing: without
        # recording the limit the value climbed all run and the run still
        # saved the old one, so every later run paid the climb again.
        from babft_image_painter.painting import PaintPace
        saved = {"interval": 0.9, "hold": 6.0, "press": 19.0, "rgb_frame": 17.0,
                 "rgb_type": 6.0, "learning": []}
        pace = PaintPace(2, learned=saved, cell_px=7.0)
        for _ in range(4):
            drag_sample(pace, 40)
        self.assertGreater(pace.snapshot()["interval"], 0.9)
        self.assertGreater(pace.snapshot()["floors"]["interval"], 0.9)
    def test_a_game_that_stays_slower_gets_a_new_limit(self):
        from babft_image_painter.painting import PaintPace
        saved = {"interval": 0.9, "hold": 6.0, "press": 19.0, "rgb_frame": 17.0,
                 "rgb_type": 6.0, "learning": []}
        pace = PaintPace(2, learned=saved, cell_px=7.0)
        for _ in range(30):                  # e.g. FPS dropped for good
            drag_sample(pace, 40 if pace.interval < 1.0 else 1)
        self.assertGreaterEqual(pace.interval, 1.0)
        self.assertGreaterEqual(pace.snapshot()["floors"]["interval"], 1.0)
    def test_a_faster_game_drops_the_saved_limit_within_a_run(self):
        from babft_image_painter.painting import PaintPace
        # Learned at 60 FPS (limit 2.6), now played at 240 FPS (limit 0.84).
        saved = {"interval": 2.7, "hold": 6.0, "press": 19.0, "rgb_frame": 17.0,
                 "rgb_type": 6.0, "learning": [], "floors": {"interval": 2.6}}
        pace = PaintPace(3, learned=saved, cell_px=7.0)
        for _ in range(30):
            drag_sample(pace, 40 if pace.interval < 0.84 else 1)
        self.assertLess(pace.interval, 1.2)
    def test_the_speed_limit_is_kept_for_the_next_run(self):
        from babft_image_painter.painting import PaintPace
        saved = {"interval": 0.9, "hold": 6.0, "press": 19.0, "rgb_frame": 17.0,
                 "rgb_type": 6.0, "learning": []}
        failures = []

        def one_run(saved, limit=0.85, samples=12):
            pace = PaintPace(2, learned=saved, cell_px=7.0)
            for _ in range(samples):
                if pace.interval < limit:    # this game cannot go faster
                    failures.append(pace.interval)
                    drag_sample(pace, 40)
                else:
                    drag_sample(pace, 1)
            return pace.snapshot()

        saved = one_run(saved)
        self.assertGreaterEqual(saved["floors"]["interval"], 0.85)
        first_run = len(failures)
        for _ in range(3):
            saved = one_run(saved)
            self.assertGreaterEqual(saved["interval"], 0.85)
        # Each later run checks one small step below the limit at most once.
        self.assertLessEqual(len(failures) - first_run, 3)
    def test_a_faster_game_is_found_within_a_few_samples(self):
        # Saved at 60 FPS, now playing at 144 FPS: the probes grow.
        saved = {"interval": 2.8, "hold": 4.0, "press": 57.33, "rgb_frame": 23.0,
                 "learning": []}
        pace = PaintPace(3, learned=saved, cell_px=7.0)
        speeds = []
        for _ in range(8):
            drag_sample(pace)
            speeds.append(pace.interval)
        self.assertEqual(speeds, sorted(speeds, reverse=True))
        self.assertLess(pace.interval, 1.5)
        drag_sample(pace, 40)                # too fast: back to what worked
        self.assertGreater(pace.interval, speeds[-1])
    def test_many_misses_back_off_by_a_big_step(self):
        from babft_image_painter.painting import PaintPace
        saved = {"interval": 0.9, "hold": 1.0, "press": 20.0, "rgb_frame": 17.0,
                 "learning": []}
        pace = PaintPace(2, learned=saved)   # 240 FPS values on a 60 FPS game
        drag_sample(pace, 120)               # 30% of the sample missed
        self.assertAlmostEqual(pace.interval, 1.26)
        single_sample(pace, 60)
        self.assertAlmostEqual(pace.press, 28.0)
    def test_jump_hold_shortens_and_backs_off(self):
        from babft_image_painter.painting import PaintPace
        hold = PaintPace(2)
        start = hold.hold
        jump_sample(hold)                    # a clean sample of stroke starts
        self.assertLess(hold.hold, start)
        shortened = hold.hold
        # A 2 ms step saves 2 ms on every cell that waits it, so it is worth
        # keeping while the misses it adds cost less than that: at a measured
        # ~93 ms a repair, about two cells in a hundred.
        jump_sample(hold, 1)
        faster = hold.hold
        self.assertLess(faster, shortened)
        jump_sample(hold, 25)                # a quarter missing: nothing pays
        self.assertGreater(hold.hold, faster)
        for _ in range(20):
            jump_sample(hold)
        self.assertGreater(hold.hold, faster)
    def test_single_press_hold_shortens_until_single_cells_miss(self):
        from babft_image_painter.painting import PaintPace, SINGLE_PRESS_HOLD_MS
        pace = PaintPace(2)
        self.assertAlmostEqual(pace.press, SINGLE_PRESS_HOLD_MS)
        for _ in range(4):
            single_sample(pace)
        shortened = pace.press
        self.assertLess(shortened, SINGLE_PRESS_HOLD_MS)
        single_sample(pace, 1)               # cheaper than the step it keeps
        self.assertLessEqual(pace.press, shortened)
        single_sample(pace, 30)              # a third missing: back off
        self.assertGreater(pace.press, shortened)
        for _ in range(20):
            single_sample(pace)
        self.assertGreater(pace.press, shortened)
    def test_rgb_frame_wait_follows_entry_results_and_drag_speed(self):
        from babft_image_painter.painting import PaintPace, RGB_FRAME_MS, RGB_FRAME_MIN_MS
        fast = PaintPace(0.6)               # 240 FPS-like drag speed
        for _ in range(60):
            fast.update_rgb(True, 7)
        self.assertAlmostEqual(fast.rgb_frame, RGB_FRAME_MIN_MS)
        fast.update_rgb(False, 7)
        fast.update_rgb(False, 7)           # occasional failures: noise
        self.assertAlmostEqual(fast.rgb_frame, RGB_FRAME_MIN_MS)
        fast.update_rgb(False, 7)           # 3 in 10: too short, back off
        self.assertGreater(fast.rgb_frame, RGB_FRAME_MIN_MS + 1)
        slow = PaintPace(2.8)               # 60 FPS-like drag speed
        for _ in range(60):
            slow.update_rgb(True, 7)
        self.assertGreaterEqual(slow.rgb_frame, 2.8 * 7 / 2)
        self.assertLessEqual(slow.rgb_frame, RGB_FRAME_MS)

    def test_final_audit_trusts_cells_that_still_look_as_verified(self):
        near_white, white = (222, 251, 255), (247, 255, 255)

        class LiftedGame(FakeBackend):
            # The game lifts typed RGB (+28, clipped). Once the white-ish
            # colour is on the canvas, the near-white cells read pure white
            # too, exactly like that colour (as in the game's final audit).
            def read_pixel(self, x, y):
                if (x, y) not in self.painted:
                    return (255, 255, 255)
                color = self.painted[(x, y)]
                if color == near_white and white in self.painted.values():
                    return (255, 255, 255)
                return tuple(min(255, v + 28) for v in color)

        backend = LiftedGame()
        state = make_state(6, 4)
        state["paint_settings"]["color_probe"] = True
        image = Image.new("RGB", (6, 4), (20, 60, 200))
        for x in range(6):
            image.putpixel((x, 1), near_white)
            image.putpixel((x, 2), white)
            image.putpixel((x, 3), (200, 40, 40))
        events = run(image, state, backend)
        self.assertEqual(state["status"], "finished")
        self.assertFalse([e for e in events if e.get("type") == "audit_fix"])

    def test_bridge_drags_through_a_cell_of_a_later_colour(self):
        red, blue = (200, 10, 10), (10, 10, 200)
        backend = FakeBackend()
        state = make_state(3, 1)
        run(stripe_image([red, blue, red]), state, backend)
        quad = ((0, 0), (30, 0), (30, 10), (0, 10))
        points = [map_pixel_center(quad, x, 0, 3, 1) for x in range(3)]
        # Red is one held drag through the blue cell, blue repaints it later.
        red_downs = [event for event in backend.events[:backend.events.index(("rgb", blue))]
                     if event[0] == "down"]
        self.assertEqual(len(red_downs), 1)
        self.assertEqual([backend.painted[point] for point in points], [red, blue, red])

    def test_no_bridge_through_cells_of_an_earlier_colour(self):
        red, blue = (200, 10, 10), (10, 10, 200)
        backend = FakeBackend()
        state = make_state(4, 1)
        # Blue (first on the canvas) is painted before red, so red must not
        # drag through it.
        run(stripe_image([blue, red, blue, red]), state, backend)
        quad = ((0, 0), (40, 0), (40, 10), (0, 10))
        points = [map_pixel_center(quad, x, 0, 4, 1) for x in range(4)]
        self.assertEqual([backend.painted[point] for point in points],
                         [blue, red, blue, red])
        blue_done = backend.events.index(("rgb", red))
        later = backend.events[blue_done:]
        self.assertNotIn(("paint", points[2]), later)

    def test_colour_order_chains_shared_rgb_channels(self):
        from babft_image_painter.painting import _order_by_shared_channels
        groups = [((10, 20, 30), [0]), ((99, 98, 97), [1]),
                  ((10, 20, 31), [5]), ((10, 50, 31), [9])]
        ordered = [color for color, _ in _order_by_shared_channels(groups)]
        self.assertEqual(ordered, [(10, 20, 30), (10, 20, 31), (10, 50, 31), (99, 98, 97)])
        self.assertEqual(_order_by_shared_channels([]), [])

    def test_first_pass_jump_gets_a_held_nudge_without_end_hold(self):
        # In game a press right after a jump can land on the old pointer
        # position; a one-pixel held move inside the cell fixes it.
        class WaypointBackend(FakeBackend):
            def __init__(self):
                super().__init__()
                self.waypoint_calls = []

            def paint_waypoints(self, waypoints, on_target=None, end_hold=True):
                self.waypoint_calls.append((list(waypoints), end_hold, self.button_is_down))
                for index, (x, y, is_cell) in enumerate(waypoints):
                    self.pos = (x, y)
                    if is_cell:
                        self._paint((x, y))
                        if on_target is not None:
                            on_target(index)

        backend = WaypointBackend()
        state = make_state(3, 3)
        image = Image.new("RGB", (3, 3), (255, 255, 255))
        image.putpixel((1, 1), (90, 40, 200))
        run(image, state, backend)
        nudges = [call for call in backend.waypoint_calls if call[1] is False]
        self.assertTrue(nudges)
        state_point = None
        for waypoints, _end_hold, held in nudges:
            if backend.painted.get(waypoints[1][:2]) == (90, 40, 200):
                state_point = (waypoints, held)
        self.assertIsNotNone(state_point)
        waypoints, held = state_point
        self.assertTrue(held)
        self.assertFalse(waypoints[0][2])
        self.assertTrue(waypoints[1][2])
        self.assertNotEqual(waypoints[0][:2], waypoints[1][:2])

    def test_direct_paint_needs_no_repair_round_when_all_land(self):
        color = (90, 40, 200)
        backend = FakeBackend()
        state = make_state(10, 1)
        events = run(Image.new("RGB", (10, 1), color), state, backend)
        audit_done = [event for event in events if event["type"] == "audit_done"]
        self.assertEqual(audit_done[0]["remaining"], 0)
        self.assertEqual(audit_done[0]["rounds"], 0)
        self.assertEqual(len(backend.painted), 10)

    def test_incomplete_screen_sample_aborts_instead_of_silently_passing_audit(self):
        color = (60, 90, 120)

        class ShortReadBackend(FakeBackend):
            reads = 0

            def read_cells(self, points, radius=1):
                self.reads += 1
                if self.reads == 2:
                    return []
                return super().read_cells(points, radius)

        backend = ShortReadBackend()
        state = make_state(2, 1)
        run(Image.new("RGB", (2, 1), color), state, backend)

        self.assertEqual(state["status"], "paused")
        self.assertEqual(backend.colors, [])
        self.assertEqual(backend.painted, {})


class SkipTransparentTests(unittest.TestCase):
    RED, GREEN = (210, 20, 20), (20, 210, 20)

    @staticmethod
    def points(count):
        quad = ((0, 0), (count * 10, 0), (count * 10, 10), (0, 10))
        return [map_pixel_center(quad, x, 0, count, 1) for x in range(count)]

    def test_skipped_cells_are_never_touched_and_the_run_finishes_clean(self):
        image = stripe_image([self.RED, self.GREEN, self.GREEN, self.RED])
        backend = FakeBackend()
        events = run(image, make_state(4, 1), backend, skip={1, 2})
        points = self.points(4)
        self.assertEqual(backend.painted.get(points[0]), self.RED)
        self.assertEqual(backend.painted.get(points[3]), self.RED)
        self.assertNotIn(points[1], backend.painted)
        self.assertNotIn(points[2], backend.painted)
        self.assertNotIn(self.GREEN, backend.colors)
        finished = [event for event in events if event["type"] == "finished"]
        self.assertEqual(len(finished), 1)
        self.assertEqual(len(finished[0]["audit"]["remaining"]), 0)

    def test_the_top_left_cell_is_always_painted(self):
        image = stripe_image([self.RED, self.GREEN])
        backend = FakeBackend()
        run(image, make_state(2, 1), backend, skip={0, 1})
        points = self.points(2)
        self.assertEqual(backend.painted.get(points[0]), self.RED)
        self.assertNotIn(points[1], backend.painted)

    def test_a_resume_counts_skipped_cells_as_done(self):
        image = stripe_image([self.RED, self.GREEN, self.GREEN, self.RED])
        backend = FakeBackend()
        state = make_state(4, 1)
        run(image, state, backend, skip={1, 2})
        again = FakeBackend()
        again.painted = dict(backend.painted)
        events = run(image, make_state(4, 1), again, skip={1, 2})
        self.assertEqual(again.colors, [])
        self.assertEqual([e for e in events if e["type"] == "finished"][0]["index"], 4)


class HeldButtonColorAuditTests(unittest.TestCase):
    def test_each_drag_runs_between_button_down_and_up(self):
        color = (90, 40, 200)
        backend = FakeBackend()
        run(Image.new("RGB", (10, 1), color), make_state(10, 1), backend)

        down = [index for index, event in enumerate(backend.events) if event[0] == "down"]
        up = [index for index, event in enumerate(backend.events) if event[0] == "up"]
        drag = [index for index, event in enumerate(backend.events) if event[0] == "paint"]
        self.assertTrue(drag)
        self.assertLess(down[0], drag[0])
        self.assertGreater(up[-1], drag[-1])
        self.assertEqual(backend.clicks, [])
        self.assertEqual(backend.button_violations, 0)

    def test_skewed_row_uses_one_continuous_diagonal_button_hold(self):
        color = (90, 40, 200)
        backend = FakeBackend()
        mapping = {(x, 0): (x * 10, x) for x in range(4)}
        state = make_state(4, 1)
        original_map = map_pixel_center

        def mapped(rectangle, x, y, width, height):
            if (width, height) == (4, 1):
                return mapping[(x, y)]
            return original_map(rectangle, x, y, width, height)

        with patch("babft_image_painter.painting.map_pixel_center",
                   side_effect=mapped):
            run(Image.new("RGB", (4, 1), color), state, backend)

        self.assertEqual(backend.button_violations, 0)
        self.assertEqual([event[1] for event in backend.events if event[0] == "down"],
                         [(0, 0)])
        up_events = [event[1] for index, event in enumerate(backend.events)
                     if event[0] == "up" and any(
                         prior[0] == "down" for prior in backend.events[:index])]
        self.assertTrue(up_events)
        self.assertEqual(up_events[0], (30, 3))
        self.assertEqual(backend.clicks, [])

    def test_color_audit_starts_after_all_color_strokes(self):
        red, blue = (200, 10, 10), (10, 10, 200)
        image = stripe_image([red, blue, red, blue, red, blue])
        backend = FakeBackend()
        state = make_state(6, 1)
        events = run(image, state, backend)

        red_points = {map_pixel_center(((0, 0), (60, 0), (60, 10), (0, 10)), x, 0, 6, 1)
                      for x in (0, 2, 4)}
        blue_points = {map_pixel_center(((0, 0), (60, 0), (60, 10), (0, 10)), x, 0, 6, 1)
                       for x in (1, 3, 5)}
        # Bridges may drag red through the blue cells (blue repaints them
        # later), but no blue paint exists when the red audit reads.
        self.assertTrue(any(
            all(painted.get(point) == red for point in red_points)
            and not any(painted.get(point) == blue for point in blue_points)
            for painted in backend.paint_snapshots_at_reads))
        self.assertEqual(state["status"], "finished")
        self.assertTrue(any(event["type"] == "color_audit_done" for event in events))

class CalibrationValidationTests(unittest.TestCase):
    def test_all_four_canvas_corners_are_required(self):
        state = make_state(2, 2)
        state["top_right"] = None
        with self.assertRaisesRegex(ValueError, "four canvas corners"):
            validate_calibration(state, (2, 2))

    def test_canvas_corners_outside_current_window_are_rejected(self):
        state = default_state()
        state.update(
            top_left=[515, 347], top_right=[1089, 348],
            bottom_right=[1089, 922], bottom_left=[514, 922],
            columns=80, rows=80, next_index=0,
            rgb_fields=[[100, 100], [120, 100], [140, 100]],
        )
        with self.assertRaisesRegex(ValueError, "outside the Roblox window"):
            validate_calibration(state, (80, 80), screen_bounds=(458, 42, 1258, 641))

    def test_duplicate_target_hidden_on_far_edge_is_rejected(self):
        state = make_state(2, 2)
        mapping = {
            (0, 0): (10, 10), (1, 0): (20, 10),
            (0, 1): (10, 20), (1, 1): (10, 20),
        }
        with patch("babft_image_painter.painting.map_pixel_center",
                   side_effect=lambda *args: mapping[(args[1], args[2])]):
            with self.assertRaisesRegex(ValueError, "share screen positions"):
                validate_calibration(state, (2, 2))


class SwatchGuardTests(unittest.TestCase):
    def backend(self):
        backend = DesktopBackend(
            cursor_position=lambda: (0, 0), mouse_input=lambda *a, **k: None,
            mouse_jump=lambda *a, **k: None, pixel_reader=lambda x, y: (1, 2, 3),
            key_press=lambda key: None)
        backend.swatch_point = (400, 300)
        return backend

    def test_the_pointer_never_moves_onto_the_colour_bar(self):
        backend = self.backend()
        with self.assertRaises(PaintInterrupted):
            backend.move_to(410, 310)
        with self.assertRaises(PaintInterrupted):
            backend.click(405, 295)

    def test_nearby_canvas_cells_are_still_allowed(self):
        self.assertFalse(self.backend()._swatch_conflict(430, 300))


if __name__ == "__main__":
    unittest.main()


class ToneMappedBackend(FakeBackend):
    """The game shows every typed RGB brighter, clipped at 255."""

    lift = 20

    def read_pixel(self, x, y):
        painted = self.painted.get((x, y), (0, 0, 0))
        return tuple(min(255, value + self.lift) for value in painted)


class ColorProbeTests(unittest.TestCase):
    def probe_state(self, width, height):
        state = make_state(width, height)
        state["paint_settings"]["color_probe"] = True
        return state

    def test_probe_measures_every_color_and_ends_on_the_first_cell_color(self):
        a, b, c = (10, 60, 110), (200, 30, 90), (40, 220, 140)
        backend = ToneMappedBackend()
        state = self.probe_state(3, 1)

        run(stripe_image([a, b, c]), state, backend)

        # Each RGB is entered once: the probe and the painting share it.
        self.assertEqual(backend.colors, [b, c, a])
        looks = {tuple(k): tuple(v) for k, v in state["color_probe"]}
        self.assertEqual(looks, {color: tuple(v + 20 for v in color)
                                 for color in (a, b, c)})
        self.assertEqual(state["status"], "finished")
        cell_0 = map_pixel_center(((0, 0), (30, 0), (30, 10), (0, 10)), 0, 0, 3, 1)
        self.assertEqual(backend.painted[cell_0], a)

    def test_an_interrupted_probe_leaves_cell_0_wrong_and_the_next_start_paints_it(self):
        a, b, c, d = (10, 60, 110), (200, 30, 90), (40, 220, 140), (90, 90, 250)
        stop = threading.Event()

        class PausedMidProbe(ToneMappedBackend):
            def read_swatch(self, point, settle_ms=0, expected=None, tolerance=0):
                if len(self.swatch_reads) >= 3:
                    stop.set()  # Roblox loses focus while the colours are measured
                return super().read_swatch(point, settle_ms, expected, tolerance)

        backend = PausedMidProbe()
        state = self.probe_state(4, 1)
        events = queue.Queue()
        with tempfile.TemporaryDirectory() as folder:
            run_paint(state, stripe_image([a, b, c, d]), backend, stop, events,
                      Path(folder) / "state.json")
        cell_0 = map_pixel_center(((0, 0), (40, 0), (40, 10), (0, 10)), 0, 0, 4, 1)
        self.assertEqual(state["status"], "paused")
        self.assertNotEqual(backend.painted.get(cell_0), a)

        run(stripe_image([a, b, c, d]), state, backend)

        self.assertEqual(state["status"], "finished")
        self.assertEqual(backend.painted[cell_0], a)
        quad = ((0, 0), (40, 0), (40, 10), (0, 10))
        self.assertEqual([backend.painted[map_pixel_center(quad, x, 0, 4, 1)]
                          for x in range(4)], [a, b, c, d])

    def test_a_resume_after_a_paused_restart_keeps_the_looks_already_measured(self):
        # F7, then a new start that is paused: the restart has begun, so the
        # next F6 resumes it and only measures the colours still missing.
        a, b, c, d = (10, 60, 110), (200, 30, 90), (40, 220, 140), (90, 90, 250)
        stop = threading.Event()

        class PausedMidProbe(ToneMappedBackend):
            def read_swatch(self, point, settle_ms=0, expected=None, tolerance=0):
                if len(self.swatch_reads) >= 4:
                    stop.set()
                return super().read_swatch(point, settle_ms, expected, tolerance)

        backend = PausedMidProbe()
        state = self.probe_state(4, 1)
        state["restart_from_beginning"] = True
        with tempfile.TemporaryDirectory() as folder:
            run_paint(state, stripe_image([a, b, c, d]), backend, stop, queue.Queue(),
                      Path(folder) / "state.json")
        self.assertEqual(state["status"], "paused")
        self.assertFalse(state["restart_from_beginning"])
        measured = len(state["color_probe"])
        self.assertTrue(0 < measured < 4, measured)

        events = run(stripe_image([a, b, c, d]), state, backend)

        totals = [event["total"] for event in events
                  if event.get("type") == "color_probe_start"]
        self.assertEqual(totals, [4 - measured])
        self.assertEqual(state["status"], "finished")

    def test_probe_cell_is_read_in_the_colour_audit_scan(self):
        a, b, c = (10, 60, 110), (200, 30, 90), (40, 220, 140)
        backend = ToneMappedBackend()
        state = self.probe_state(3, 1)
        run(stripe_image([a, b, c]), state, backend)
        cell_0 = map_pixel_center(((0, 0), (30, 0), (30, 10), (0, 10)), 0, 0, 3, 1)
        lone_reads = [event for event in backend.events
                      if event[0] == "read_cells" and event[1] == (cell_0,)]
        # b and c are measured from their audit scans; only a (the colour of
        # cell 0, painted last) still takes the separate probe read.
        self.assertEqual(len(lone_reads), 1)
        looks = {tuple(k): tuple(v) for k, v in state["color_probe"]}
        self.assertEqual(looks, {color: tuple(v + 20 for v in color)
                                 for color in (a, b, c)})

    def test_colour_that_may_already_show_keeps_the_separate_probe(self):
        # (30, 30, 30) could already look right on the (20, 20, 20) canvas,
        # so it is probed before planning and its done cells are skipped.
        dark, other = (30, 30, 30), (200, 30, 90)
        backend = ToneMappedBackend()
        state = self.probe_state(3, 1)
        run(stripe_image([other, dark, other]), state, backend)
        self.assertEqual(state["status"], "finished")
        looks = {tuple(k): tuple(v) for k, v in state["color_probe"]}
        self.assertEqual(looks[dark], (50, 50, 50))

    def test_a_finished_canvas_is_not_repainted_when_the_game_darkens_colours_a_lot(self):
        # Every typed RGB shows 24 darker, so a correctly painted cell is far
        # from its colour. The saved looks of the last run say so: cells that
        # already show their look must be kept, not painted again as if the
        # canvas were blank.
        class Darkened(FakeBackend):
            def read_pixel(self, x, y):
                painted = self.painted.get((x, y), (0, 0, 0))
                return tuple(max(0, value - 24) for value in painted)

        a, b, c = (90, 120, 160), (200, 130, 90), (140, 220, 100)
        colors = [a, b, c, a, b, c]
        backend = Darkened()
        state = self.probe_state(6, 1)
        state["restart_from_beginning"] = True
        state["color_probe"] = [[list(a), [v - 24 for v in a]]]
        quad = ((0, 0), (60, 0), (60, 10), (0, 10))
        points = [map_pixel_center(quad, x, 0, 6, 1) for x in range(6)]
        for point, color in zip(points, colors):
            backend.painted[point] = color

        run(stripe_image(colors), state, backend)

        painted = [point for kind, point in backend.events if kind == "paint"]
        # Only the probe cell (cell 0) is touched.
        self.assertTrue(set(points[1:]).isdisjoint(painted), painted)
        self.assertEqual(state["status"], "finished")

    def test_a_darker_game_than_the_saved_looks_widens_the_range_for_the_next_colours(self):
        # The saved looks come from a game that darkened colours by 5; now it
        # darkens them by 24. The first colour measured shows that, and the
        # colours after it must be judged with the wider range instead of
        # being painted again one after the other.
        class Darkened(FakeBackend):
            def read_pixel(self, x, y):
                painted = self.painted.get((x, y), (0, 0, 0))
                return tuple(max(0, value - 24) for value in painted)

        a, b, c = (90, 120, 160), (200, 130, 90), (140, 220, 100)
        colors = [a, b, b, c, c, a]
        backend = Darkened()
        state = self.probe_state(6, 1)
        state["restart_from_beginning"] = True
        state["color_probe"] = [[list(color), [v - 5 for v in color]] for color in (a, b, c)]
        quad = ((0, 0), (60, 0), (60, 10), (0, 10))
        points = [map_pixel_center(quad, x, 0, 6, 1) for x in range(6)]
        for point, color in zip(points, colors):
            backend.painted[point] = color

        run(stripe_image(colors), state, backend)

        painted = {point for kind, point in backend.events if kind == "paint"}
        # The first colour measured (b) had to prove the range and is painted
        # again; the cells of the colours after it already show their look.
        self.assertTrue(painted.isdisjoint(points[3:]), painted)
        self.assertEqual(state["status"], "finished")

    def test_a_look_that_arrives_late_after_the_contrast_is_recorded_as_the_colours_look(self):
        # The first paint of the colour shows up only after the next paint, and
        # the contrast paint after it never lands. The cell then shows the
        # colour's own look, which cannot be the contrast's: it is recorded
        # instead of leaving the colour without a look (all its cells would
        # then be called wrong in the final check).
        a, b, c = (10, 60, 110), (200, 30, 90), (40, 220, 140)
        cell_0 = map_pixel_center(((0, 0), (30, 0), (30, 10), (0, 10)), 0, 0, 3, 1)

        class LateThenLost(ToneMappedBackend):
            hidden = None
            served = False

            def _paint(self, point):
                if point == cell_0 and self.hidden is not None:
                    self.painted[point], self.hidden = self.hidden, None
                    return
                if point == cell_0 and self.color == a and not self.served:
                    self.hidden, self.served = self.color, True
                    return
                super()._paint(point)

        backend = LateThenLost()
        state = self.probe_state(3, 1)

        run(stripe_image([a, b, c]), state, backend)

        looks = {tuple(k): tuple(v) for k, v in state["color_probe"]}
        self.assertEqual(looks.get(a), (30, 80, 130))
        self.assertEqual(state["status"], "finished")

    def test_probe_proves_the_click_when_two_colors_look_the_same(self):
        light, lighter = (240, 240, 240), (250, 250, 250)
        backend = ToneMappedBackend()
        state = self.probe_state(2, 1)

        events = run(stripe_image([lighter, light]), state, backend)

        # light -> (255,255,255); lighter also clips to (255,255,255), so the
        # probe paints a contrast in between to prove the second click landed:
        # one channel flipped, so only that field is typed there and back.
        self.assertEqual(backend.colors[:4], [light, lighter, (0, 250, 250), lighter])
        self.assertEqual(backend.channels[2:4], [(0,), (0,)])
        looks = {tuple(k): tuple(v) for k, v in state["color_probe"]}
        self.assertEqual(looks, {light: (255, 255, 255), lighter: (255, 255, 255)})
        self.assertEqual(state["status"], "finished")
        self.assertFalse([e for e in events if e.get("type") == "warning"])


    def test_probe_falls_back_to_black_when_one_flipped_channel_still_clips(self):
        light, lighter = (240, 240, 240), (250, 250, 250)

        class Bloom(FakeBackend):
            def read_pixel(self, x, y):
                painted = self.painted.get((x, y), (0, 0, 0))
                return (255, 255, 255) if sum(v >= 200 for v in painted) >= 2 else painted

        backend = Bloom()
        state = make_state(2, 1)
        state["paint_settings"]["color_probe"] = True
        run(stripe_image([lighter, light]), state, backend)
        self.assertEqual(backend.colors[:5],
                         [light, lighter, (0, 250, 250), (0, 0, 0), lighter])
        self.assertEqual(state["status"], "finished")
    def test_probe_stops_when_the_cell_never_changes(self):
        class DeadCellBackend(ToneMappedBackend):
            def _paint(self, point):
                if point != map_pixel_center(((0, 0), (40, 0), (40, 10), (0, 10)),
                                             0, 0, 4, 1):
                    super()._paint(point)

        backend = DeadCellBackend()
        state = self.probe_state(4, 1)
        colors = [(10, 20, 30), (90, 80, 70), (150, 60, 20), (30, 200, 90)]
        events = run(stripe_image(colors), state, backend)
        self.assertTrue(any("Color probe stopped" in e.get("message", "")
                            for e in events))
        self.assertEqual(state["color_probe"], [])

    def test_a_missed_probe_click_does_not_end_the_probe(self):
        class MissesOnce(ToneMappedBackend):
            refused = 0

            def _paint(self, point):
                cell0 = map_pixel_center(((0, 0), (40, 0), (40, 10), (0, 10)),
                                         0, 0, 4, 1)
                if point == cell0 and self.refused < 3:
                    self.refused += 1
                    return
                super()._paint(point)

        state = self.probe_state(4, 1)
        colors = [(10, 20, 30), (90, 80, 70), (150, 60, 20), (30, 200, 90)]
        events = run(stripe_image(colors), state, MissesOnce())
        self.assertFalse(any("Color probe stopped" in e.get("message", "")
                             for e in events))
        self.assertGreaterEqual(len(state["color_probe"]), 2)

    def test_a_look_far_from_the_typed_color_is_measured_again(self):
        # A channel that stays at 255 (typed value never took) must not become
        # the colour's look: the colour is entered again.
        class StuckOnce(ToneMappedBackend):
            stuck = True

            def enter_rgb(self, fields, color, delay_ms, next_target, channels=(0, 1, 2)):
                super().enter_rgb(fields, color, delay_ms, next_target, channels)
                if color == (90, 80, 70) and self.stuck:
                    self.stuck = False
                    self.color = (90, 80, 255)

        state = self.probe_state(2, 1)
        backend = StuckOnce()
        run(stripe_image([(10, 20, 30), (90, 80, 70)]), state, backend)
        looks = {tuple(k): tuple(v) for k, v in state["color_probe"]}
        self.assertLess(abs(looks[(90, 80, 70)][2] - 70), 60)
        self.assertEqual(backend.colors.count((90, 80, 70)), 2)

    def test_a_saved_look_far_from_the_typed_color_is_dropped(self):
        a, b = (10, 60, 110), (200, 30, 90)
        backend = ToneMappedBackend()
        state = self.probe_state(2, 1)
        state["color_probe"] = [[list(a), [30, 80, 130]], [list(b), [35, 113, 255]]]
        state["status"] = "paused"
        run(stripe_image([a, b]), state, backend)
        looks = {tuple(k): tuple(v) for k, v in state["color_probe"]}
        self.assertLess(abs(looks[b][2] - b[2]), 60)

    def test_resume_only_probes_colors_it_does_not_know(self):
        a, b = (10, 60, 110), (200, 30, 90)
        backend = ToneMappedBackend()
        state = self.probe_state(2, 1)
        state["color_probe"] = [[list(a), [30, 80, 130]]]
        state["status"] = "paused"
        run(stripe_image([a, b]), state, backend)
        self.assertEqual(backend.colors[0], b)
        looks = {tuple(k): tuple(v) for k, v in state["color_probe"]}
        self.assertEqual(set(looks), {a, b})

    def test_probe_is_skipped_when_disabled(self):
        backend = ToneMappedBackend()
        state = make_state(2, 1)
        run(stripe_image([(10, 60, 110), (200, 30, 90)]), state, backend)
        self.assertEqual(state["color_probe"], [])

    def test_probed_looks_stop_repairs_of_single_cells(self):
        # Each colour appears once, so the canvas cannot vote on its look, and
        # the shift (+40) is beyond the colour tolerance (22).
        colors = [(10, 60, 110), (120, 30, 90), (40, 150, 140)]

        class StrongShift(ToneMappedBackend):
            lift = 40

        def repairs(probe):
            state = make_state(3, 1)
            state["paint_settings"]["color_probe"] = probe
            events = run(stripe_image(colors), state, StrongShift())
            self.assertEqual(state["status"], "finished")
            return [e for e in events if e.get("type") in {"color_audit_fix", "audit_fix"}]

        self.assertEqual(repairs(True), [])
        # Without a look the colour cannot be judged; cells that visibly
        # changed are accepted instead of repainted forever.
        self.assertEqual(repairs(False), [])


class SlowRenderBackend(ToneMappedBackend):
    """A painted cell shows only ``render_ms`` of waiting after its paint."""

    def __init__(self, render_ms):
        super().__init__()
        self.render_ms = render_ms
        self.clock = 0.0
        self.shown = {}  # point -> (old colour, when painted)
        self.settles = []

    def wait(self, milliseconds):
        if self.events and self.events[-1][0] in {"teleport", "read_cells"}:
            self.settles.append(milliseconds)
        super().wait(milliseconds)
        self.clock += milliseconds

    def _paint(self, point):
        self.shown[point] = (self.painted.get(point), self.clock)
        super()._paint(point)

    def read_pixel(self, x, y):
        old, painted_at = self.shown.get((x, y), (None, -1e9))
        if self.clock - painted_at < self.render_ms:
            return tuple(min(255, value + self.lift) for value in (old or (0, 0, 0)))
        return super().read_pixel(x, y)


class SlowProbeReadTests(unittest.TestCase):
    def test_a_late_redraw_of_the_probe_cell_is_not_mistaken_for_a_missed_click(self):
        # The game redraws the probe cell a little after the usual settle, so
        # the first read after a click still shows the old colour. That read
        # must not start the contrast painting that goes with a missed click.
        a, b, c = (10, 60, 110), (200, 30, 90), (40, 220, 140)
        backend = SlowRenderBackend(render_ms=AUDIT_SETTLE_MS + 20)
        state = make_state(3, 1)
        state["paint_settings"]["color_probe"] = True

        run(stripe_image([a, b, c]), state, backend)

        self.assertEqual(state["status"], "finished")
        looks = {tuple(k): tuple(v) for k, v in state["color_probe"]}
        self.assertEqual(looks, {color: tuple(v + backend.lift for v in color)
                                 for color in (a, b, c)})
        self.assertEqual(backend.colors, [b, c, a])


class EarlyAuditTests(unittest.TestCase):
    COLORS = [(10, 60, 110), (200, 30, 90), (40, 220, 140), (90, 90, 200),
              (150, 200, 30), (220, 120, 10), (60, 10, 160), (120, 170, 220)]

    def paint(self, render_ms, probe=True):
        image = Image.new("RGB", (8, 2))
        for x, color in enumerate(self.COLORS):
            image.putpixel((x, 0), color)
            image.putpixel((7 - x, 1), color)
        backend = SlowRenderBackend(render_ms)
        state = make_state(8, 2)
        state["paint_settings"]["color_probe"] = probe
        if probe:
            # Looks saved by an earlier run (each run measures them again).
            state["color_probe"] = [[list(color), [min(255, v + backend.lift) for v in color]]
                                    for color in self.COLORS]
        run(image, state, backend)
        self.assertEqual(state["status"], "finished")
        quad = ((0, 0), (80, 0), (80, 20), (0, 20))
        for x in range(8):
            for y in range(2):
                expected = self.COLORS[x] if y == 0 else self.COLORS[7 - x]
                self.assertEqual(backend.painted[map_pixel_center(quad, x, y, 8, 2)],
                                 expected)
        return backend

    def test_a_quick_game_is_checked_after_the_short_wait(self):
        backend = self.paint(render_ms=10)
        self.assertGreaterEqual(backend.settles.count(AUDIT_EARLY_SETTLE_MS), 5)
        # Nothing doubted: no second wait, and every colour typed once.
        self.assertNotIn(AUDIT_SETTLE_MS - AUDIT_EARLY_SETTLE_MS, backend.settles)
        self.assertEqual(len(backend.colors), len(self.COLORS))

    def test_a_slow_game_is_never_repainted_for_an_early_read(self):
        backend = self.paint(render_ms=80)
        # Doubted cells were read again after the full wait, not repainted.
        self.assertEqual(len(backend.colors), len(self.COLORS))
        self.assertIn(AUDIT_SETTLE_MS - AUDIT_EARLY_SETTLE_MS, backend.settles)
        # Mostly too early: the run went back to the full wait.
        self.assertLessEqual(backend.settles.count(AUDIT_EARLY_SETTLE_MS),
                             AUDIT_EARLY_STALE_MIN)
        self.assertGreater(backend.settles.count(AUDIT_SETTLE_MS), 0)

    def test_without_measured_looks_the_full_wait_is_kept(self):
        backend = self.paint(render_ms=40, probe=False)
        self.assertNotIn(AUDIT_EARLY_SETTLE_MS, backend.settles)


class DarkCanvasBackend(FakeBackend):
    """A dark canvas on which the game shows a typed RGB 16 darker.

    Typed (26, 26, 30) looks like (10, 10, 12); the bare canvas reads (6, 6, 10)
    (or ``bare[column]``). Corner reads also blend the last pixel of a cell
    with the cell on its right, as the anti-aliased canvas does.
    """

    bare = {}
    default_bare = (6, 6, 10)

    def show(self, painted):
        return tuple(max(0, value - 16) for value in painted)

    def unpainted(self, x):
        return self.bare.get(x // 10, self.default_bare)

    def read_pixel(self, x, y):
        painted = self.painted.get((x, y))
        return self.unpainted(x) if painted is None else self.show(painted)

    def read_area(self, x, y):
        near = [point for point in self.painted
                if abs(point[0] - x) <= self.area_reach
                and abs(point[1] - y) <= self.area_reach]
        if not near:
            return self.unpainted(x)
        shown = self.show(self.painted[min(near, key=lambda p: (p[0] - x) ** 2 + (p[1] - y) ** 2)])
        neighbour = self.painted.get((x // 10 * 10 + 15, 5))  # one-row canvas
        if x % 10 == 9 and neighbour is not None:
            return tuple((a + b) // 2 for a, b in zip(shown, self.show(neighbour)))
        return shown


class FinalCheckFalseAlarmTests(unittest.TestCase):
    """Correctly painted dark cells must not be reported as partly unpainted."""

    def check(self, colors, backend):
        state = make_state(len(colors), 1)
        state["paint_settings"]["color_probe"] = True
        events = run(stripe_image(colors), state, backend)
        return [e for e in events if e["type"] == "audit_done"][-1], backend

    def test_a_dark_colour_that_looks_like_the_bare_canvas_is_not_partial(self):
        # Bare canvas (6, 6, 10), painted look (10, 10, 12): a corner showing
        # the look is within tolerance of the pre-paint colour but is paint.
        done, _ = self.check([(26, 26, 30)] * 6, DarkCanvasBackend())
        self.assertEqual((done["flagged"], done["rounds"], done["remaining"]), (0, 0, 0))

    def test_a_corner_blended_with_the_brighter_neighbour_is_not_partial(self):
        # The right corners of the dark cell 2 read half dark paint, half
        # neighbour: (58, 58, 60), by chance the pre-paint colour (58, 57, 65)
        # of that cell. Cells 0 and 1 stay clear of the colour probe cell.
        backend = DarkCanvasBackend()
        backend.bare = {2: (58, 57, 65)}
        backend.default_bare = (200, 200, 200)
        light, dark = (122, 122, 122), (26, 26, 30)
        done, _ = self.check([light, light, dark, light], backend)
        self.assertEqual((done["flagged"], done["rounds"], done["remaining"]), (0, 0, 0))
