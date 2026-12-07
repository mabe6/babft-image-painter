"""The painter window: 1 calibrate, 2 choose the image, 3 paint."""
from __future__ import annotations

import copy
import os
import queue
import shutil
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import colorchooser, filedialog, messagebox, ttk

from . import __version__
from .checkpoint import CORNERS, MERGE_STRENGTH_MAX, load_state, save_state
from .controls import CALIBRATION_POINTS, CalibrationSession, HotkeyBridge, point_label
from .corners import CornerError, refine_corners
from .geometry import cell_shape, offset_quad
from .image_data import prepare_image, transparent_cells
from .logging_config import get_logger, set_file_logging, setup_logging
from .overlay import GridOverlay, ProgressOverlay
from .painting import DesktopBackend, run_paint, validate_calibration
from .windows import (client_screen_bounds, cursor_position, enable_dpi_awareness,
                      exact_pointer_motion, foreground_window, grab_screen, screen_pixel)

logger = get_logger("app")

POINT_NAMES = {
    "top_left": "Top-left", "top_right": "Top-right",
    "bottom_right": "Bottom-right", "bottom_left": "Bottom-left",
    "rgb_r": "R field", "rgb_g": "G field", "rgb_b": "B field",
    "rgb_swatch": "Color preview",
}
FIELD_INDEX = {"rgb_r": 0, "rgb_g": 1, "rgb_b": 2}
MAX_GRID = 400
# Before the worker's first estimate, the cell pace is shown after this long.
ETA_FALLBACK_SECONDS = 15
ERROR_COLOR = "#ff6b6b"  # problems show red on the overlay
OK_COLOR = "#78f5b6"
WARN_COLOR = "#ffd166"  # worth a look, but painting goes on
# Cells whose width and height differ more than this are not square, which
# means the image has a different row count than the game canvas.
CELL_SHAPE_TOLERANCE = .02
WARN_START_DELAY_MS = 4000
OVERLAY_REFRESH_SECONDS = .25  # how often a running overlay is redrawn
GREY = "#5a5a5a"
HOTKEYS = "F5 calibrate · F6 start/pause · F7 stop · F8 grid preview"


def _duration(seconds: float) -> str:
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


