import queue
import threading
import unittest

from babft_image_painter.controls import CalibrationSession, HotkeyBridge


class ControlsTests(unittest.TestCase):
    def test_f5_captures_position_at_event_not_ui_poll(self):
        events, stop = queue.Queue(), threading.Event()
        position = [120, 340]
        bridge = HotkeyBridge(events, stop, lambda: tuple(position), lambda: (77, "Roblox"))
        bridge._signal("f5")
        position[:] = [500, 600]
        event = events.get_nowait()
        self.assertEqual(event["point"], (120, 340))
        self.assertEqual(event["foreground"], (77, "Roblox"))

    def test_f7_sets_stop_before_ui_reads_event(self):
        events, stop = queue.Queue(), threading.Event()
        bridge = HotkeyBridge(events, stop, lambda: (1, 2), lambda: (77, "Roblox"))
        bridge._signal("f7")
        self.assertTrue(stop.is_set())
        self.assertEqual(events.get_nowait()["key"], "f7")

    def test_f6_pause_keeps_its_intent_if_worker_finishes_before_ui_poll(self):
        events, stop, running = queue.Queue(), threading.Event(), threading.Event()
        running.set()
        bridge = HotkeyBridge(events, stop, lambda: (1, 2), lambda: (77, "Roblox"), running)
        bridge._signal("f6")
        running.clear()
        self.assertTrue(stop.is_set())
        self.assertEqual(events.get_nowait()["action"], "pause")

    def test_calibration_eight_steps_include_the_colour_bar(self):
        session = CalibrationSession()
        session.arm()
        names = []
        for point in [(0, 0), (100, 100), (200, 1), (200, 2), (200, 3), (200, 4),
                      (200, 5), (200, 6)]:
            names.append(session.capture(point)[0])
        self.assertEqual(names, ["top_left", "top_right", "bottom_right", "bottom_left",
                                 "rgb_r", "rgb_g", "rgb_b", "rgb_swatch"])
        self.assertIsNone(session.pending)
        self.assertIsNone(session.capture((500, 500)))

    def test_individual_capture_finishes_without_waiting(self):
        session = CalibrationSession()
        session.arm("rgb_b")
        self.assertEqual(session.capture((8, 9)), ("rgb_b", [8, 9]))
        self.assertIsNone(session.pending)
        session.arm()
        session.cancel()
        self.assertIsNone(session.capture((1, 2)))


if __name__ == "__main__":
    unittest.main()
