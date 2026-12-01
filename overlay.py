from __future__ import annotations

import math
import tkinter as tk

from .geometry import preview_layout
from .image_data import rgb_pixel
from .windows import make_click_through, monitor_work_area, root_hwnd, show_without_activation

TRANSPARENT = "#010203"
MAX_DOTS = 4000
MAX_LINES = 400


class ProgressOverlay:
    """Color-key transparency, topmost, click-through and no activation on Windows."""
    MIN_WIDTH, MIN_HEIGHT = 420, 72
    def __init__(self, root):
        self.window = tk.Toplevel(root)
        self.window.withdraw()
        self.window.overrideredirect(True)
        self.window.configure(bg=TRANSPARENT)
        self.window.attributes("-transparentcolor", TRANSPARENT)
        self.window.attributes("-topmost", True)
        self.canvas = tk.Canvas(self.window, width=420, height=72, bg=TRANSPARENT,
                                highlightthickness=0, takefocus=0)
        self.canvas.pack()
        # Outline text stays legible against both dark and light game surfaces.
        self.outlines = []
        for dx, dy in ((-1, -1), (-1, 1), (1, -1), (1, 1)):
            self.outlines.append(self.canvas.create_text(12 + dx, 9 + dy, anchor="nw", fill="#101018",
                font=("Segoe UI", 11, "bold"), text=""))
        self.text = self.canvas.create_text(12, 9, anchor="nw", fill="#78f5b6",
                                           font=("Segoe UI", 11, "bold"), text="")
        self.visible = False
        self.hwnd = None
        self.last_message = ""
        self.size = (self.MIN_WIDTH, self.MIN_HEIGHT)

    def show(self, message, color="#78f5b6", target_window=None, avoid=()):
        self.last_message = message
        self.canvas.itemconfigure(self.text, text=message, fill=color)
        for item in self.outlines:
            self.canvas.itemconfigure(item, text=message)
        # Grow with the text so long messages are never cut off.
        bbox = self.canvas.bbox(self.text, *self.outlines)
        if bbox:
            self.size = (max(self.MIN_WIDTH, bbox[2] + 12),
                         max(self.MIN_HEIGHT, bbox[3] + 9))
            self.canvas.configure(width=self.size[0], height=self.size[1])
        self.place(target_window, avoid)
        if not self.visible:
            # Realize native styles while hidden, then show without activating.
            self.window.update_idletasks()
            self.hwnd = root_hwnd(self.window)
            make_click_through(self.hwnd)
            self.window.deiconify()
            self.window.update_idletasks()
            make_click_through(self.hwnd)
            show_without_activation(self.hwnd)
            self.visible = True
        else:
            self.window.update_idletasks()
            make_click_through(self.hwnd)
            show_without_activation(self.hwnd)

    def place(self, target_window=None, avoid=()):
        """Top-right of the screen, or another corner when that one would
        cover an ``avoid`` rectangle (the canvas and colour panel are read
        from the screen, and screenshots include this window)."""
        left, top, right, bottom = monitor_work_area(target_window)
        (width, height), margin = self.size, 16
        corners = [(right - width - margin, top + margin), (left + margin, top + margin),
                   (right - width - margin, bottom - height - margin),
                   (left + margin, bottom - height - margin)]

        def clear(x, y):
            return all(x + width <= a_left or a_right <= x or y + height <= a_top
                       or a_bottom <= y for a_left, a_top, a_right, a_bottom in avoid)

        x, y = next((corner for corner in corners if clear(*corner)), corners[0])
        self.window.geometry(f"{width}x{height}{x:+d}{y:+d}")

    def hide(self):
        # Instructions stay available between actions.
        if self.visible:
            self.window.update_idletasks()

    def close(self):
        self.window.destroy()


