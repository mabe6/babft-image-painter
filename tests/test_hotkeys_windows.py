"""Real global key listener test; sends F5/F7 only to a private test window."""
import queue
import sys
import threading
import time
import tkinter as tk
import unittest

from babft_image_painter.controls import HotkeyBridge


@unittest.skipUnless(sys.platform == "win32", "needs a Windows desktop")
class WindowsHotkeyTests(unittest.TestCase):
    def test_f5_release_is_received_globally_with_the_cursor_position(self):
        from babft_image_painter.windows import (
            MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP, cursor_position, enable_dpi_awareness,
            foreground_window, jump_cursor, root_hwnd, send_key_input, send_mouse_input)
        enable_dpi_awareness()
        root = tk.Tk()
        root.title("BABFT - hotkey test")
        root.geometry("300x150+60+60")
        root.attributes("-topmost", True)
        tk.Label(root, text="Private hotkey test window").pack()
        root.update()
        old_position = cursor_position()
        events, stop = queue.Queue(), threading.Event()
        bridge = HotkeyBridge(events, stop, cursor_position, foreground_window)
        try:
            self.assertIsNone(bridge.register())
            x, y = root.winfo_rootx() + 70, root.winfo_rooty() + 70
            jump_cursor(x, y)
            send_mouse_input(MOUSEEVENTF_LEFTDOWN)
            send_mouse_input(MOUSEEVENTF_LEFTUP)
            root.update()
            send_key_input(0x74)                      # F5 down: nothing yet
            time.sleep(.03)
            self.assertTrue(events.empty())
            send_key_input(0x74, key_up=True)         # F5 up: captured
            deadline = time.monotonic() + 2
            while events.empty() and time.monotonic() < deadline:
                root.update()
                time.sleep(.005)
            event = events.get_nowait()
            self.assertEqual(event["key"], "f5")
            self.assertEqual(event["point"], (x, y))
            self.assertEqual(event["foreground"][0], root_hwnd(root))
            send_key_input(0x76)                      # F7 down: stops at once
            deadline = time.monotonic() + 1
            while not stop.is_set() and time.monotonic() < deadline:
                root.update()
                time.sleep(.005)
            send_key_input(0x76, key_up=True)
            self.assertTrue(stop.is_set())
        finally:
            bridge.close()
            root.destroy()
            jump_cursor(*old_position)


if __name__ == "__main__":
    unittest.main()
