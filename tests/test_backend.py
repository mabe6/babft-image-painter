import unittest
from unittest.mock import patch

from PIL import Image

from babft_image_painter.painting import (
    LOCAL_WIGGLE_PX, MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, RGB_FIELD_CLEAR_KEYS,
    RGB_FRAME_MS, SWATCH_REDRAW_POLLS, DesktopBackend, PaintInterrupted, drag_end_hold_ms,
)


class FakeMouse:
    """A cursor that goes exactly where the backend sends it."""

    def __init__(self, x=100, y=100):
        self.pos = (x, y)
        self.events = []
        self.moves = []
        self.paths = []

    def position(self):
        return self.pos

    def mouse_input(self, flags, x=0, y=0):
        if flags & MOUSEEVENTF_LEFTDOWN:
            self.events.append("down")
        elif flags & MOUSEEVENTF_LEFTUP:
            self.events.append("up")
        else:
            self.events.append(("move", x, y))
            self.pos = (self.pos[0] + x, self.pos[1] + y)

    def jump(self, x, y):
        self.events.append(("jump", x, y))
        self.pos = (x, y)

    def move(self, x, y, **kwargs):
        self.moves.append((x, y, kwargs))
        self.pos = (x, y)

    def path(self, waypoints, **kwargs):
        self.paths.append((list(waypoints), kwargs))
        self.pos = tuple(waypoints[-1][:2])
        return self.pos


def make_backend(mouse=None, **overrides):
    mouse = mouse or FakeMouse()
    options = dict(cursor_position=mouse.position, mouse_input=mouse.mouse_input,
                   mouse_jump=mouse.jump, mouse_move=mouse.move, cursor_path=mouse.path,
                   key_press=lambda key: None, pixel_reader=lambda x, y: (0, 0, 0))
    options.update(overrides)
    backend = DesktopBackend(**options)
    backend.mouse = mouse
    return backend


def quiet_rgb_backend(**overrides):
    """A backend whose enter_rgb only records waits and key presses."""
    backend = make_backend(**overrides)
    backend.waits, backend.keys = [], []
    backend._wait = backend.waits.append
    backend.click = lambda *args, **kwargs: None
    backend.key_press = backend.keys.append
    backend._local_target_settle = lambda *args, **kwargs: None
    return backend