class PainterApp:
    PAD = 12
    GAP = 8
    ROW = 3
    WRAP = 410  # wrap long messages instead of widening the window

    def __init__(self, root: tk.Tk, state_path: Path, backend=None, *, hotkeys=True):
        self.root, self.state_path = root, Path(state_path)
        self.state, recovery = load_state(self.state_path)
        set_file_logging(self.state_path.parent, self.state["log_enabled"])
        if recovery:
            logger.warning("Saved state unusable, starting fresh: %s", recovery)
        # Tests inject a fake backend; normally each run gets a fresh one.
        self.backend = backend
        self.grab_screen = grab_screen  # tests inject a screen snapshot
        self.corners_before = None  # (corners, offsets) before the last auto-correction
        self.events = queue.Queue()
        self.stop_event, self.running_event = threading.Event(), threading.Event()
        self.worker = None
        self.closing = False
        self.cancel_requested = False
        self.calibration = CalibrationSession()
        self.hotkeys = None
        self.target_window = None
        self.capture_window = None
        self.warnings = []
        self.run_started = None
        self.eta = None  # (seconds left, when the worker estimated them)
        self.rate_anchor = None  # (time, cells done) at the run's first painted cell
        self.shown_done = None  # cells reached by the drag in progress
        self.overlay_progress = False  # the overlay shows the progress line
        self.overlay_refreshed = 0.0  # when the timer last redrew it
        self.poll_job = None
        self._prepared_cache = None
        self._skip_cache = None
        self._source_size_cache = None
        self._updating = False

        self._build_ui()
        self._match_grid_to_image()
        self.overlay = ProgressOverlay(root)
        self.pending_start = None
        self.warn_delay_ms = WARN_START_DELAY_MS
        self.grid_overlay = GridOverlay(root)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.report_callback_exception = self._report_error
        self._refresh_all()
        self._status(f"Saved state could not be read ({recovery}); starting fresh"
                     if recovery else "Ready", error=bool(recovery))
        if hotkeys:
            try:
                self.hotkeys = HotkeyBridge(
                    self.events, self.stop_event,
                    backend.position if backend else cursor_position,
                    foreground_window, self.running_event)
                error = self.hotkeys.register()
                if error:
                    raise RuntimeError(error)
            except Exception as exc:
                logger.error("Global hotkeys unavailable: %s", exc)
                self._status("Global hotkeys unavailable", error=True)
                messagebox.showerror("F5–F8 hotkeys", str(exc), parent=root)
        if not recovery:
            self._save()
        self.poll_job = self.root.after(40, self._poll_events)

    # ------------------------------------------------------------------ layout

    def _section(self, parent, row, title):
        frame = ttk.LabelFrame(parent, text=title, padding=10)
        frame.grid(row=row, column=0, sticky="ew", pady=(0 if row == 0 else self.GAP, 0))
        frame.columnconfigure(0, weight=1)
        return frame

    def _spinbox(self, parent, variable, low, high, commit, width=5):
        spin = ttk.Spinbox(parent, from_=low, to=high, width=width, textvariable=variable,
                           command=commit)
        spin.bind("<Return>", lambda _event: commit())
        spin.bind("<FocusOut>", lambda _event: commit())
        self.config_widgets.append(spin)
        return spin

    def _build_ui(self):
        self.root.title(f"BABFT Image Painter {__version__}")
        self.root.resizable(False, False)
        outer = ttk.Frame(self.root, padding=self.PAD)
        outer.grid(sticky="nsew")
        outer.columnconfigure(0, weight=1)
        self.config_widgets = []
        self._build_calibration(self._section(outer, 0, "Calibrate"))
        self._build_image(self._section(outer, 1, "Image"))
        self._build_paint(self._section(outer, 2, "Paint"))

    def _build_calibration(self, box):
        self.point_vars = {key: tk.StringVar() for key in CALIBRATION_POINTS}
        points = ttk.Frame(box)
        points.grid(row=0, column=0, sticky="ew")
        for column in (0, 4):
            points.columnconfigure(column, minsize=108)
            points.columnconfigure(column + 1, weight=1, uniform="coords")
        points.columnconfigure(3, minsize=3 * self.GAP)
        bold = ("TkDefaultFont", 9, "bold")
        groups = (("Canvas corners", CALIBRATION_POINTS[:4]),
                  ("Color panel", CALIBRATION_POINTS[4:]))
        for side, (title, keys) in enumerate(groups):
            column = side * 4
            ttk.Label(points, text=title, font=bold).grid(
                row=0, column=column, columnspan=3, sticky="w", pady=(0, self.ROW))
            for row, key in enumerate(keys, start=1):
                ttk.Label(points, text=POINT_NAMES[key]).grid(
                    row=row, column=column, sticky="w", pady=1)
                ttk.Label(points, textvariable=self.point_vars[key]).grid(
                    row=row, column=column + 1, sticky="w", pady=1)
                button = ttk.Button(points, text="Set", width=5,
                                    command=lambda key=key: self.arm_calibration(key))
                button.grid(row=row, column=column + 2, sticky="e", pady=1)
                self.config_widgets.append(button)
        self.calibrate_button = ttk.Button(points, command=self.arm_calibration)
        self.calibrate_button.grid(row=5, column=0, columnspan=3, sticky="ew",
                                   pady=(self.ROW + 2, 0))
        self.config_widgets.append(self.calibrate_button)
        button = ttk.Button(points, text="Read color preview", command=self.test_swatch)
        button.grid(row=5, column=4, columnspan=3, sticky="ew", pady=(self.ROW + 2, 0))
        self.config_widgets.append(button)

        # Optional per-corner nudges, hidden until needed.
        self.offsets_open = tk.BooleanVar(value=any(
            any(value) for value in self.state["corner_offsets"].values()))
        corner_tools = ttk.Frame(box)
        corner_tools.grid(row=1, column=0, sticky="ew", pady=(self.GAP, 0))
        corner_tools.columnconfigure(0, weight=1)
        toggle = ttk.Checkbutton(corner_tools, text="Fine-tune corners (px)",
                                 variable=self.offsets_open, command=self._show_offsets)
        toggle.grid(row=0, column=0, sticky="w")
        self.fix_corners_button = ttk.Button(corner_tools, text="Auto-correct corners",
                                             command=self.auto_correct_corners)
        self.fix_corners_button.grid(row=0, column=1, padx=(0, self.ROW))
        self.config_widgets.append(self.fix_corners_button)
        button = ttk.Button(corner_tools, text="Undo", width=6,
                            command=self.undo_corner_correction)
        button.grid(row=0, column=2)
        self.config_widgets.append(button)
        self.offsets_frame = ttk.Frame(box)
        self.offsets_frame.grid(row=2, column=0, sticky="ew", pady=(self.ROW, 0))
        self.corner_offset_vars = {
            corner: (tk.StringVar(), tk.StringVar()) for corner in CORNERS}
        for column in (0, 4):
            self.offsets_frame.columnconfigure(column, weight=1, uniform="corner")
        self.offsets_frame.columnconfigure(3, minsize=2 * self.GAP)
        for header in (1, 5):
            ttk.Label(self.offsets_frame, text="X").grid(row=0, column=header)
            ttk.Label(self.offsets_frame, text="Y").grid(row=0, column=header + 1)
        for index, corner in enumerate(("top_left", "top_right", "bottom_left", "bottom_right")):
            row, side = divmod(index, 2)
            column = side * 4
            ttk.Label(self.offsets_frame, text=POINT_NAMES[corner]).grid(
                row=row + 1, column=column, sticky="w", pady=1)
            for axis in (0, 1):
                variable = self.corner_offset_vars[corner][axis]
                spin = self._spinbox(self.offsets_frame, variable, -500, 500,
                                     lambda: self._offsets_changed(restore=True))
                spin.grid(row=row + 1, column=column + 1 + axis, padx=(self.ROW, 0), pady=1)
                variable.trace_add("write", lambda *_args: self._offsets_changed())
        self._show_offsets()

    def _build_image(self, box):
        top = ttk.Frame(box)
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(1, weight=1)
        self.load_button = ttk.Button(top, text="Select image…", command=self.load_image)
        self.load_button.grid(row=0, column=0, sticky="w")
        self.config_widgets.append(self.load_button)
        self.image_var = tk.StringVar()
        ttk.Label(top, textvariable=self.image_var).grid(
            row=0, column=1, sticky="w", padx=(self.GAP, 0))

        merge = ttk.Frame(box)
        merge.grid(row=2, column=0, sticky="ew", pady=(self.GAP, 0))
        self.merge_var = tk.BooleanVar()
        check = ttk.Checkbutton(merge, text="Merge similar colors", variable=self.merge_var,
                                command=self._commit_merge)
        check.pack(side="left")
        self.config_widgets.append(check)
        ttk.Label(merge, text="Strength").pack(side="left", padx=(2 * self.GAP, 4))
        self.strength_var = tk.StringVar()
        self.strength_spin = self._spinbox(merge, self.strength_var, 1, MERGE_STRENGTH_MAX,
                                           self._commit_merge, width=4)
        self.strength_spin.pack(side="left")
        self.colors_var = tk.StringVar()
        ttk.Label(merge, textvariable=self.colors_var, foreground=GREY).pack(
            side="left", padx=(2 * self.GAP, 0))

        skip = ttk.Frame(box)
        skip.grid(row=3, column=0, sticky="ew", pady=(self.GAP, 0))
        self.skip_var = tk.BooleanVar()
        check = ttk.Checkbutton(skip, text="Skip transparent pixels", variable=self.skip_var,
                                command=self._commit_skip)
        check.pack(side="left")
        self.config_widgets.append(check)
        ttk.Label(skip, text="from").pack(side="left", padx=(2 * self.GAP, 4))
        self.skip_percent_var = tk.StringVar()
        self.skip_spin = self._spinbox(skip, self.skip_percent_var, 1, 100,
                                       self._commit_skip, width=4)
        self.skip_spin.pack(side="left")
        ttk.Label(skip, text="% transparent").pack(side="left", padx=(4, 0))

        fill = ttk.Frame(box)
        fill.grid(row=4, column=0, sticky="ew", pady=(self.GAP, 0))
        ttk.Label(fill, text="Transparent areas").pack(side="left")
        self.background_swatch = tk.Label(fill, width=3, relief="solid", bd=1)
        self.background_swatch.pack(side="left", padx=(self.GAP, 4), ipady=1)
        self.background_var = tk.StringVar()
        ttk.Label(fill, textvariable=self.background_var, foreground=GREY).pack(side="left")
        self.background_button = ttk.Button(fill, text="Change…",
                                            command=self._choose_background)
        self.background_button.pack(side="right")
        self.config_widgets.append(self.background_button)

    def _build_paint(self, box):
        speed = ttk.Frame(box)
        speed.grid(row=0, column=0, sticky="ew")
        self.pace_var = tk.StringVar()
        ttk.Label(speed, textvariable=self.pace_var).pack(side="left")
        button = ttk.Button(speed, text="Relearn", command=self.relearn_pace)
        button.pack(side="right")
        self.config_widgets.append(button)

        actions = ttk.Frame(box)
        actions.grid(row=1, column=0, sticky="ew", pady=(self.GAP, 0))
        actions.columnconfigure(0, weight=3, uniform="action")
        actions.columnconfigure(1, weight=2, uniform="action")
        ttk.Style(self.root).configure("Start.TButton", font=("TkDefaultFont", 9, "bold"))
        self.toggle_button = ttk.Button(actions, text="Start / Resume — F6",
                                        style="Start.TButton", command=self.toggle_paint)
        self.toggle_button.grid(row=0, column=0, sticky="ew", ipady=4)
        self.preview_button = ttk.Button(actions, text="Preview grid — F8",
                                         command=self.toggle_grid_preview)
        self.preview_button.grid(row=0, column=1, sticky="ew", padx=(self.GAP, 0), ipady=4)
        self.config_widgets.append(self.preview_button)

        ttk.Separator(box).grid(row=2, column=0, sticky="ew", pady=self.GAP)
        self.status_var = tk.StringVar(value="Ready")
        ttk.Label(box, textvariable=self.status_var, wraplength=self.WRAP,
                  justify="left").grid(row=3, column=0, sticky="w")
        self.instruction_var = tk.StringVar()
        ttk.Label(box, textvariable=self.instruction_var, wraplength=self.WRAP,
                  justify="left", foreground=GREY).grid(row=4, column=0, sticky="w",
                                                        pady=(self.ROW, 0))
        extras = ttk.Frame(box)
        extras.grid(row=5, column=0, sticky="ew", pady=(self.GAP, 0))
        self.log_var = tk.BooleanVar(value=self.state["log_enabled"])
        ttk.Checkbutton(extras, text="Save log file", variable=self.log_var,
                        command=self._toggle_log).pack(side="left")
        ttk.Button(extras, text="Open data folder",
                   command=self.open_data_folder).pack(side="right")

    # --------------------------------------------------------------- refreshing

    def _refresh_all(self):
        self._updating = True
        try:
            for key in CALIBRATION_POINTS:
                self.point_vars[key].set(self._point_label(self._get_point(key)))
            for corner, variables in self.corner_offset_vars.items():
                for axis, variable in enumerate(variables):
                    variable.set(str(self.state["corner_offsets"][corner][axis]))
            self.merge_var.set(self.state["merge_colors"])
            self.strength_var.set(str(self.state["merge_strength"]))
            self.skip_var.set(self.state["skip_transparent"])
            self.skip_percent_var.set(str(self.state["skip_transparent_percent"]))
        finally:
            self._updating = False
        self.calibrate_button.configure(
            text="Calibrate missing points — F5" if self._missing_points()
            else "Recalibrate all points")
        self._sync_strength(self._busy())
        self._refresh_image_info()
        self._refresh_background()
        self.pace_var.set(self._pace_label())
        self._refresh_hint()

    @staticmethod
    def _point_label(point):
        return "—" if point is None else f"{point[0]}, {point[1]}"

    def _get_point(self, key):
        if key in FIELD_INDEX:
            return self.state["rgb_fields"][FIELD_INDEX[key]]
        return self.state[key]

    def _set_point(self, key, point):
        if key in FIELD_INDEX:
            self.state["rgb_fields"][FIELD_INDEX[key]] = point
        else:
            self.state[key] = point

    def _missing_points(self):
        return [key for key in CALIBRATION_POINTS if self._get_point(key) is None]

    def _refresh_hint(self):
        if self.calibration.pending:
            return  # the calibration prompt owns the line
        if self._busy():
            text = "Painting — leave the mouse alone. F6 pauses · F7 stops."
        elif self._missing_points():
            text = "1 — In Roblox, point at each spot and press F5."
        elif not self.state.get("image_path"):
            text = "2 — Select the image to paint."
        else:
            text = ("3 — In Roblox: equip the paint tool, open its color panel, "
                    "then press F6 there.")
        self.instruction_var.set(f"{text}\n{HOTKEYS}")

    def _sync_strength(self, running=False):
        enabled = self.state["merge_colors"] and not running
        self.strength_spin.configure(state="normal" if enabled else "disabled")
        skipping = self.state["skip_transparent"]
        self.skip_spin.configure(state="normal" if skipping and not running else "disabled")
        # Skipped pixels are not painted, so their fill color is not used.
        self.background_button.configure(
            state="normal" if not skipping and not running else "disabled")

    def _match_grid_to_image(self):
        """A state saved with a grid set by hand: one block per pixel again."""
        size = self._source_size()
        if size and max(size) <= MAX_GRID and (self.state["columns"], self.state["rows"]) != size:
            self.state.update(columns=size[0], rows=size[1])
            self._reset_progress()
            self._save()

    def _source_size(self):
        """Width and height of the image file, or None if it cannot be read."""
        path = self.state.get("image_path")
        if not path:
            return None
        if self._source_size_cache and self._source_size_cache[0] == path:
            return self._source_size_cache[1]
        try:
            from PIL import Image
            with Image.open(path) as image:
                size = image.size
        except Exception:
            size = None
        self._source_size_cache = (path, size)
        return size

    def _prepared(self):
        """``(image, colors_before, colors_after)`` exactly as it will be painted."""
        path = self.state.get("image_path")
        if not path:
            return None
        try:
            stamp = Path(path).stat().st_mtime_ns
        except OSError:
            return None
        strength = self.state["merge_strength"] if self.state["merge_colors"] else 0
        background = tuple(self.state["transparent_background"])
        keep_color = self.state["skip_transparent"]
        key = (path, stamp, self.state["columns"], self.state["rows"], background, strength,
               keep_color)
        if self._prepared_cache and self._prepared_cache[0] == key:
            return self._prepared_cache[1]
        try:
            result = prepare_image(path, self.state["columns"], self.state["rows"],
                                   background, strength, keep_color)
        except Exception as exc:
            logger.warning("Cannot open image %s: %s", path, exc)
            return None
        self._prepared_cache = (key, result)
        return result

    def _skip_cells(self):
        """Cells left unpainted: the transparent ones, when the option is on."""
        path = self.state.get("image_path")
        if not path or not self.state["skip_transparent"]:
            return frozenset()
        try:
            stamp = Path(path).stat().st_mtime_ns
        except OSError:
            return frozenset()
        percent = self.state["skip_transparent_percent"]
        key = (path, stamp, self.state["columns"], self.state["rows"], percent)
        if self._skip_cache and self._skip_cache[0] == key:
            return self._skip_cache[1]
        try:
            cells = transparent_cells(path, self.state["columns"], self.state["rows"], percent)
        except Exception as exc:
            logger.warning("Cannot read the transparency of %s: %s", path, exc)
            return frozenset()
        self._skip_cache = (key, cells)
        return cells

    def _refresh_image_info(self):
        path = self.state.get("image_path")
        if not path:
            self.image_var.set("No image selected")
            self.colors_var.set("")
            return
        size = self._source_size()
        if size is None:
            self.image_var.set(f"{Path(path).name} — cannot be opened")
            self.colors_var.set("")
            return
        skipped = f"  ·  {len(self._skip_cells()):,} skipped" if self.state["skip_transparent"] else ""
        self.image_var.set(f"{Path(path).name}  ·  {size[0]} × {size[1]}{skipped}")
        prepared = self._prepared()
        if prepared is None:
            self.colors_var.set("")
            return
        _image, before, after = prepared
        self.colors_var.set(f"{before:,} → {after:,} colors" if self.state["merge_colors"]
                            else f"{before:,} colors")

    def _refresh_background(self):
        color = self.state["transparent_background"]
        if self.state["skip_transparent"]:
            self.background_swatch.configure(background="#d9d9d9")
            self.background_var.set("not used")
            return
        self.background_swatch.configure(background="#{:02x}{:02x}{:02x}".format(*color))
        self.background_var.set("RGB {}, {}, {}".format(*color))

    def _pace_label(self):
        pace = self.state.get("learned_pace")
        if not pace:
            return "Speed: not learned yet — the first run learns it"
        return (f"Speed: {pace['interval']:g} ms/px · click {pace['press']:.0f} ms · "
                f"color entry {pace['rgb_frame']:.0f} ms")

    def _show_offsets(self):
        if self.offsets_open.get():
            self.offsets_frame.grid()
        else:
            self.offsets_frame.grid_remove()

    # ----------------------------------------------------------------- canvas

    def _raw_canvas_points(self):
        corners = [self.state.get(name) for name in CORNERS]
        if all(corners):
            return tuple(tuple(point) for point in corners)
        return None

    def _canvas_points(self):
        corners = self._raw_canvas_points()
        if corners is None:
            return None
        try:
            return offset_quad(corners, self.state.get("corner_offsets", {}))
        except ValueError:
            return None

    def _avoid_areas(self):
        """Screen areas the progress text must not cover (they are read)."""
        areas = []
        corners = self._canvas_points()
        if corners:
            areas.append((min(p[0] for p in corners), min(p[1] for p in corners),
                          max(p[0] for p in corners), max(p[1] for p in corners)))
        for point in self.state["rgb_fields"]:
            if point:
                areas.append((point[0] - 60, point[1] - 18, point[0] + 60, point[1] + 18))
        if self.state.get("rgb_swatch"):
            x, y = self.state["rgb_swatch"]
            areas.append((x - 36, y - 36, x + 36, y + 36))
        return areas

    def _busy(self):
        return self.running_event.is_set() or (self.worker is not None
                                               and self.worker.is_alive())

    def _status(self, text, *, progress=False, only_if_changed=False, error=False,
                warning=False):
        self.status_var.set(text)
        if not hasattr(self, "overlay"):
            return
        self.overlay_progress = progress
        if progress:
            done = self.state["next_index"]
            running = self.running_event.is_set()
            if running and self.shown_done is not None:
                done = max(done, self.shown_done)
            total = self.state["columns"] * self.state["rows"]
            eta = self._eta_text(done, total)
            keys = "F6 pause  ·  F7 stop" if running else "F6 start (in Roblox)"
            text = (f"● {100 * done / max(1, total):.1f}%  ·  {done:,} / {total:,}"
                    f"{'  ·  ' + eta if eta else ''}\n"
                    f"{text}  |  {keys}")
        if only_if_changed and text == self.overlay.last_message:
            return
        self.overlay.show(text, color=ERROR_COLOR if error else WARN_COLOR if warning
                          else OK_COLOR,
                          target_window=self.target_window or self.capture_window,
                          avoid=self._avoid_areas())

    def _eta_text(self, done, total):
        """The worker's latest estimate counted down, or '' when there is nothing to show."""
        if not self.running_event.is_set() or done >= total:
            return ""
        now = time.monotonic()
        if self.eta is not None:
            seconds, estimated_at = self.eta
            # Never "0:00" while work remains: the next colour brings a fresh estimate.
            return f"~{_duration(max(1.0, seconds - (now - estimated_at)))} left"
        if self.rate_anchor is not None:
            # Until the first colour is done (one-colour pictures, a big
            # background) the pace of its cells is all there is.
            started, start_done = self.rate_anchor
            if now - started >= ETA_FALLBACK_SECONDS and done > start_done:
                return f"~{_duration((total - done) * (now - started) / (done - start_done))} left"
        return "time left: estimating…"

    def _report_error(self, exc_type, value, traceback):
        logger.error("Unexpected error in the window", exc_info=(exc_type, value, traceback))
        self._status(f"Unexpected error: {value}{self._log_hint()}", error=True)

    def _log_hint(self):
        return (" (details in the log file)" if self.state["log_enabled"]
                else " (tick “Save log file” for details)")

    def _toggle_log(self):
        self.state["log_enabled"] = bool(self.log_var.get())
        set_file_logging(self.state_path.parent, self.state["log_enabled"])
        self._save()
        self._status("Log file is on — it is written to the data folder"
                     if self.state["log_enabled"] else "Log file is off")

    def open_data_folder(self):
        folder = self.state_path.parent
        folder.mkdir(parents=True, exist_ok=True)
        if hasattr(os, "startfile"):
            os.startfile(folder)  # Windows: opens it in Explorer
        else:
            self._status(f"Data folder: {folder}")

    def test_swatch(self):
        """Read the colour preview once so the user can check the point."""
        point = self.state.get("rgb_swatch")
        if not point:
            self._status("Set the color preview point first (Set or F5)", error=True)
            return
        try:
            red, green, blue = screen_pixel(point[0], point[1])
        except Exception as exc:
            self._status(f"Cannot read the screen: {exc}", error=True)
            return
        self._status(f"The color preview reads RGB {red}, {green}, {blue}. Type a known color "
                     "in the game (e.g. 255, 0, 0) and read it again to check the point.")

    # ------------------------------------------------------- corner correction

    def _window_covers(self, corners):
        """Does this window sit over the canvas (it would be read as canvas)?"""
        if self.root.state() != "normal":
            return False
        margin = 60
        left, right = min(p[0] for p in corners) - margin, max(p[0] for p in corners) + margin
        top, bottom = min(p[1] for p in corners) - margin, max(p[1] for p in corners) + margin
        x, y = self.root.winfo_rootx(), self.root.winfo_rooty()
        return (x < right and x + self.root.winfo_width() > left
                and y < bottom and y + self.root.winfo_height() > top)

    def auto_correct_corners(self):
        """Move the four set corners onto the canvas edges next to them."""
        if self._busy():
            self._status("Corners cannot be corrected while painting", progress=True)
            return
        corners = self._canvas_points()
        if not corners:
            self._status("Set the four canvas corners first (F5)", error=True)
            return
        grid_was_shown = self.grid_overlay.visible
        if grid_was_shown:
            self.grid_overlay.hide()  # its dots would be read as canvas
        covered = self._window_covers(corners)
        if covered:
            self.root.withdraw()
            self.root.update()
            time.sleep(.2)
        fix, problem = None, ""
        try:
            fix = refine_corners(corners, self.grab_screen)
        except CornerError as exc:
            problem = str(exc)
        except Exception as exc:
            problem = f"Cannot read the screen: {exc}"
        finally:
            if covered:
                self.root.deiconify()
        if fix is None:
            logger.warning("Corner correction refused: %s", problem)
            self._status(problem, error=True)
        else:
            self.corners_before = ({name: self.state[name] for name in CORNERS},
                                   copy.deepcopy(self.state["corner_offsets"]))
            for name, point in zip(CORNERS, fix.corners):
                self.state[name] = list(point)
            self.state["corner_offsets"] = {name: [0, 0] for name in CORNERS}
            logger.info("Corners corrected from %s to %s (moved %s, readings agreeing %s)",
                        corners, fix.corners, fix.moved, fix.agreeing)
            self._save()
            self._refresh_all()
            moves = " · ".join(f"{POINT_NAMES[name]} {dx:+d}, {dy:+d}"
                               for name, (dx, dy) in zip(CORNERS, fix.moved))
            self._status(f"Corners moved onto the canvas edges (px): {moves}. "
                         "F8 shows the grid; Undo correction restores the old corners.")
        if grid_was_shown:
            self._show_grid(self._canvas_points() or corners)

    def undo_corner_correction(self):
        if self._busy():
            return
        if self.corners_before is None:
            self._status("There is no corner correction to undo")
            return
        corners, offsets = self.corners_before
        self.corners_before = None
        self.state.update(corners)
        self.state["corner_offsets"] = offsets
        self._save()
        self._refresh_all()
        self._refresh_grid_preview()
        self._status("The corners are back where you set them")

    # ------------------------------------------------------------ grid preview

    def toggle_grid_preview(self):
        """Show or hide the click-through preview of every click target."""
        if self.grid_overlay.visible:
            self.grid_overlay.hide()
            self._status("Grid preview hidden")
            return
        if self._busy():
            # The colour checks read the screen; the dots would cover the canvas.
            self._status("The grid preview is off while painting", progress=True)
            return
        corners = self._canvas_points()
        if not corners:
            self._status("Grid preview: set the four canvas corners first (F5)", error=True)
            return
        if not self._show_grid(corners):
            return
        columns, rows = self.state["columns"], self.state["rows"]
        self._status(f"Grid preview: {columns} × {rows} ({columns * rows:,} cells) · "
                     "F8 hides it")

    def _show_grid(self, corners):
        prepared = self._prepared()
        try:
            self.grid_overlay.show(tuple(tuple(point) for point in corners),
                                   self.state["columns"], self.state["rows"],
                                   image=prepared[0] if prepared else None,
                                   background=tuple(self.state["transparent_background"]),
                                   skip=self._skip_cells())
        except Exception as exc:
            self.grid_overlay.hide()
            self._status(f"Grid preview: {exc}", error=True)
            return False
        return True

    def _refresh_grid_preview(self):
        if not self.grid_overlay.visible:
            return
        corners = self._canvas_points()
        if not corners:
            self.grid_overlay.hide()
            return
        self._show_grid(corners)

    # ------------------------------------------------------------- calibration

    def arm_calibration(self, point=None):
        if self._busy():
            return
        self.capture_window = None
        if point is None:
            # Missing points, or all of them when the calibration is complete.
            self.calibration.arm(points=self._missing_points() or None)
        else:
            self.calibration.arm(point)
        self._show_calibration_prompt()

    def _show_calibration_prompt(self):
        pending = self.calibration.pending
        self.overlay.place(self.capture_window, self._avoid_areas())
        if pending:
            label = point_label(pending)
            self.instruction_var.set(f"In Roblox, point at the {label} and press F5. "
                                     "F7 cancels.")
            self._status(f"CALIBRATE\nPoint at the {label} and press F5.\nF7 cancels.")
        else:
            self._refresh_hint()
            self._status("CALIBRATION COMPLETE\nPress F6 in Roblox to paint · "
                         "F8 previews the grid.")

    def _capture_hotkey(self, event):
        if self._busy():
            return
        hwnd, title = event["foreground"]
        if not self.calibration.pending:
            missing = self._missing_points()
            if not missing:
                self._status("Calibration is complete — use Set to redo one point "
                             "or Recalibrate all points")
                return
            self.calibration.arm(points=missing)
        # F5 records the global cursor position whatever window has focus.
        self.capture_window = self.capture_window or hwnd
        key, point = self.calibration.capture(event["point"])
        self._set_point(key, point)
        self.state["window_bounds"] = self._roblox_bounds(hwnd, title)
        logger.info("Calibrated %s at %s", key, point)
        self._save()
        self.point_vars[key].set(self._point_label(point))
        self.calibrate_button.configure(
            text="Calibrate missing points — F5" if self._missing_points()
            else "Recalibrate all points")
        self._show_calibration_prompt()
        self._refresh_grid_preview()

    @staticmethod
    def _roblox_bounds(hwnd, title):
        """The Roblox client area, or None when another window had focus."""
        if "roblox" not in (title or "").lower():
            return None
        try:
            return [int(value) for value in client_screen_bounds(hwnd)]
        except Exception:
            return None

    def _follow_window(self, bounds):
        """Keep the calibration on the canvas when the Roblox window moved.

        Returns a note when the points were shifted; raises when the window
        changed size (the canvas then moves inside it: calibrate again).
        """
        saved = self.state.get("window_bounds")
        if saved is None:
            self.state["window_bounds"] = list(bounds)
            return None
        if list(saved) == list(bounds):
            return None
        old_size = (saved[2] - saved[0], saved[3] - saved[1])
        new_size = (bounds[2] - bounds[0], bounds[3] - bounds[1])
        if old_size != new_size:
            raise ValueError(
                f"The Roblox window changed size since calibration ({old_size[0]} × "
                f"{old_size[1]} → {new_size[0]} × {new_size[1]}). Restore its size or "
                "calibrate again (Recalibrate all points).")
        dx, dy = bounds[0] - saved[0], bounds[1] - saved[1]
        for name in CORNERS:
            if self.state[name]:
                self.state[name] = [self.state[name][0] + dx, self.state[name][1] + dy]
        self.state["rgb_fields"] = [None if point is None else [point[0] + dx, point[1] + dy]
                                    for point in self.state["rgb_fields"]]
        if self.state.get("rgb_swatch"):
            x, y = self.state["rgb_swatch"]
            self.state["rgb_swatch"] = [x + dx, y + dy]
        self.state["window_bounds"] = list(bounds)
        logger.info("Roblox window moved by %+d, %+d px: calibration shifted", dx, dy)
        self._save()
        self._refresh_all()
        return f"The Roblox window moved: calibration shifted by {dx:+d}, {dy:+d} px"

    def _offsets_changed(self, restore=False):
        if self._updating or self._busy():
            return
        try:
            offsets = {corner: [int(variable.get()) for variable in variables]
                       for corner, variables in self.corner_offset_vars.items()}
            if any(not -500 <= value <= 500 for pair in offsets.values() for value in pair):
                raise ValueError
            corners = self._raw_canvas_points()
            if corners is not None:
                offset_quad(corners, offsets)
        except (TypeError, ValueError):
            if restore:  # leaving the field: put the saved value back
                self._refresh_all()
                self._status("Corner offsets must be whole numbers from −500 to 500 px", error=True)
            return
        if offsets == self.state["corner_offsets"]:
            return
        self.state["corner_offsets"] = offsets
        self._save()
        self._refresh_grid_preview()

    # ------------------------------------------------------------------ image

    def _reset_progress(self):
        self.state.update(next_index=0, status="idle", restart_from_beginning=False)
        self.cancel_requested = False
        self.stop_event.clear()

    def _set_image(self, path, width, height):
        """Use ``path``: one block per image pixel, so the grid is the image size."""
        self.state.update(image_path=str(path), columns=width, rows=height)
        self._reset_progress()
        self._source_size_cache = (str(path), (width, height))
        self._save()
        self._refresh_all()
        self._refresh_grid_preview()
        logger.info("Image %s on a %s x %s grid", path, width, height)
        self._status(f"Image loaded: {Path(path).name}", progress=True)

    def load_image(self):
        if self._busy():
            return
        path = filedialog.askopenfilename(
            parent=self.root, title="Choose image",
            filetypes=[("Images", "*.png *.jpg *.jpeg *.bmp *.gif *.webp *.tif *.tiff"),
                       ("All files", "*.*")])
        if not path:
            return
        try:
            from PIL import Image
            with Image.open(path) as image:
                width, height = image.size
            if width < 1 or height < 1:
                raise ValueError("The image has no pixels.")
            if max(width, height) > MAX_GRID:
                raise ValueError(
                    f"The image is {width} × {height} px. One pixel is one block, so "
                    f"it must be at most {MAX_GRID} px on a side: resize it to your "
                    "canvas size in blocks first.")
        except Exception as exc:
            messagebox.showerror("Cannot open the image", str(exc), parent=self.root)
            return
        self._set_image(path, width, height)

    def _commit_merge(self):
        if self._updating:
            return
        if self._busy():
            self._refresh_all()
            return
        try:
            strength = int(self.strength_var.get())
            if not 1 <= strength <= MERGE_STRENGTH_MAX:
                raise ValueError
        except (TypeError, ValueError):
            self._refresh_all()
            self._status(f"Merge strength: a whole number from 1 to {MERGE_STRENGTH_MAX}", error=True)
            return
        merge = bool(self.merge_var.get())
        if (merge, strength) == (self.state["merge_colors"], self.state["merge_strength"]):
            return
        self.state.update(merge_colors=merge, merge_strength=strength)
        self._reset_progress()
        self._save()
        self._refresh_all()
        self._refresh_grid_preview()
        prepared = self._prepared()
        if prepared and merge:
            self._status(f"Merging similar colors: {prepared[1]:,} → {prepared[2]:,} colors "
                         f"(strength {strength}). Higher is faster, lower is more faithful.")
        else:
            self._status("Every color of the image is painted" if not merge
                         else f"Merge strength {strength}")

    def _commit_skip(self):
        if self._updating:
            return
        if self._busy():
            self._refresh_all()
            return
        try:
            percent = int(self.skip_percent_var.get())
            if not 1 <= percent <= 100:
                raise ValueError
        except (TypeError, ValueError):
            self._refresh_all()
            self._status("Transparency: a whole number from 1 to 100 %", error=True)
            return
        skip = bool(self.skip_var.get())
        if (skip, percent) == (self.state["skip_transparent"],
                               self.state["skip_transparent_percent"]):
            return
        self.state.update(skip_transparent=skip, skip_transparent_percent=percent)
        self._reset_progress()
        self._save()
        self._refresh_all()
        self._refresh_grid_preview()
        # One short line: a longer message would make the window taller.
        self._status(f"Skipping pixels ≥{percent}% transparent ({len(self._skip_cells()):,} cells)"
                     if skip else "Transparent pixels are painted with the fill color")

    def _choose_background(self):
        if self._busy():
            return
        initial = "#{:02x}{:02x}{:02x}".format(*self.state["transparent_background"])
        _rgb, hex_color = colorchooser.askcolor(color=initial, parent=self.root,
                                                title="Color for transparent areas")
        if not hex_color:
            return
        color = [int(hex_color[index:index + 2], 16) for index in (1, 3, 5)]
        if color == self.state["transparent_background"]:
            return
        # Progress stays: the scan at the next start finds the cells to redo.
        self.state["transparent_background"] = color
        self._save()
        self._refresh_all()
        self._refresh_grid_preview()

    def relearn_pace(self):
        if self._busy():
            return
        self.state["learned_pace"] = None
        self._save()
        self.pace_var.set(self._pace_label())
        self._status("The next run learns the speed again")

    # --------------------------------------------------------------- painting

    def toggle_paint(self, foreground=None):
        if self.pending_start is not None:
            self._cancel_pending_start()
            self._status("Start cancelled — press F6 to start", progress=True)
            return
        if self._busy():
            self.stop_event.set()
            self.cancel_requested = False
            self._status("Pausing after the current stroke…", progress=True)
            return
        if self.closing:
            return
        self.cancel_requested = False
        hwnd, title = foreground or foreground_window()
        if "roblox" not in title.lower():
            self._status("Switch to Roblox and press F6 there to start", error=True)
            return
        try:
            missing = self._missing_points()
            if missing:
                raise ValueError("Calibrate first (1) — missing: " + ", ".join(
                    POINT_NAMES[key] for key in missing) + ". Press F5 in Roblox.")
            if not self.state.get("image_path"):
                raise ValueError("Select an image first (2)")
            bounds = [int(value) for value in client_screen_bounds(hwnd)]
            moved = self._follow_window(bounds)
            prepared = self._prepared()
            if prepared is None:
                raise ValueError("Cannot open the image "
                                 f"{Path(self.state['image_path']).name}")
            image = prepared[0].copy()
            skip = self._skip_cells()
            validate_calibration(self.state, image.size, screen_bounds=bounds)
            if self.state["next_index"] >= self.state["columns"] * self.state["rows"]:
                self.state["next_index"] = 0
            backend = self.backend or DesktopBackend.for_window(hwnd, self.stop_event)
        except Exception as exc:
            logger.info("Not starting: %s", exc)
            self._status(str(exc), error=True)
            return
        warning = self._cell_shape_warning()
        if warning and self.warn_delay_ms > 0:
            # Yellow note, then painting starts anyway; F6 in the meantime cancels.
            self._status(warning, warning=True)
            self.pending_start = self.root.after(
                self.warn_delay_ms,
                lambda: self._begin_paint(hwnd, image, skip, backend, moved))
            return
        self._begin_paint(hwnd, image, skip, backend, moved)

    def _cancel_pending_start(self):
        if self.pending_start is not None:
            self.root.after_cancel(self.pending_start)
            self.pending_start = None

    def _cell_shape_warning(self):
        columns, rows = self.state["columns"], self.state["rows"]
        corners = offset_quad(tuple(tuple(self.state[name]) for name in (
            "top_left", "top_right", "bottom_right", "bottom_left")),
            self.state.get("corner_offsets", {}))
        width, height = cell_shape(corners, columns, rows)
        if abs(width - height) <= CELL_SHAPE_TOLERANCE * max(width, height):
            return ""
        suggested = round(rows * height / width)
        logger.warning("Cells are %.2f x %.2f px (not square): the canvas may have "
                       "%s rows, the image has %s", width, height, suggested, rows)
        return f"Cells not square: canvas may need {suggested} rows. Starting…"

    def _begin_paint(self, hwnd, image, skip, backend, moved):
        self.pending_start = None
        if self.closing:
            return
        self.calibration.cancel()
        # The colour checks read the screen: nothing may cover the canvas.
        self.grid_overlay.hide()
        self.stop_event.clear()
        self.running_event.set()
        self.warnings = []
        self.target_window = hwnd
        self.run_started = time.monotonic()
        self.eta = None
        self.rate_anchor = None
        self.shown_done = None
        self.overlay.place(hwnd, self._avoid_areas())
        self.state["status"] = "running"
        self._save()
        self._set_running_ui(True)
        self._status(moved or "Painting", progress=True)
        snapshot = copy.deepcopy(self.state)
        self.worker = threading.Thread(target=self._paint_worker,
                                       args=(snapshot, image, backend, skip),
                                       daemon=False, name="painter")
        self.worker.start()

    def _set_running_ui(self, running):
        for widget in self.config_widgets:
            widget.configure(state="disabled" if running else "normal")
        self._sync_strength(running)
        self.toggle_button.configure(text="Pause — F6" if running else "Start / Resume — F6")
        self._refresh_hint()

    def _paint_worker(self, snapshot, image, backend, skip=frozenset()):
        try:
            with exact_pointer_motion():
                run_paint(snapshot, image, backend, self.stop_event, self.events,
                          self.state_path, skip=skip)
        except Exception as exc:
            # Setup can fail before run_paint reaches its own handler: mark the
            # snapshot so worker_done never leaves the state "running".
            logger.exception("Painting stopped by an error")
            snapshot["status"] = "error"
            self.events.put({"type": "error", "index": snapshot["next_index"],
                             "message": str(exc)})
        finally:
            self.events.put({"type": "worker_done", "index": snapshot["next_index"],
                             "status": snapshot["status"],
                             "learned_pace": snapshot.get("learned_pace"),
                             "color_probe": snapshot.get("color_probe"),
                             "restart_from_beginning": snapshot.get("restart_from_beginning")})

    def _save(self):
        try:
            save_state(self.state_path, self.state)
            return True
        except (OSError, ValueError) as exc:
            logger.error("Cannot save the state: %s", exc)
            self.status_var.set(f"Cannot save the state: {exc}")
            return False

    # ----------------------------------------------------------------- events

    def _handle_event(self, event):
        kind = event.get("type")
        if kind == "hotkey":
            self._handle_hotkey(event)
            return
        if kind == "progress":
            self.shown_done = event.get("shown")
            if self.rate_anchor is None and self.shown_done is not None:
                self.rate_anchor = (time.monotonic(), self.shown_done)
            self._status("Painting", progress=True)
            return
        if kind == "eta":
            seconds = event.get("seconds")
            self.eta = None if seconds is None else (float(seconds), time.monotonic())
            self._status(self.status_var.get(), progress=True)
            return
        if "index" in event and kind != "worker_done":
            self.state["next_index"] = event["index"] + (1 if kind == "painted" else 0)
        if kind == "painted" and self.rate_anchor is None:
            # Cells that were already right before the first stroke are not pace.
            self.rate_anchor = (time.monotonic(), self.state["next_index"])
        if kind in {"painted", "paint_start"}:
            self._status("Painting", progress=True)
        elif kind == "warning":
            self.warnings.append(event.get("message", ""))
            self._status(f"Warning: {event.get('message', '')}", progress=True, error=True)
        elif kind == "color_probe_start":
            self._status(f"Measuring colors: 0 / {event.get('total', 0):,}…", progress=True)
        elif kind == "color_probe_progress":
            self._status(f"Measuring colors: {event.get('done', 0) + 1:,} / "
                         f"{event.get('total', 0):,}", progress=True)
        elif kind == "color_probe_done":
            self._status(f"Measured {event.get('measured', 0):,} of "
                         f"{event.get('total', 0):,} colors", progress=True)
        elif kind == "color_audit_start":
            self._status(f"Checking color {tuple(event.get('color', ()))}…", progress=True)
        elif kind == "color_audit_progress":
            checked, total = event.get("checked", 0), max(1, event.get("total", 1))
            self._status(f"Checking color {tuple(event.get('color', ()))}: "
                         f"{100 * checked / total:.0f}%", progress=True)
        elif kind == "color_audit_fix":
            self._status(f"Repairing {event.get('flagged', 0):,} cells of color "
                         f"{tuple(event.get('color', ()))} (round {event.get('round', 1)})…",
                         progress=True)
        elif kind == "color_audit_done":
            remaining = event.get("remaining", 0)
            result = "all cells right" if not remaining else f"{remaining} cells still wrong"
            self._status(f"Color {tuple(event.get('color', ()))}: {result}", progress=True)
        elif kind == "audit_start":
            self._status(f"Final check: 0 / {event.get('total', 0):,} cells…", progress=True)
        elif kind == "audit_progress":
            checked, total = event.get("checked", 0), max(1, event.get("total", 1))
            self._status(f"Final check: {checked:,} / {total:,} cells "
                         f"({100 * checked / total:.0f}%)…", progress=True)
        elif kind == "audit_fix":
            self._status(f"Final check: repairing {event.get('flagged', 0):,} cells…",
                         progress=True)
        elif kind == "audit_done":
            text = f"Final check: {event.get('checked', 0):,} cells"
            if event.get("fixed"):
                text += f" · repaired {event['fixed']:,}"
            if event.get("remaining"):
                text += f" · {event['remaining']:,} still wrong"
            self._status(text, progress=True)
        elif kind == "finished":
            self.state["status"] = "finished"
            parts = ["Finished"]
            if self.run_started is not None:
                parts[0] += f" in {_duration(time.monotonic() - self.run_started)}"
            audit = event.get("audit") or {}
            if audit.get("fixed"):
                parts.append(f"repaired {audit['fixed']:,} in the final check")
            remaining = len(audit.get("remaining") or ())
            parts.append(f"{remaining} cells look wrong — see paint_check.json (Open data folder)"
                         if remaining else "every cell checked")
            if event.get("warnings"):
                parts.append(f"warnings: {len(event['warnings'])}")
            timing = event.get("timing") or {}
            if timing.get("paint"):
                checks = timing.get("audit", 0) + timing.get("final", 0)
                parts.append(f"painting {timing['paint']:.0f} s, RGB {timing.get('rgb', 0):.0f} s, "
                             f"checks {checks:.0f} s")
            logger.info("Run finished: %s", " · ".join(parts))
            self._status(" · ".join(parts), progress=True)
        elif kind == "stopped":
            if self.cancel_requested:
                self.state.update(next_index=0, status="idle", restart_from_beginning=True)
                self._save()
                self._status("Stopped — the next start begins from the beginning",
                             progress=True)
            else:
                self.state["status"] = "paused"
                message = event.get("message", "Paused")
                self._status(message, progress=True, error=message != "Paused")
        elif kind in {"error", "control_error"}:
            self.state["status"] = "error"
            self._status(f"Error: {event['message']}{self._log_hint()}",
                         progress=bool(self.state["image_path"]), error=True)
        elif kind == "worker_done":
            self._worker_done(event)

    def _handle_hotkey(self, event):
        key = event["key"]
        if key == "f5":
            self._capture_hotkey(event)
        elif key == "f6":
            if event.get("action") == "pause":
                self.stop_event.set()
                if self._busy():
                    self._status("Pausing after the current stroke…", progress=True)
            else:
                self.toggle_paint(event["foreground"])
        elif key == "f8":
            self.toggle_grid_preview()
        elif key == "f7":
            self._cancel_pending_start()
            self.cancel_requested = self._busy()
            self.stop_event.set()
            self.calibration.cancel()
            self.grid_overlay.hide()
            self.state["restart_from_beginning"] = True
            if not self.cancel_requested:
                self.state.update(next_index=0, status="idle")
                self._save()
            self._refresh_hint()
            self._status("Stopping — the next start begins from the beginning…"
                         if self._busy() else
                         "Stopped — the next start begins from the beginning",
                         progress=bool(self.state["image_path"]))

    def _worker_done(self, event):
        if self.worker is not None:
            # worker_done is the thread's last action; let it end so _busy()
            # is accurate from here on.
            self.worker.join(timeout=1)
        if self.cancel_requested:
            self.state.update(next_index=0, status="idle", restart_from_beginning=True)
            self.cancel_requested = False
        else:
            self.state["status"] = event["status"]
            if event.get("restart_from_beginning") is not None:
                self.state["restart_from_beginning"] = bool(event["restart_from_beginning"])
        # What the run learned lives in the worker's copy of the state.
        if event.get("learned_pace"):
            self.state["learned_pace"] = event["learned_pace"]
        if event.get("color_probe") is not None:
            self.state["color_probe"] = event["color_probe"]
        self.pace_var.set(self._pace_label())
        # Also covers setup errors that happen before run_paint saves.
        self._save()
        self.running_event.clear()
        self._set_running_ui(False)
        # The last message was shown while the run was still marked running:
        # show it again with the idle keys ("F6 start", not "F6 pause").
        if not self.closing:
            self._status(self.status_var.get(), progress=bool(self.state.get("image_path")))

    def _poll_events(self):
        try:
            # Bounded drain: even a burst never blocks Tk rendering.
            for _ in range(200):
                self._handle_event(self.events.get_nowait())
        except queue.Empty:
            pass
        self._refresh_progress()
        if self.closing and not self._busy():
            self._finish_close()
        else:
            self.poll_job = self.root.after(40, self._poll_events)

    def _refresh_progress(self):
        """Redraw the progress line a few times a second while a run is going.

        Between worker events (typing a colour, checks) the countdown would
        otherwise stand still.
        """
        now = time.monotonic()
        if (not self.overlay_progress or not self.running_event.is_set()
                or now - self.overlay_refreshed < OVERLAY_REFRESH_SECONDS):
            return
        self.overlay_refreshed = now
        self._status(self.status_var.get(), progress=True, only_if_changed=True)

    def close(self):
        if self.closing:
            return
        self.closing = True
        self._cancel_pending_start()
        self.calibration.cancel()
        self.stop_event.set()
        if self.hotkeys:
            self.hotkeys.close()
        self._status("Closing — releasing the mouse button…")
        if not self._busy():
            self._finish_close()

    def _finish_close(self):
        if self.poll_job:
            self.root.after_cancel(self.poll_job)
            self.poll_job = None
        if self.state["status"] == "running":
            self.state["status"] = "paused"
        self._save()
        self.grid_overlay.close()
        self.overlay.close()
        self.root.destroy()


