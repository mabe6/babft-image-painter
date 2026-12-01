"""Small, pointer-safe Win32 helpers for normal desktop UI only."""
from __future__ import annotations

import ctypes
import time
from contextlib import contextmanager
from ctypes import wintypes
from functools import lru_cache


MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_MOVE_NOCOALESCE = 0x2000
MOUSEEVENTF_ABSOLUTE = 0x8000
MOUSEEVENTF_VIRTUALDESK = 0x4000
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79
KEYEVENTF_KEYUP = 0x0002
PAINT_PATH_CHECK_EVERY = 8
# Virtual-key codes of the named keys the painter presses.
NAMED_KEYS = {"enter": 0x0D, "backspace": 0x08, "delete": 0x2E, "end": 0x23,
              "home": 0x24, "shift": 0x10, "ctrl": 0x11, "alt": 0x12}
# VkKeyScanW shift-state bits and the modifier keys they stand for.
_MODIFIERS = ((4, 0x12), (2, 0x11), (1, 0x10))


class _MouseInput(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _KeyboardInput(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class _InputUnion(ctypes.Union):
    _fields_ = [
        ("mi", _MouseInput),
        ("ki", _KeyboardInput),
        ("padding", ctypes.c_byte * (ctypes.sizeof(ctypes.c_void_p) * 3)),
    ]


class _Input(ctypes.Structure):
    _anonymous_ = ("union",)
    _fields_ = [("type", wintypes.DWORD), ("union", _InputUnion)]


@lru_cache(maxsize=1)
def _user32():
    return ctypes.WinDLL("user32", use_last_error=True)


@lru_cache(maxsize=1)
def _winmm():
    winmm = ctypes.WinDLL("winmm", use_last_error=True)
    winmm.timeBeginPeriod.argtypes = [wintypes.UINT]
    winmm.timeBeginPeriod.restype = wintypes.UINT
    winmm.timeEndPeriod.argtypes = [wintypes.UINT]
    winmm.timeEndPeriod.restype = wintypes.UINT
    return winmm


@contextmanager
def _high_resolution_timer():
    """Temporarily request the 1 ms Windows scheduler resolution."""
    started = False
    try:
        started = _winmm().timeBeginPeriod(1) == 0
    except (AttributeError, OSError):
        pass
    try:
        yield
    finally:
        if started:
            _winmm().timeEndPeriod(1)



def enable_dpi_awareness():
    user32 = _user32()
    try:
        fn = user32.SetProcessDpiAwarenessContext
        fn.argtypes = [ctypes.c_void_p]
        fn.restype = wintypes.BOOL
        fn(ctypes.c_void_p(-4))  # PER_MONITOR_AWARE_V2; must precede Tk creation.
    except AttributeError:
        user32.SetProcessDPIAware()


def foreground_window():
    user32 = _user32()
    user32.GetForegroundWindow.restype = wintypes.HWND
    hwnd = user32.GetForegroundWindow()
    title = ctypes.create_unicode_buffer(512)
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW(hwnd, title, len(title))
    return int(hwnd or 0), title.value


def primary_screen_size():
    """Width and height of the primary monitor in physical pixels."""
    user32 = _user32()
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)


def cursor_position():
    point = wintypes.POINT()
    if not _user32().GetCursorPos(ctypes.byref(point)):
        raise ctypes.WinError(ctypes.get_last_error())
    return point.x, point.y


def client_screen_bounds(hwnd):
    """Return client edges in physical screen coordinates, excluding the window frame."""
    user32 = _user32()
    user32.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetClientRect.restype = wintypes.BOOL
    user32.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
    user32.ClientToScreen.restype = wintypes.BOOL
    rect = wintypes.RECT()
    if not user32.GetClientRect(hwnd, ctypes.byref(rect)):
        raise ctypes.WinError(ctypes.get_last_error())
    origin = wintypes.POINT(rect.left, rect.top)
    if not user32.ClientToScreen(hwnd, ctypes.byref(origin)):
        raise ctypes.WinError(ctypes.get_last_error())
    return origin.x, origin.y, origin.x + rect.right - rect.left, origin.y + rect.bottom - rect.top


def send_mouse_input(flags: int, *, x: int = 0, y: int = 0):
    """Insert ordinary native mouse events into the Windows system input stream."""
    event = _Input(type=0, mi=_MouseInput(int(x), int(y), 0, int(flags), 0, 0))
    user32 = _user32()
    user32.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(_Input), ctypes.c_int]
    user32.SendInput.restype = wintypes.UINT
    if user32.SendInput(1, ctypes.byref(event), ctypes.sizeof(_Input)) != 1:
        raise ctypes.WinError(ctypes.get_last_error())


