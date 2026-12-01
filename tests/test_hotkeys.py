"""Edge detection of the polled F5–F8 keys, independent of Windows."""
import unittest

from babft_image_painter.hotkeys import key_edge

DOWN, TAPPED = 0x8000, 0x0001


class KeyEdgeTests(unittest.TestCase):
    def test_f5_f6_fire_on_release_and_f7_f8_on_press(self):
        for name in ("f5", "f6"):
            self.assertEqual(key_edge(name, False, DOWN | TAPPED), (False, True))
            self.assertEqual(key_edge(name, True, DOWN), (False, True))
            self.assertEqual(key_edge(name, True, 0), (True, False))
        for name in ("f7", "f8"):
            self.assertEqual(key_edge(name, False, DOWN | TAPPED), (True, True))
            self.assertEqual(key_edge(name, True, DOWN), (False, True))
            self.assertEqual(key_edge(name, True, 0), (False, False))

    def test_tap_between_two_polls_still_fires_once(self):
        for name in ("f5", "f6", "f7", "f8"):
            self.assertEqual(key_edge(name, False, TAPPED), (True, False), name)
            self.assertEqual(key_edge(name, False, 0), (False, False), name)

    def test_release_after_auto_repeat_fires_only_once(self):
        # Auto-repeat sets the low bit again; the release itself is the only event.
        self.assertEqual(key_edge("f6", True, TAPPED), (True, False))
        self.assertEqual(key_edge("f7", True, TAPPED), (False, False))

    def test_negative_short_from_ctypes_counts_as_down(self):
        # c_short turns 0x8000 into a negative number; the bit test must still see it.
        self.assertEqual(key_edge("f7", False, -32768), (True, True))
        self.assertEqual(key_edge("f6", True, -32767), (False, True))


if __name__ == "__main__":
    unittest.main()
