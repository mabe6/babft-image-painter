"""Observe ordinary global F5/F6/F7/F8 key state without reserving the keys."""
from __future__ import annotations

import ctypes
import threading

KEYS = {"f5": 0x74, "f6": 0x75, "f7": 0x76, "f8": 0x77}
FIRE_ON_PRESS = ("f7", "f8")   # stop and preview react at once; F5/F6 wait for release
DOWN, PRESSED_SINCE_LAST_POLL = 0x8000, 0x0001


def key_edge(name, was_down, state):
    """Return (fire, is_down) for one GetAsyncKeyState sample of a hotkey.

    A tap shorter than the poll interval never shows as down, but Windows still
    sets the "pressed since last poll" bit, so it counts as a whole press and release.
    """
    is_down = bool(state & DOWN)
    tapped = not is_down and not was_down and bool(state & PRESSED_SINCE_LAST_POLL)
    if name in FIRE_ON_PRESS:
        return (is_down and not was_down) or tapped, is_down
    return (was_down and not is_down) or tapped, is_down


class WindowsHotkeySource:
    def __init__(self, callback):
        self.callback = callback
        self.quit = threading.Event()
        self.ready = threading.Event()
        self.error = None
        self.thread = None

    def start(self):
        self.thread = threading.Thread(target=self._listen, name="global-hotkeys", daemon=True)
        self.thread.start()
        if not self.ready.wait(2):
            self.quit.set()
            return "Windows did not confirm hotkey registration"
        return self.error

    def _listen(self):
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
        user32.GetAsyncKeyState.restype = ctypes.c_short
        try:
            # The first sample also clears presses made before the app started.
            down = {name: bool(user32.GetAsyncKeyState(vk) & DOWN) for name, vk in KEYS.items()}
            self.ready.set()
            while not self.quit.is_set():
                for name, vk in KEYS.items():
                    fire, down[name] = key_edge(name, down[name], user32.GetAsyncKeyState(vk))
                    if fire:
                        self.callback(name)
                self.quit.wait(.005)
        except Exception as exc:
            self.error = str(exc)
            self.ready.set()

    def close(self):
        self.quit.set()
        if self.thread and self.thread is not threading.current_thread():
            self.thread.join(timeout=.5)