class MovementTests(unittest.TestCase):
    def test_teleport_is_one_jump_without_wiggle_or_wait(self):
        backend = make_backend()
        waits = []
        backend._wait = lambda ms: waits.append(ms) if ms else None
        backend.teleport_to(240, 180)
        self.assertEqual(backend.mouse.events, [("jump", 240, 180)])
        self.assertEqual(waits, [])
        self.assertEqual(backend._logical_cursor, (240, 180))

    def test_teleport_is_refused_while_the_button_is_held(self):
        backend = make_backend()
        backend._left_button_down = True
        with self.assertRaisesRegex(PaintInterrupted, "button was held"):
            backend.teleport_to(240, 180)

    def test_click_on_the_current_point_only_holds(self):
        backend = make_backend()
        backend._logical_cursor = (100, 100)
        waits = []
        backend._wait = lambda ms: waits.append(ms) if ms else None
        backend.click(100, 100, hold_ms=10)
        self.assertEqual(waits, [10])
        self.assertEqual(backend.mouse.events, ["down", "up"])
        self.assertFalse(backend._left_button_down)

    def test_button_is_released_even_when_the_hold_is_interrupted(self):
        backend = make_backend()
        backend._logical_cursor = (100, 100)

        def interrupted(_ms):
            raise PaintInterrupted("Paused")

        backend._wait = interrupted
        with self.assertRaises(PaintInterrupted):
            backend.click(100, 100, hold_ms=10)
        self.assertEqual(backend.mouse.events, ["down", "up"])
        self.assertFalse(backend._left_button_down)

    def test_local_settle_sends_two_one_pixel_moves(self):
        backend = make_backend()
        backend._local_target_settle(100, 100)
        self.assertEqual(backend.mouse.events,
                         [("move", -LOCAL_WIGGLE_PX, 0), ("move", LOCAL_WIGGLE_PX, 0)])

    def test_move_to_jumps_wiggles_and_waits_only_between_wiggles(self):
        backend = make_backend()
        waits = []
        backend._wait = lambda ms: waits.append(ms) if ms else None
        backend.move_to(1000, 900, movement_delay_ms=7)
        self.assertEqual(backend.mouse.events[0], ("jump", 1000, 900))
        self.assertEqual(waits, [7, 7])
        self.assertEqual(backend.position(), (1000, 900))

    def test_cursor_correction_uses_axis_aligned_one_pixel_moves(self):
        backend = make_backend()
        backend._wait = lambda _ms: None
        backend._correct_cursor(102, 101, 100, movement_delay_ms=1)
        self.assertEqual(backend.mouse.events, [("move", 0, 1), ("move", 1, 0), ("move", 1, 0)])
        self.assertEqual(backend.position(), (102, 101))

    def test_cursor_that_cannot_reach_the_target_pauses(self):
        mouse = FakeMouse()
        backend = make_backend(mouse, mouse_input=lambda *args, **kwargs: None)
        backend._wait = lambda _ms: None
        with self.assertRaisesRegex(PaintInterrupted, "Shift Lock"):
            backend._correct_cursor(105, 100, 0)

    def test_drag_moves_one_axis_at_a_time_at_the_drag_speed(self):
        backend = make_backend(FakeMouse(100, 80))
        backend.drag_event_interval_ms = 6
        backend._drag_to(130, 110)
        self.assertEqual([(x, y) for x, y, _ in backend.mouse.moves], [(100, 110), (130, 110)])
        first, second = (kwargs for _x, _y, kwargs in backend.mouse.moves)
        self.assertEqual(first["duration_ms"], 30 * 6)
        self.assertEqual(second["duration_ms"], 30 * 6)
        self.assertEqual(first["max_step_px"], 1)
        self.assertEqual(backend._logical_cursor, (130, 110))

    def test_paint_path_is_one_batched_cursor_path(self):
        backend = make_backend()
        waits = []
        backend._wait = lambda ms: waits.append(ms) if ms else None
        backend.drag_event_interval_ms = 2.5
        backend.paint_path([(108, 100), (116, 100), (124, 100)])
        self.assertEqual(len(backend.mouse.paths), 1)
        waypoints, options = backend.mouse.paths[0]
        self.assertEqual([point[:3] for point in waypoints],
                         [(108, 100, True), (116, 100, True), (124, 100, True)])
        self.assertEqual([point[3] for point in waypoints], [20, 20, 20])
        self.assertEqual(options["pixel_interval_ms"], 2.5)
        self.assertEqual(options["max_step_px"], 1)
        self.assertEqual(options["final_wait_ms"], drag_end_hold_ms(2.5))
        self.assertEqual(waits, [])
        self.assertEqual(backend.position(), (124, 100))

    def test_diagonal_waypoint_duration_uses_the_longer_axis(self):
        backend = make_backend()
        backend.drag_event_interval_ms = 1
        backend.paint_waypoints([(110, 105, True)], end_hold=False)
        waypoints, options = backend.mouse.paths[0]
        self.assertEqual(waypoints, [(110, 105, True, 10)])
        self.assertEqual(options["final_wait_ms"], 0)


class SafetyTests(unittest.TestCase):
    def test_mouse_in_a_screen_corner_pauses_the_run(self):
        backend = make_backend(FakeMouse(0, 0), failsafe_corners=((0, 0), (1919, 0)))
        with self.assertRaisesRegex(PaintInterrupted, "screen corner"):
            backend._check()

    def test_focus_loss_pauses_the_run(self):
        backend = make_backend(target_window=5, geometry_reader=lambda hwnd: (0, 0, 800, 600),
                               foreground=lambda: (6, "Notepad"))
        with self.assertRaisesRegex(PaintInterrupted, "lost focus"):
            backend._check()

    def test_moved_window_pauses_the_run(self):
        bounds = iter([(0, 0, 800, 600), (10, 0, 810, 600)])
        backend = make_backend(target_window=5, geometry_reader=lambda hwnd: next(bounds),
                               foreground=lambda: (5, "Roblox"))
        with self.assertRaisesRegex(PaintInterrupted, "moved or resized"):
            backend._check()

    def test_targets_over_the_color_preview_are_refused(self):
        backend = make_backend()
        backend.swatch_point = (300, 300)
        with self.assertRaisesRegex(PaintInterrupted, "color swatch"):
            backend.teleport_to(310, 295)


