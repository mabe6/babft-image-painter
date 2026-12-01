"""Mouse and keyboard input through the Win32 API (mostly with fakes)."""
import sys
import threading
import time
import tkinter as tk
import unittest
from contextlib import nullcontext
from unittest.mock import patch

from babft_image_painter.painting import DesktopBackend
from babft_image_painter.windows import (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP,
                                         MOUSEEVENTF_MOVE, MOUSEEVENTF_MOVE_NOCOALESCE,
                                         cursor_position, enable_dpi_awareness,
                                         foreground_window, jump_cursor, key_code,
                                         move_cursor, move_cursor_path, press_key,
                                         root_hwnd, send_mouse_input)


class SendInputPathTests(unittest.TestCase):
    def test_relative_move_uses_small_non_absolute_events(self):
        events = []
        with patch("babft_image_painter.windows.cursor_position", return_value=(100, 100)), \
             patch("babft_image_painter.windows.send_mouse_input",
                   side_effect=lambda flags, **kwargs: events.append((flags, kwargs))), \
             patch("babft_image_painter.windows.time.sleep") as sleep:
            move_cursor(120, 100, mode="relative", max_step_px=4,
                        event_interval_ms=5)

        self.assertGreater(len(events), 1)
        self.assertTrue(all(not flags & 0x8000 for flags, _ in events))
        self.assertTrue(all(abs(kwargs["x"]) <= 4 and abs(kwargs["y"]) <= 4
                            for _, kwargs in events))
        self.assertEqual(sum(kwargs["x"] for _, kwargs in events), 20)
        self.assertGreater(sleep.call_count, 0)

    def test_relative_move_starts_from_actual_pointer_position(self):
        with patch("babft_image_painter.windows.cursor_position", return_value=(100, 100)) as position, \
             patch("babft_image_painter.windows.send_mouse_input") as send:
            move_cursor(420, 520, mode="relative", max_step_px=4)
        position.assert_called_once()
        self.assertGreater(send.call_count, 1)


    def test_batched_path_moves_diagonally_with_uniform_pixel_timing(self):
        events, deadlines, cells = [], [], []
        with patch("babft_image_painter.windows.cursor_position", return_value=(10, 10)), \
             patch("babft_image_painter.windows.send_mouse_input",
                   side_effect=lambda flags, **kwargs: events.append((flags, kwargs))), \
             patch("babft_image_painter.windows._wait_until", side_effect=deadlines.append), \
             patch("babft_image_painter.windows._high_resolution_timer",
                   return_value=nullcontext()):
             result = move_cursor_path(
                 [(12, 12, True), (10, 12, True)],
                 pixel_interval_ms=2,
                 on_cell=cells.append,
             )

             self.assertEqual(result, (10, 12))
             self.assertEqual(cells, [0, 1])
             self.assertEqual([(kwargs["x"], kwargs["y"]) for _flags, kwargs in events],
                          [(1, 1), (1, 1), (-1, 0), (-1, 0)])
             self.assertTrue(any(kwargs["x"] and kwargs["y"]
                             for _flags, kwargs in events))
             self.assertEqual(len(deadlines), len(events))
        self.assertTrue(all(abs((b - a) - 0.002) < 1e-9
                            for a, b in zip(deadlines, deadlines[1:-1])))
        self.assertGreater(deadlines[-1], deadlines[-2])

    def test_batched_path_accepts_diagonal_waypoints(self):
        events = []
        with patch("babft_image_painter.windows.cursor_position", return_value=(10, 10)), \
             patch("babft_image_painter.windows.send_mouse_input",
                   side_effect=lambda flags, **kwargs: events.append((flags, kwargs))), \
             patch("babft_image_painter.windows._high_resolution_timer",
                   return_value=nullcontext()):
            result = move_cursor_path([(12, 12, True)], pixel_interval_ms=1)
        self.assertEqual(result, (12, 12))
        self.assertEqual([(kwargs["x"], kwargs["y"]) for _flags, kwargs in events],
                         [(1, 1), (1, 1)])

    def test_one_pixel_relative_path_has_no_large_deltas(self):
        events = []
        with patch("babft_image_painter.windows.cursor_position", return_value=(100, 100)), \
             patch("babft_image_painter.windows.send_mouse_input",
                   side_effect=lambda flags, **kwargs: events.append((flags, kwargs))), \
             patch("babft_image_painter.windows._wait_until"):
            move_cursor(108, 104, mode="relative", max_step_px=1,
                        event_interval_ms=1)

        # One diagonal event may carry one pixel on each axis, so the number
        # of packets is governed by the longest axis rather than dx + dy.
        self.assertEqual(len(events), 8)
        self.assertTrue(all(abs(kwargs["x"]) <= 1 and abs(kwargs["y"]) <= 1
                            for _, kwargs in events))
        self.assertEqual(sum(kwargs["x"] for _, kwargs in events), 8)
        self.assertEqual(sum(kwargs["y"] for _, kwargs in events), 4)

    def test_relative_move_requests_and_releases_one_millisecond_timer(self):
        with patch("babft_image_painter.windows.cursor_position", return_value=(100, 100)), \
             patch("babft_image_painter.windows.send_mouse_input"), \
             patch("babft_image_painter.windows._winmm") as winmm:
            winmm.return_value.timeBeginPeriod.return_value = 0
            move_cursor(108, 100, mode="relative", max_step_px=4,
                        event_interval_ms=1)

        winmm.return_value.timeBeginPeriod.assert_called_once_with(1)
        winmm.return_value.timeEndPeriod.assert_called_once_with(1)

    def test_relative_sendinput_preserves_signed_deltas_without_coordinate_scaling(self):
        with patch("babft_image_painter.windows._user32") as user32_factory:
            user32 = user32_factory.return_value
            user32.SendInput.return_value = 1
            send_mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE, x=-3, y=5)
            event = user32.SendInput.call_args.args[1]._obj
            self.assertEqual((event.mi.dx, event.mi.dy), (-3, 5))
            self.assertEqual(event.mi.dwFlags, MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE)

    def test_named_keys_need_no_modifiers(self):
        self.assertEqual(key_code("enter"), (0x0D, ()))
        self.assertEqual(key_code("backspace"), (0x08, ()))
        with self.assertRaises(ValueError):
            key_code("f13")

    def test_characters_use_the_keyboard_layout_and_its_modifiers(self):
        with patch("babft_image_painter.windows._user32") as user32_factory:
            scan = user32_factory.return_value.VkKeyScanW
            scan.return_value = 0x0131           # AZERTY: Shift + the 1 key types "1"
            self.assertEqual(key_code("1"), (0x31, (0x10,)))
            scan.return_value = 0x0032           # QWERTY: the 2 key alone
            self.assertEqual(key_code("2"), (0x32, ()))
            scan.return_value = -1
            with self.assertRaises(ValueError):
                key_code("€")

    def test_press_key_wraps_the_key_in_its_modifiers(self):
        events = []
        with patch("babft_image_painter.windows.key_code", return_value=(0x31, (0x10,))), \
             patch("babft_image_painter.windows.send_key_input",
                   side_effect=lambda vk, key_up=False: events.append((vk, key_up))), \
             patch("babft_image_painter.windows.time.sleep") as sleep:
            press_key("1")
        self.assertEqual(events, [(0x10, False), (0x31, False), (0x31, True), (0x10, True)])
        sleep.assert_not_called()