def jump_cursor(x: int, y: int):
    """Move the pointer to a physical screen pixel with one absolute SendInput event.

    One event instead of dozens of 1 px relative steps: Roblox sees a single
    clear mouse-move and the cursor lands exactly on the target. The caller adds
    a short wiggle afterwards so the game's own input loop registers the position.
    """
    user32 = _user32()
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    left = user32.GetSystemMetrics(SM_XVIRTUALSCREEN)
    top = user32.GetSystemMetrics(SM_YVIRTUALSCREEN)
    width = max(2, user32.GetSystemMetrics(SM_CXVIRTUALSCREEN))
    height = max(2, user32.GetSystemMetrics(SM_CYVIRTUALSCREEN))
    # ceil(pixel * 65536 / size) maps back to exactly this pixel on Windows.
    ax = ((int(x) - left) * 65536 + width - 1) // width
    ay = ((int(y) - top) * 65536 + height - 1) // height
    send_mouse_input(
        MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
        x=max(0, min(65535, ax)), y=max(0, min(65535, ay)))


def screen_pixel(x: int, y: int) -> tuple[int, int, int]:
    """Read one visible screen pixel as (r, g, b) through plain GDI."""
    return screen_pixels([(x, y)])[0]


def screen_pixels(points) -> list[tuple[int, int, int]]:
    """Read many visible screen pixels through one shared GDI device context.

    The audit reads thousands of cells; opening and closing a device context per
    pixel dominates the cost, so callers pass one batch per image row instead.
    """
    user32 = _user32()
    gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
    user32.GetDC.argtypes = [wintypes.HWND]
    user32.GetDC.restype = wintypes.HDC
    user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    user32.ReleaseDC.restype = ctypes.c_int
    gdi32.GetPixel.argtypes = [wintypes.HDC, ctypes.c_int, ctypes.c_int]
    gdi32.GetPixel.restype = wintypes.DWORD
    pixels = []
    hdc = user32.GetDC(None)
    if not hdc:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        for x, y in points:
            value = gdi32.GetPixel(hdc, int(x), int(y))
            if value == 0xFFFFFFFF:
                raise OSError(f"Cannot read screen pixel ({x}, {y})")
            pixels.append((value & 0xFF, (value >> 8) & 0xFF, (value >> 16) & 0xFF))
    finally:
        user32.ReleaseDC(None, hdc)
    return pixels


def _movement_interval_seconds(duration_ms: int, event_interval_ms: int, steps: int) -> float:
    delays = []
    if duration_ms > 0:
        delays.append(duration_ms / 1000 / max(1, steps))
    if event_interval_ms > 0:
        delays.append(event_interval_ms / 1000)
    return max(delays, default=0.0)


def _wait_until(deadline: float):
    """Wait on a high-resolution deadline without accumulating drift."""
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            return
        # Sleep most of the remaining time, then yield/spin over the final
        # fraction. This keeps SendInput cadence closer to a real poll loop
        # than one coarse sleep per event.
        if remaining > 0.002:
            time.sleep(remaining - 0.001)
        elif remaining > 0.0002:
            time.sleep(0)