class RgbEntryTests(unittest.TestCase):
    def test_field_is_cleared_with_plain_keys_then_typed(self):
        backend = quiet_rgb_backend()
        backend.enter_rgb(((10, 10), (20, 20), (30, 30)), (30, 136, 229), 0, (200, 200),
                          channels=(0,))
        self.assertEqual(backend.keys, ["end"] + ["backspace"] * RGB_FIELD_CLEAR_KEYS
                         + ["delete"] * (RGB_FIELD_CLEAR_KEYS - 1) + ["3", "0", "enter"])
        # One frame between the clicks, two before typing, one before the
        # digits and one before Enter.
        self.assertEqual(backend.waits, [RGB_FRAME_MS, 2 * RGB_FRAME_MS,
                                         RGB_FRAME_MS, RGB_FRAME_MS])

    def test_a_slower_input_delay_stretches_every_gap(self):
        backend = quiet_rgb_backend()
        backend.rgb_input_delay_ms = 50
        backend.enter_rgb(((10, 10), (20, 20), (30, 30)), (30, 136, 229), 0, (200, 200),
                          channels=(0,))
        self.assertEqual(backend.waits, [50, 50, 50, 50])

    def test_only_the_requested_channels_are_typed(self):
        backend = quiet_rgb_backend()
        backend.enter_rgb(((10, 10), (20, 20), (30, 30)), (30, 136, 229), 0, (200, 200),
                          channels=(1, 2))
        self.assertEqual([key for key in backend.keys if key.isdigit()],
                         ["1", "3", "6", "2", "2", "9"])
        self.assertEqual(backend.keys.count("enter"), 2)

    def test_an_interrupted_entry_still_leaves_the_field(self):
        backend = quiet_rgb_backend()

        def press(key):
            backend.keys.append(key)
            if key == "3":
                raise PaintInterrupted("Paused")

        backend.key_press = press
        with self.assertRaises(PaintInterrupted):
            backend.enter_rgb(((10, 10), (20, 20), (30, 30)), (30, 136, 229), 0,
                              (200, 200), channels=(0,))
        self.assertEqual(backend.keys[-1], "enter")

    def test_entry_logs_focus_and_submit_time(self):
        backend = quiet_rgb_backend()
        with patch("babft_image_painter.painting.logger.info") as log_info:
            backend.enter_rgb(((10, 10), (20, 20), (30, 30)), (30, 136, 229), 1,
                              (200, 200), channels=(0,))
        messages = [str(call.args[0]) for call in log_info.call_args_list]
        self.assertTrue(any("RGB field timing" in message and "focus_ms=" in message
                            and "submit_ms=" in message for message in messages))

    def test_entry_jumps_to_the_next_canvas_target(self):
        backend = quiet_rgb_backend()
        backend.enter_rgb(((10, 10), (20, 20), (30, 30)), (30, 136, 229), 0, (200, 200),
                          channels=(0,))
        self.assertEqual(backend.mouse.events[-1], ("jump", 200, 200))
        self.assertEqual(backend._logical_cursor, (200, 200))


class CellReadingTests(unittest.TestCase):
    def test_cell_uses_the_dominant_patch_color_not_one_stray_pixel(self):
        probes = []

        def batch(points):
            points = list(points)
            probes.extend(points)
            # A 5x5 patch: a flat-colour majority and a few bevel pixels.
            return [((0, 0, 0) if index % 25 in (0, 4, 20, 24) else (10, 20, 30))
                    for index in range(len(points))]

        backend = make_backend(batch_pixel_reader=batch)
        self.assertEqual(backend.read_cells([(100, 100), (200, 200)]),
                         [(10, 20, 30), (10, 20, 30)])
        self.assertEqual(len(probes), 50)
        self.assertIn((98, 98), probes)

    def test_cell_sample_is_an_observed_pixel_not_a_synthetic_median(self):
        patch = [(10, 20, 30)] * 9 + [(20, 10, 30)] * 8 + [(20, 20, 10)] * 8
        backend = make_backend(batch_pixel_reader=lambda points: patch)
        self.assertEqual(backend.read_cells([(50, 50)])[0], (10, 20, 30))

    def test_cell_reading_falls_back_to_single_pixels(self):
        backend = make_backend(pixel_reader=lambda x, y: (7, 8, 9))
        self.assertEqual(backend.read_cells([(50, 50)]), [(7, 8, 9)])

    def test_cells_are_read_from_one_screen_grab(self):
        grabs = []

        def grab(left, top, right, bottom):
            grabs.append((left, top, right, bottom))
            image = Image.new("RGB", (right - left, bottom - top), (200, 0, 0))
            image.putpixel((100 - left, 100 - top), (0, 0, 0))  # one stray pixel
            for x in range(198 - left, right - left):
                for y in range(198 - top, bottom - top):
                    image.putpixel((x, y), (0, 90, 255))
            return image

        backend = make_backend(grab=grab)
        self.assertEqual(backend.read_cells([(100, 100), (200, 200)]),
                         [(200, 0, 0), (0, 90, 255)])
        self.assertEqual(grabs, [(98, 98, 203, 203)])