@unittest.skipUnless(sys.platform == "win32", "needs a Windows desktop")
class RealInputTests(unittest.TestCase):
    def test_a_backend_click_reaches_a_private_window(self):
        enable_dpi_awareness()
        root = tk.Tk()
        root.title("BABFT - mouse input test")
        root.geometry("340x220+80+80")
        root.attributes("-topmost", True)
        canvas = tk.Canvas(root, width=320, height=190, highlightthickness=0)
        canvas.pack()
        clicks = []
        canvas.bind("<Button-1>", lambda event: clicks.append((event.x, event.y)))
        root.update()
        old_position = cursor_position()
        stop = threading.Event()
        try:
            # Focus the test window with one plain click on it.
            jump_cursor(canvas.winfo_rootx() + 10, canvas.winfo_rooty() + 10)
            send_mouse_input(MOUSEEVENTF_LEFTDOWN)
            send_mouse_input(MOUSEEVENTF_LEFTUP)
            deadline = time.monotonic() + 1
            while foreground_window()[0] != root_hwnd(root) and time.monotonic() < deadline:
                root.update()
                time.sleep(.005)
            self.assertEqual(foreground_window()[0], root_hwnd(root))
            clicks.clear()
            backend = DesktopBackend.for_window(root_hwnd(root), stop)
            backend.click(canvas.winfo_rootx() + 140, canvas.winfo_rooty() + 90, hold_ms=20)
            deadline = time.monotonic() + 1
            while not clicks and time.monotonic() < deadline:
                root.update()
                time.sleep(.005)
            self.assertEqual(clicks, [(140, 90)])
        finally:
            stop.set()
            root.destroy()
            jump_cursor(*old_position)


if __name__ == "__main__":
    unittest.main()