def move_cursor(x: int, y: int, mode: str = "relative", duration_ms: int = 0,
                max_step_px: int = 20, event_interval_ms: int = 0):
    """Move only through small relative Win32 mouse events; never teleport."""
    if mode != "relative":
        raise ValueError("Cursor movement only supports relative mouse events")
    target_x, target_y = int(x), int(y)
    # Relative input is applied to the real pointer position. A logical target
    # can be stale after Windows has processed a queued event, so prefer the
    # current OS position whenever it is available.
    start_x, start_y = cursor_position()
    dx, dy = target_x - start_x, target_y - start_y
    distance = max(abs(dx), abs(dy))
    if not distance:
        return

    step_size = max(1, int(max_step_px))
    steps = max(1, (distance + step_size - 1) // step_size)
    previous_x, previous_y = start_x, start_y
    flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE
    interval = _movement_interval_seconds(duration_ms, event_interval_ms, steps)
    next_deadline = time.perf_counter()
    with _high_resolution_timer():
        for step in range(1, steps + 1):
            next_x = round(start_x + dx * step / steps)
            next_y = round(start_y + dy * step / steps)
            step_dx, step_dy = next_x - previous_x, next_y - previous_y
            if step_dx or step_dy:
                send_mouse_input(flags, x=step_dx, y=step_dy)
            previous_x, previous_y = next_x, next_y
            if step < steps and (step_dx or step_dy):
                if interval:
                    next_deadline += interval
                    _wait_until(next_deadline)


def move_cursor_path(waypoints, *, pixel_interval_ms: float,
                     on_cell=None, max_step_px: int = 1, check=None,
                     final_wait_ms: float = 1000 / 60, on_reach=None):
    """Send one timed relative path with cell callbacks.

    ``on_cell(n)`` runs for every cell once the whole path is done, so an
    interrupted drag counts nothing. ``on_reach(n)`` runs the moment the
    pointer reaches cell n; it must be quick (it is only for showing progress).

    Diagonal packets are allowed during held-button painting. The number of
    packets follows the longer screen axis, so the configured ms/px cadence
    stays unchanged while both coordinates can advance in one packet.
    """
    path = []
    for waypoint in waypoints:
        if len(waypoint) == 3:
            x, y, is_cell = waypoint
            duration_ms = None
        elif len(waypoint) == 4:
            x, y, is_cell, duration_ms = waypoint
            duration_ms = float(duration_ms)
        else:
            raise ValueError("waypoints must contain x, y, cell flag and optional duration")
        if duration_ms is not None and duration_ms < 0:
            raise ValueError("waypoint duration must not be negative")
        path.append((int(x), int(y), bool(is_cell), duration_ms))
    if pixel_interval_ms < 0:
        raise ValueError("pixel_interval_ms must not be negative")
    if not path:
        return cursor_position()

    start_x, start_y = cursor_position()
    previous_x, previous_y = start_x, start_y
    step_size = max(1, int(max_step_px))
    step_counts = []
    for x, y, _is_cell, _duration in path:
        distance = max(abs(x - previous_x), abs(y - previous_y))
        step_counts.append((distance + step_size - 1) // step_size)
        previous_x, previous_y = x, y
    flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE
    current_x, current_y = start_x, start_y
    start_time = time.perf_counter()
    elapsed_ms = 0.0
    sent_steps = 0
    cell_index = 0
    reached_cells = []
    with _high_resolution_timer():
        for (target_x, target_y, is_cell, duration_ms), steps in zip(path, step_counts):
            dx, dy = target_x - current_x, target_y - current_y
            distance = max(abs(dx), abs(dy))
            duration = distance * pixel_interval_ms if duration_ms is None else duration_ms
            interval = duration / steps if steps else 0.0
            if steps:
                previous_step_x, previous_step_y = current_x, current_y
                for step in range(1, steps + 1):
                    if check is not None and sent_steps % PAINT_PATH_CHECK_EVERY == 0:
                        check()
                    next_x = round(current_x + dx * step / steps)
                    next_y = round(current_y + dy * step / steps)
                    step_dx, step_dy = next_x - previous_step_x, next_y - previous_step_y
                    if step_dx or step_dy:
                        if sent_steps and interval:
                            elapsed_ms += interval
                            _wait_until(start_time + elapsed_ms / 1000)
                        send_mouse_input(flags, x=step_dx, y=step_dy)
                        sent_steps += 1
                    previous_step_x, previous_step_y = next_x, next_y
                current_x, current_y = target_x, target_y
            if is_cell:
                reached_cells.append(cell_index)
                if on_reach is not None:
                    on_reach(cell_index)
                cell_index += 1

    if check is not None:
        check()
    if cell_index and final_wait_ms > 0:
        _wait_until(time.perf_counter() + final_wait_ms / 1000)
        if check is not None:
            check()
    if on_cell is not None:
        for index in reached_cells:
            on_cell(index)
    return current_x, current_y


def send_key_input(vk: int, *, key_up: bool = False):
    """Send one ordinary keyboard event.

    keybd_event is accepted by Roblox text boxes where a synthetic SendInput
    key packet is ignored, while remaining ordinary foreground input.
    """
    user32 = _user32()
    user32.keybd_event.argtypes = [wintypes.BYTE, wintypes.BYTE, wintypes.DWORD, ctypes.c_size_t]
    user32.keybd_event.restype = None
    user32.keybd_event(int(vk), 0, KEYEVENTF_KEYUP if key_up else 0, 0)


def key_code(key: str):
    """Virtual key and the modifier keys needed to type ``key`` on this layout.

    ``key`` is a name from NAMED_KEYS or one character. Characters go through
    the active keyboard layout: on AZERTY the digits need Shift.
    """
    if key in NAMED_KEYS:
        return NAMED_KEYS[key], ()
    if len(key) != 1:
        raise ValueError(f"Unsupported key: {key!r}")
    user32 = _user32()
    user32.VkKeyScanW.argtypes = [wintypes.WCHAR]
    user32.VkKeyScanW.restype = ctypes.c_short
    code = user32.VkKeyScanW(key)
    if code == -1:
        raise ValueError(f"The keyboard layout cannot type {key!r}")
    shift_state = (code >> 8) & 0xFF
    return code & 0xFF, tuple(vk for bit, vk in _MODIFIERS if shift_state & bit)


def press_key(key: str):
    """Press and release one key, holding the modifiers the layout needs."""
    vk, modifiers = key_code(key)
    for modifier in modifiers:
        send_key_input(modifier)
    send_key_input(vk)
    send_key_input(vk, key_up=True)
    for modifier in reversed(modifiers):
        send_key_input(modifier, key_up=True)


def root_hwnd(widget):
    user32 = _user32()
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    return int(user32.GetAncestor(widget.winfo_id(), 2) or widget.winfo_id())


def window_at_point(x, y):
    user32 = _user32()
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    hwnd = user32.WindowFromPoint(wintypes.POINT(x, y))
    user32.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetAncestor.restype = wintypes.HWND
    return int(user32.GetAncestor(hwnd, 2) or hwnd or 0)


def overlay_flags(hwnd):
    user32 = _user32()
    get = getattr(user32, "GetWindowLongPtrW", user32.GetWindowLongW)
    get.argtypes = [wintypes.HWND, ctypes.c_int]
    get.restype = ctypes.c_ssize_t
    return int(get(hwnd, -20))


def make_click_through(hwnd):
    user32 = _user32()
    setter = getattr(user32, "SetWindowLongPtrW", user32.SetWindowLongW)
    setter.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_ssize_t]
    setter.restype = ctypes.c_ssize_t
    # LAYERED | TRANSPARENT | NOACTIVATE | TOOLWINDOW
    style = (overlay_flags(hwnd) | 0x00080000 | 0x20 | 0x08000000 | 0x80) & ~0x00040000
    ctypes.set_last_error(0)
    previous = setter(hwnd, -20, style)
    if not previous and ctypes.get_last_error():
        raise ctypes.WinError(ctypes.get_last_error())
    user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, wintypes.UINT]
    # Topmost, do not activate, preserve size/position, refresh styles.
    if not user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, 0x0010 | 0x0001 | 0x0002 | 0x0020):
        raise ctypes.WinError(ctypes.get_last_error())
    return style