def app_dir() -> Path:
    """The folder of the .exe, or of the package (where older versions kept state/)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def data_dir() -> Path:
    """One folder for the saved state and, when switched on, the log:
    %APPDATA%\\BABFT Image Painter (BABFT_PAINTER_DATA overrides it)."""
    override = os.environ.get("BABFT_PAINTER_DATA")
    if override:
        return Path(override)
    appdata = os.environ.get("APPDATA")
    return (Path(appdata) if appdata else Path.home()) / "BABFT Image Painter"


def migrate_old_state(data: Path) -> None:
    """Older versions kept state/ next to the program: copy it over once."""
    new = data / "movement_state.json"
    old = app_dir() / "state" / "movement_state.json"
    if not new.exists() and old.is_file():
        try:
            data.mkdir(parents=True, exist_ok=True)
            shutil.copy2(old, new)
        except OSError:
            pass


def main():
    data = data_dir()
    setup_logging()
    enable_dpi_awareness()
    migrate_old_state(data)
    root = tk.Tk()
    try:
        PainterApp(root, data / "movement_state.json")
    except Exception:
        logger.exception("The window could not start")
        raise
    logger.info("BABFT Image Painter %s starting (data folder %s)", __version__, data)
    root.mainloop()


if __name__ == "__main__":
    main()