class SwatchReadingTests(unittest.TestCase):
    def test_probe_uses_a_local_median_and_rechecks_the_locked_patch(self):
        def pixel(x, y):
            return (255, 0, 0) if 100 <= x <= 102 and 98 <= y <= 100 else (0, 0, 0)

        backend = make_backend(pixel_reader=pixel)
        self.assertEqual(backend.read_swatch((100, 100), 0, (255, 0, 0), 0), (255, 0, 0))
        self.assertIsNotNone(backend.swatch_offset)
        seen = []

        def recorder(x, y):
            seen.append((x, y))
            return (255, 0, 0)

        backend.pixel_reader = recorder
        self.assertEqual(backend.read_swatch((100, 100)), (255, 0, 0))
        self.assertEqual(len(set(seen)), 9)

    def test_one_stray_pixel_does_not_override_the_patch_median(self):
        backend = make_backend(
            pixel_reader=lambda x, y: (255, 0, 0) if (x, y) != (100, 100) else (0, 255, 0))
        self.assertEqual(backend.read_swatch((100, 100), 0, (255, 0, 0), 0), (255, 0, 0))

    def test_offset_is_not_locked_when_nothing_matches(self):
        backend = make_backend(pixel_reader=lambda x, y: (30, 30, 30))
        backend.read_swatch((100, 100), 0, (255, 0, 0), 0)
        self.assertIsNone(backend.swatch_offset)

    def test_wrong_field_on_a_locked_patch_skips_the_slow_search(self):
        backend = make_backend(pixel_reader=lambda x, y: (255, 0, 0))
        backend.read_swatch((100, 100), 0, (255, 0, 0), 2)
        reads = []

        def zero_red(x, y):
            reads.append((x, y))
            return (0, 0, 0)

        backend.pixel_reader = zero_red
        backend._wait = lambda _ms: None
        # G and B still match, so only the locked 3x3 patch is read (plus a
        # few frames for the redraw), never the wide search.
        self.assertEqual(backend.read_swatch((100, 100), 0, (255, 0, 0), 2), (0, 0, 0))
        self.assertEqual(len(reads), 9 * (1 + SWATCH_REDRAW_POLLS))

    def test_stale_preview_is_read_again_until_the_game_redraws_it(self):
        backend = make_backend(pixel_reader=lambda x, y: (255, 0, 0))
        backend.read_swatch((100, 100), 0, (255, 0, 0), 2)
        frames = iter([(0, 0, 0)] * 9 + [(10, 200, 30)] * 9)
        backend.pixel_reader = lambda x, y: next(frames)
        backend._wait = lambda _ms: None
        self.assertEqual(backend.read_swatch((100, 100), 0, (10, 200, 30), 2), (10, 200, 30))

    def test_a_stale_preview_is_polled_within_the_old_three_frame_budget(self):
        from babft_image_painter.painting import SWATCH_POLL_MS, SWATCH_REDRAW_FRAMES
        backend = make_backend(pixel_reader=lambda x, y: (255, 0, 0))
        backend.read_swatch((100, 100), 0, (255, 0, 0), 2)
        waits = []
        backend._wait = lambda ms: waits.append(ms) if ms else None
        frames = iter([(0, 0, 0)] * 9 + [(10, 200, 30)] * 9)
        backend.pixel_reader = lambda x, y: next(frames)
        backend.read_swatch((100, 100), 0, (10, 200, 30), 2)
        self.assertEqual(waits, [SWATCH_POLL_MS])       # redrawn: read at once
        backend.pixel_reader = lambda x, y: (0, 0, 0)  # never redrawn
        waits.clear()
        backend.read_swatch((100, 100), 0, (10, 200, 30), 2)
        self.assertLessEqual(sum(waits), SWATCH_REDRAW_FRAMES * RGB_FRAME_MS + SWATCH_POLL_MS)


if __name__ == "__main__":
    unittest.main()