class GridOverlay:
    """Preview of every cell the painter will click, drawn over the game.

    Like the working music-note overlay, it uses a color-key transparent,
    topmost, non-activating and click-through Toplevel. It only visualises
    the same ``map_pixel_center`` mapping used by the painter; it never sends
    input and never reads the game.
    """
    def __init__(self, root):
        self.window = tk.Toplevel(root)
        self.window.withdraw()
        self.window.overrideredirect(True)
        self.window.configure(bg=TRANSPARENT)
        self.window.attributes("-transparentcolor", TRANSPARENT)
        self.window.attributes("-topmost", True)
        self.canvas = tk.Canvas(self.window, bg=TRANSPARENT, highlightthickness=0, takefocus=0)
        self.canvas.pack(fill="both", expand=True)
        self.visible = False
        self.hwnd = None

    def show(self, rectangle, columns, rows, image=None, background=(255, 255, 255),
             skip=frozenset()):
        try:
            layout = preview_layout(rectangle, columns, rows)
        except (TypeError, IndexError, OverflowError, ZeroDivisionError) as exc:
            raise ValueError("Preview geometry is invalid — check the four F5 corners") from exc
        left, top, right, bottom = layout["bounds"]
        pad = 3
        origin_x = int(math.floor(left)) - pad
        origin_y = int(math.floor(top)) - pad
        # A bad point or a partially completed calibration must not crash the GUI.
        width = max(1, int(math.ceil(right)) + pad - origin_x)
        height = max(1, int(math.ceil(bottom)) + pad - origin_y)

        self.canvas.configure(width=width, height=height)
        self.canvas.delete("all")
        self._draw(layout, origin_x, origin_y, columns, rows, image, background, skip)

        self.window.geometry(f"{width}x{height}{origin_x:+d}{origin_y:+d}")
        if not self.visible:
            # Realize the native window while hidden so the click-through and
            # no-activate styles apply before the first visible frame.
            self.window.update_idletasks()
            self.hwnd = root_hwnd(self.window)
            make_click_through(self.hwnd)
            self.window.deiconify()
            self.window.update_idletasks()
            make_click_through(self.hwnd)
            show_without_activation(self.hwnd)
            self.visible = True
        else:
            self.window.update_idletasks()
            make_click_through(self.hwnd)
            show_without_activation(self.hwnd)
        return layout

    def _draw(self, layout, origin_x, origin_y, columns, rows, image, background, skip=frozenset()):
        canvas = self.canvas
        xs, ys = layout["x_centers"], layout["y_centers"]
        vertical_lines = [
            tuple(value - origin_x if index == 0 else value - origin_y
                  for index, value in enumerate(point))
            for line in layout["vertical_lines"] for point in line
        ]
        vertical_lines = list(zip(vertical_lines[::2], vertical_lines[1::2]))
        horizontal_lines = [
            tuple(value - origin_x if index == 0 else value - origin_y
                  for index, value in enumerate(point))
            for line in layout["horizontal_lines"] for point in line
        ]
        horizontal_lines = list(zip(horizontal_lines[::2], horizontal_lines[1::2]))
        width = int(canvas.cget("width"))
        height = int(canvas.cget("height"))

        # Cell boundaries. Large grids are sampled so the overlay stays light.
        x_step = max(1, math.ceil(len(vertical_lines) / MAX_LINES))
        y_step = max(1, math.ceil(len(horizontal_lines) / MAX_LINES))
        for index, (start, end) in enumerate(vertical_lines):
            if index % x_step and index not in (0, len(vertical_lines) - 1):
                continue
            canvas.create_line(*start, *end, fill="#00e5ff", width=1)
        for index, (start, end) in enumerate(horizontal_lines):
            if index % y_step and index not in (0, len(horizontal_lines) - 1):
                continue
            canvas.create_line(*start, *end, fill="#00e5ff", width=1)

        # Highlight the first cell so the preview offers one easy calibration
        # spot check without adding a second marker at the far edge.
        if columns and rows:
            def local(point):
                return point[0] - origin_x, point[1] - origin_y

            first = [local(vertical_lines[0][0]), local(vertical_lines[1][0]),
                     local(vertical_lines[1][1]), local(vertical_lines[0][1])]
            canvas.create_polygon(*[value for point in first for value in point],
                                  outline="#39ff14", fill="", width=2)

        # Exact click targets. Each dot is the integer cursor position the
        # painter will use for that cell.
        cell_w = abs(xs[-1] - xs[0]) / max(1, columns - 1) if columns > 1 else width
        cell_h = abs(ys[-1] - ys[0]) / max(1, rows - 1) if rows > 1 else height
        if layout["points"] and columns * rows <= MAX_DOTS:
            # Keep one exact dot per target even when cells are tiny. The
            # overlay may overlap at that scale, but hiding dots would make
            # F8 disagree with the actual click plan.
            radius = 2 if min(cell_w, cell_h) >= 10 else 1
            for row in range(rows):
                for column, (x, y) in enumerate(layout["points"][row]):
                    if row * columns + column in skip:
                        continue  # not painted: no dot
                    local_x, local_y = x - origin_x, y - origin_y
                    fill = "#ff2d55"
                    if image is not None:
                        try:
                            red, green, blue = rgb_pixel(
                                image.getpixel((column, row)), tuple(background))
                            fill = f"#{red:02x}{green:02x}{blue:02x}"
                        except Exception:
                            fill = "#ff2d55"
                    canvas.create_oval(local_x - radius, local_y - radius,
                                       local_x + radius, local_y + radius,
                                       fill=fill, outline="#0a0a0a")

    def hide(self):
        self.window.withdraw()
        self.visible = False

    def close(self):
        self.window.destroy()