def show_without_activation(hwnd):
    user32 = _user32()
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow(hwnd, 4)  # SW_SHOWNOACTIVATE
    make_click_through(hwnd)


def monitor_work_area(hwnd=None):
    class MonitorInfo(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]
    user32 = _user32()
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.MonitorFromWindow.restype = wintypes.HANDLE
    user32.GetMonitorInfoW.argtypes = [wintypes.HANDLE, ctypes.POINTER(MonitorInfo)]
    monitor = user32.MonitorFromWindow(hwnd or 0, 2)
    if not monitor:
        # The game can close between a hotkey event and Tk's next poll.
        monitor = user32.MonitorFromWindow(0, 2)
    info = MonitorInfo()
    info.cbSize = ctypes.sizeof(info)
    if not user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
        raise ctypes.WinError(ctypes.get_last_error())
    rect = info.rcWork
    return rect.left, rect.top, rect.right, rect.bottom


SPI_GETMOUSE, SPI_SETMOUSE = 0x0003, 0x0004
SPI_GETMOUSESPEED, SPI_SETMOUSESPEED = 0x0070, 0x0071


@contextmanager
def exact_pointer_motion():
    """Temporarily disable pointer acceleration so 1 px of input is 1 px on screen."""
    user32 = _user32()
    user32.SystemParametersInfoW.argtypes = [wintypes.UINT, wintypes.UINT,
                                            ctypes.c_void_p, wintypes.UINT]
    user32.SystemParametersInfoW.restype = wintypes.BOOL
    old_mouse = (ctypes.c_int * 3)()
    old_speed = ctypes.c_int()
    got_mouse = user32.SystemParametersInfoW(SPI_GETMOUSE, 0, old_mouse, 0)
    got_speed = user32.SystemParametersInfoW(SPI_GETMOUSESPEED, 0, ctypes.byref(old_speed), 0)
    try:
        if got_mouse:
            flat = (ctypes.c_int * 3)(0, 0, 0)
            user32.SystemParametersInfoW(SPI_SETMOUSE, 0, flat, 0)
        if got_speed:
            user32.SystemParametersInfoW(SPI_SETMOUSESPEED, 0, ctypes.c_void_p(10), 0)
        yield
    finally:
        if got_mouse:
            user32.SystemParametersInfoW(SPI_SETMOUSE, 0, old_mouse, 0)
        if got_speed:
            user32.SystemParametersInfoW(SPI_SETMOUSESPEED, 0, ctypes.c_void_p(old_speed.value), 0)


def grab_screen(left, top, right, bottom):
    """One consistent RGB snapshot of only the requested screen rectangle."""
    from PIL import ImageGrab
    # Capturing the whole virtual desktop and cropping it is needlessly costly
    # during the audit: a large image can request hundreds of cell batches.
    # Pillow accepts desktop coordinates for a bounded all-screens capture,
    # including negative coordinates on a multi-monitor virtual desktop.
    return ImageGrab.grab(bbox=(int(left), int(top), int(right), int(bottom)),
                          all_screens=True).convert("RGB")
