from __future__ import annotations

import queue
import threading
from collections import deque

CALIBRATION_POINTS = ("top_left", "top_right", "bottom_right", "bottom_left",
                      "rgb_r", "rgb_g", "rgb_b", "rgb_swatch")


def point_label(key):
    """Describe the outer canvas point the user must indicate."""
    labels = {
        "top_left": "outer edge of the canvas top-left corner",
        "top_right": "outer edge of the canvas top-right corner",
        "bottom_right": "outer edge of the canvas bottom-right corner",
        "bottom_left": "outer edge of the canvas bottom-left corner",
    }
    if key in labels:
        return labels[key]
    return {"rgb_r": "center of the R field", "rgb_g": "center of the G field", "rgb_b": "center of the B field",
            "rgb_swatch": "center of the color swatch preview — flat area, away from the border"}[key]


class CalibrationSession:
    """A key-confirmed selection sequence; no timers or desktop side effects."""
    def __init__(self):
        self._pending = deque()

    @property
    def pending(self):
        return self._pending[0] if self._pending else None

    def arm(self, point=None, points=None):
        if point is not None and point not in CALIBRATION_POINTS:
            raise ValueError("Unknown calibration point")
        if points is not None:
            unknown = [key for key in points if key not in CALIBRATION_POINTS]
            if unknown:
                raise ValueError(f"Unknown calibration point: {unknown[0]}")
            self._pending = deque(points)
        else:
            self._pending = deque((point,) if point else CALIBRATION_POINTS)

    def capture(self, point):
        if not self._pending:
            return None
        return self._pending.popleft(), list(point)

    def cancel(self):
        self._pending.clear()


class HotkeyBridge:
    """Callbacks capture coordinates immediately; Tk only consumes queued events."""
    def __init__(self, events: queue.Queue, stop_event: threading.Event,
                 position, foreground, running_event=None):
        self.events = events
        self.stop = stop_event
        self.position = position
        self.foreground = foreground
        self.running = running_event or threading.Event()
        self.native = None

    def register(self):
        from .hotkeys import WindowsHotkeySource
        self.native = WindowsHotkeySource(self._signal)
        return self.native.start()

    def _signal(self, key):
        pause = key == "f6" and self.running.is_set()
        if key == "f7" or pause:
            self.stop.set()
        try:
            event = {"type": "hotkey", "key": key, "foreground": self.foreground()}
            if key == "f6":
                event["action"] = "pause" if pause else "start"
            if key == "f5":
                event["point"] = tuple(self.position())
            self.events.put(event)
        except Exception as exc:
            self.events.put({"type": "control_error", "message": str(exc)})

    def close(self):
        if self.native:
            self.native.close()
