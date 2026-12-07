from __future__ import annotations

import json
import math
import queue
import threading
import time
from pathlib import Path
from typing import Callable

from .audit import OK, UNPAINTED, audit, classify
from .checkpoint import save_state
from .geometry import map_pixel_center, offset_quad, preview_layout
from .image_data import image_pixels, rgb_pixel
from .logging_config import get_logger
from .strokes import plan_raster_strokes, trim_strokes

logger = get_logger("painting")

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_MOVE_NOCOALESCE = 0x2000

# --- Game timing -------------------------------------------------------------
# One Roblox frame at 60 FPS. Used where the game must see two separate input
# steps (the two clicks that activate a TextBox, typing, Enter) until the run
# has learned a shorter wait (PaintPace.rgb_frame).
RGB_FRAME_MS = 17
# Shortest gap between RGB field actions and the hold of their clicks.
RGB_INPUT_DELAY_MS = 1
# How long a click on an RGB field may take to land exactly on the field.
RGB_ARRIVAL_TIMEOUT_MS = 50
# Tries to get one colour into the RGB fields before the run pauses (~5% of
# entries fail at random; a closed colour panel fails every time).
RGB_RETRY_BACKOFF_FROM = 5  # attempts after this one wait a little longer each time
RGB_RETRY_WAIT_MAX_MS = 1000
# Backspaces sent before typing an RGB value (fields hold at most "255").
RGB_FIELD_CLEAR_KEYS = 4
BASELINE_SCAN_ATTEMPTS = 5
LOCAL_WIGGLE_PX = 1
# Repairs and single cells without a nudge hold the button two 60 FPS frames.
DRAG_MIN_CELL_DURATION_MS = 2 * (1000 / 60)
# Hold at the end of a drag (the game reads the cursor once per frame).
# Roblox takes input on its own ~60 Hz step whatever the render FPS: a click
# shorter than one step is dropped or picked up a frame late, and then the
# next stroke's press lands at the wrong place. Measured: a 15.33 ms click
# left 2% of the stroke starts missed, 12 ms left 11% and 6 ms a fifth,
# while the single cells themselves missed 1% at every one of them.
GAME_STEP_MS = 1000 / 60
GAME_FRAME_MS = 1000 / 120
DRAG_MIN_END_HOLD_MS = 1.5 * GAME_FRAME_MS
# A press shorter than ~2 frames at 60 FPS makes the game drop the NEXT
# press (whole strokes lost: 0% after 33 ms clicks, 4.7% after 21 ms, 31-50%
# after 16 ms). Single-cell clicks start with this hold after the 1 px nudge.
SINGLE_PRESS_HOLD_MS = 2 * (1000 / 60) - 4

# --- Learned timings (see Knob / PaintPace) ----------------------------------
# A run that starts from saved values tries a fine step faster after this many
# clean colours. Each probe that survives its whole wait doubles the next step
# (up to 2**KNOB_MAX_BOOST fine steps) and halves the next wait (down to
# KNOB_MIN_WAIT colours), so a higher FPS is found within a few colours.
KNOB_SETTLED_PROBE_EVERY = 6
KNOB_MAX_BOOST = 3
KNOB_MIN_WAIT = 2
# Clean colours at one value before a failure there counts as a lag.
KNOB_LAG_PROOF = 3
# Failures in a row (nothing clean in between) that still count as one lag.
KNOB_LAG_FAILS = 3
# Drag speed (ms/px). The game samples the cursor about once per frame: safe
# speeds were ~2.8 at 60 FPS, ~2 at 144 FPS and ~0.9 at 240 FPS. A first run
# starts at a speed that works at 60 FPS and speeds up from there.
PACE_START_INTERVAL_MS = 3.0
PACE_MIN_INTERVAL_MS = 0.5
PACE_MAX_INTERVAL_MS = 6.0
# Misses from speed are scattered. This many in a row along one drag means the
# game stopped taking it (a hitch, or another window took focus for a moment):
# repaired, but not held against the speed. A live run lost its last 1,518 cells
# that way and the old count slowed every later run from 1.8 to 2.5 ms/px.
PACE_DROPPED_STREAK = 16
# Time left: starting a stroke (press, travel to it) costs about half a
# dragged cell. Three live 91-colour runs: mean error 11% -> 6% (0.5-0.75
# all did about as well; 0 is the old cells-only count).
ETA_STROKE_WEIGHT = 0.5
# Stay on a run's first cell (ms) before dragging on.
PACE_START_HOLD_MS = 6.0
PACE_MAX_HOLD_MS = 40.0
# Single-click hold (ms): too short and the game drops the next press.
PRESS_MIN_HOLD_MS = GAME_STEP_MS
PRESS_MAX_HOLD_MS = 60.0
# Cells a value is judged on before its cost is compared with the last one.
# The drag has thousands of cells a run, the two holds hundreds.
PACE_TRADE_DRAG_CELLS = 400
PACE_TRADE_JUMP_CELLS = 100
PACE_TRADE_MIN_CELLS = 50
# A colour with more cells than this is painted in chunks of that many (one
# measured sample each): the pace is judged after every chunk instead of once
# per colour, so a one-colour picture speeds up while it is painted. Chunks
# double while the pace stays put, up to this many samples.
PACE_CHUNK_MAX_SAMPLES = 8
# A rate this bad is not worth measuring out: back off at once.
PACE_RUIN_MISSES = 8
PACE_RUIN_RATE = 0.1
# RGB TextBox frame wait (ms), learned from swatch readbacks.
RGB_FRAME_MIN_MS = 4.0
RGB_FRAME_MAX_MS = 34.0
RGB_FRAME_WINDOW = 10
RGB_FRAME_FAILURES = 3

# --- Planning ----------------------------------------------------------------
# Strokes of one colour are joined through at most this many cells that a
# later colour paints over anyway (a jump costs more than ~2 dragged cells).
BRIDGE_MAX_CELLS = 2
RASTER_PREPAINT_SKIP_THRESHOLD = 3

# --- Colour checks -----------------------------------------------------------
# Canvas cells: largest per-channel difference from a colour's measured look.
COLOR_TOLERANCE = 12
# The in-game colour preview can show a channel 1-2 off the typed value; a
# typing mistake (missing or extra digit) is far larger.
SWATCH_TOLERANCE = 2
# Frames (at 60 FPS) to wait for the swatch to redraw before a read counts as
# wrong. It is read again every SWATCH_POLL_MS meanwhile: a fast game shows
# the new colour after a few ms, a 60 FPS game within the same time as before.
SWATCH_REDRAW_FRAMES = 3
SWATCH_POLL_MS = 4
SWATCH_REDRAW_POLLS = -(-SWATCH_REDRAW_FRAMES * RGB_FRAME_MS // SWATCH_POLL_MS)
SWATCH_PROBE_RADIUS = 2
# A preview read that matches only because the old value was already within
# tolerance proves nothing (the game may not have redrawn yet): it is read
# again after this many frames.
SWATCH_CONFIRM_FRAMES = 6
SWATCH_SAMPLE_RADIUS = 1
# Never move the pointer onto the colour preview: hovering darkens it and would
# corrupt the only reliable colour reading we have.
SWATCH_GUARD_PX = 20
# Color probe: a cell counts as changed when a channel moved more than this.
PROBE_CHANGE_THRESHOLD = 3
# Range of looks the game can give a typed RGB (tone mapping lifted channels
# by up to +39 and lowered them by up to 3 in the probe).
PROBE_LOOK_DROP = 8
# The game shows a typed RGB within about 40 per channel of it. A look further
# off means the brush was not that colour (a stuck 255 channel, say): it is
# never recorded, the colour is entered and probed again.
PROBE_LOOK_MAX_DELTA = 60
PROBE_LOOK_RETRIES = 2
# The top-left cell may fail to change a few times (a missed click) before the
# probe is given up for the run.
PROBE_MAX_MISSES = 3
# Keeping a cell that already looks right: a visible difference is about 6% of
# the brightness, so dark colours are matched tightly, bright ones up to the
# canvas tolerance.
SKIP_TOLERANCE_MIN = 3
SKIP_TOLERANCE_RATIO = 0.06
PROBE_LOOK_LIFT = 45
AUDIT_SETTLE_MS = 60
# Each colour check first reads after this short wait. A read that comes too
# early can only show a cell as not painted yet (never as done), so only the
# flagged cells wait the full AUDIT_SETTLE_MS and are read again. Where the
# early read is mostly too early (low FPS), the run goes back to the full wait.
AUDIT_EARLY_SETTLE_MS = 20
AUDIT_EARLY_STALE_MIN = 3
# One bounded screen grab can serve thousands of cells.
AUDIT_PROGRESS_EVERY = 4000
# Parking spot for backends that do not know the window (tests).
AUDIT_PARK_MARGIN_PX = 96
# Repair rounds in each colour's audit before its remaining cells are reported.
MAX_AUDIT_ROUNDS = 3
AUDIT_READ_RADIUS = 2
# Repairs glide this many pixels into the target cell with the button up
# (after a jump from farther away) instead of teleporting onto it.
REPAIR_APPROACH_PX = 12
# A cell that still shows its pre-paint pixel after this many repairs that
# changed nothing is left as a warning instead of being retried forever.
UNCHANGED_REPAIR_LIMIT = 2


class Knob:
    """One learned timing: lower is faster, a failure means too low.

    While ``learning`` (nothing saved yet) every clean colour steps down by
    ``coarse``. Once settled, it probes ``fine`` lower now and then; probes
    that keep working grow (see KNOB_MAX_BOOST). A failure right after a step
    down returns to the last value that worked, and the failing value +
    ``fine`` becomes a floor: the game's limit, not probed again this run.

    A failure at a value that already worked for KNOB_LAG_PROOF colours (or
    the saved value a run starts with) is a lag: the game slowed for a moment,
    it does not get faster mid-run. It goes ``up`` (40% when ``severe``, e.g.
    a freeze) without a floor, so later probes come back down. If the game
    really became slower, that step down fails and sets the floor.

    The limit is saved with the run. The next run may go one ``fine`` step
    below it; once a value below the saved limit works for KNOB_LAG_PROOF
    colours (the game got faster: higher FPS, other PC), the saved limit is
    dropped and the search continues at full pace.
    """

    def __init__(self, name, unit, value, low, high, coarse, fine, up, learning,
                 floor=None, max_boost=KNOB_MAX_BOOST):
        self.name, self.unit = name, unit
        self.max_boost = max_boost
        self.value = min(high, max(low, float(value)))
        self.low, self.high = low, high
        self.coarse, self.fine, self.up = coarse, fine, up
        self.learning = learning
        # The limit found in this run, and the one saved by the last run.
        self.run_floor = low
        self.saved_floor = None if floor is None else float(floor)
        self.soft_floor = low if floor is None else round(
            min(self.value, max(low, float(floor) - fine)), 2)
        # Clean colours at the current value; a saved value already worked.
        self.proven = 0 if learning else KNOB_LAG_PROOF
        self.backed_off = False  # the current value came from a failure, not a probe
        self.lag_return = None   # the value that worked before a lag
        self.returning = False   # just went back to it
        self.return_fails = 0
        self.fails_since_clean = 0
        self.good = None
        self.streak = 0
        self.boost = 0

    @property
    def floor(self):
        return max(self.run_floor, self.soft_floor)

    def value_to_save(self):
        """The value for the next run: the one from before a lag still going on."""
        if self.lag_return is not None and (self.backed_off or self.returning):
            return max(self.floor, self.lag_return)
        return self.value

    def limit_to_save(self):
        """The limit for the next run, or None."""
        limit = self.run_floor
        if self.soft_floor > self.low and self.saved_floor is not None:
            limit = max(limit, self.saved_floor)
        return limit if limit > self.low else None

    def _set(self, value, note=""):
        value = round(min(self.high, max(self.low, value)), 2)
        if value == self.value:
            return None
        change = f"{self.name} {self.value:g} -> {value:g} {self.unit}{note}"
        self.value = value
        self.proven = 0
        return change

    def clean(self, floor=None, probe_every=KNOB_SETTLED_PROBE_EVERY):
        """A colour (or entry) with no failure: maybe go faster."""
        self.good = self.value
        self.proven += 1
        self.fails_since_clean = 0
        if (self.soft_floor > self.low and self.saved_floor is not None
                and self.value < self.saved_floor and self.proven >= KNOB_LAG_PROOF):
            self.soft_floor = self.low   # faster than the saved limit: search on
        floor = max(self.floor, floor if floor is not None else self.low)
        if self.lag_return is not None and self.backed_off:
            # The lag is over: straight back to the value that worked before it.
            change = self._set(max(floor, self.lag_return), " (lag over)")
            self.backed_off, self.returning = False, change is not None
            if change is None:
                self.lag_return = None
            return change
        if self.returning:               # the value from before the lag works again
            self.returning, self.return_fails, self.lag_return = False, 0, None
        if self.learning:
            change = self._set(max(floor, self.value - self.coarse))
            if change:
                self.backed_off = False
            return change
        self.streak += 1
        # A caller that judges whole samples of cells passes probe_every=1:
        # one sample is already the evidence, so it need not wait for two.
        if self.streak < max(min(KNOB_MIN_WAIT, probe_every),
                             probe_every >> self.boost):
            return None
        self.streak = 0
        step = self.fine * 2 ** self.boost
        self.boost = min(self.max_boost, self.boost + 1)
        change = self._set(max(floor, self.value - step))
        if change:
            self.backed_off = False
        return change

    def hiccup(self):
        """A failure too small to act on: wait a full while before probing."""
        self.streak = 0
        self.boost = 0

    def failed(self, severe=False):
        """A confirmed failure: back off; a failed step down sets the floor.

        A lag (see the class) backs off and returns to the value that worked
        once a colour is clean again; if that return fails twice in a row, or
        a back-off fails again with nothing clean in between, the game really
        is slower now and the floor is set there.
        ``severe`` (many failures, e.g. saved 240 FPS values on a 60 FPS
        game, or a freeze) jumps 40% up at once instead of step by step."""
        self.hiccup()
        failing = self.value
        self.fails_since_clean += 1
        if self.returning:
            self.return_fails += 1
            lag = self.return_fails < 2
        else:
            # A lag passes: failures that keep coming with nothing clean in
            # between mean the game is slower now, so the limit is recorded
            # (without this the value climbed all run while the run still
            # saved the old one, and every later run paid the climb again).
            lag = ((self.proven >= KNOB_LAG_PROOF or self.backed_off)
                   and self.fails_since_clean < KNOB_LAG_FAILS)
        note = " (lag?)"
        if lag:
            if self.lag_return is None:
                self.lag_return = failing
        else:
            self.run_floor = round(min(self.high, max(self.run_floor,
                                                      failing + self.fine)), 2)
            self.lag_return, self.return_fails = None, 0
            note = f" (floor {self.floor:g})"
        if self.good is not None and self.good > failing:
            target = self.good           # the step down failed: the last value that worked
        else:
            target = failing + self.up
        if severe:
            target = max(target, failing * 1.4)
        self.learning = False
        self.returning = False
        change = self._set(max(target, self.floor), note)
        self.backed_off = True
        return change


class Trade:
    """Whether a shorter wait pays for the cells it makes the checks repair.

    A step down saves its own milliseconds on every cell that waits it and
    costs a repair for every cell it makes miss, so it is worth keeping while
    the extra misses cost less than the step saves. Searching for no misses
    at all bought a clean first pass with a slower run instead: at a measured
    ~55 ms a repaired cell and 560 cells waiting the jump hold, 1 ms of hold
    is worth up to 10 more missed cells.

    ``per_unit`` is the milliseconds one unit of the knob costs a cell (1 ms
    per ms of hold, ``cell_px`` ms per ms/px of drag speed).
    """

    def __init__(self, per_unit, sample):
        self.per_unit, self.sample = per_unit, sample
        self.value = None
        self.cells = self.missed = 0
        self.base = None             # (value, miss rate) of the last value kept

    def forget(self):
        """Drop the part-measured sample; the value is about to change."""
        self.cells = self.missed = 0

    def add(self, value, cells, missed, repair_ms):
        """Cells measured at ``value``; 'clean', 'fail' or None (wait)."""
        if value != self.value:
            self.value, self.cells, self.missed = value, 0, 0
        self.cells += cells
        self.missed += missed
        if self.cells < self.sample:
            return None
        rate = self.missed / self.cells
        self.forget()
        if self.base is not None:
            saved = (self.base[0] - value) * self.per_unit
            if saved > 0 and rate > self.base[1] + saved / max(1.0, repair_ms):
                return "fail"        # the step cost more time than it saved
        self.base = (value, rate)
        return "clean"


class PaintPace:
    """Drag speed, holds and RGB wait learned from the per-colour audits.

    ``learned`` is what an earlier run saved (``snapshot()``); without it the
    run searches every timing with coarse steps.
    """

    def __init__(self, interval_ms, hold_ms=None, learned=None, cell_px=1.0,
                 cells=None):
        # A knob still searching when the last run ended (e.g. a short or
        # stopped run) keeps searching with coarse steps.
        still = set(learned.get("learning", ())) if learned else None
        learned = learned or {}
        floors = learned.get("floors") or {}

        def learning_for(name):
            return still is None or name in still
        start = max(0.1, float(learned.get("interval", interval_ms)))
        self.speed = Knob("speed", "ms/px", start, min(PACE_MIN_INTERVAL_MS, start),
                          max(PACE_MAX_INTERVAL_MS, start), 0.3, 0.1, 0.2,
                          learning_for("interval"), floors.get("interval"))
        self.hold_knob = Knob("jump hold", "ms",
                              learned.get("hold", PACE_START_HOLD_MS if hold_ms is None
                                          else hold_ms),
                              0.0, PACE_MAX_HOLD_MS, 2.0, 1.0, 2.0, learning_for("hold"),
                              floors.get("hold"))
        self.press_knob = Knob("press", "ms", learned.get("press", SINGLE_PRESS_HOLD_MS),
                               PRESS_MIN_HOLD_MS, PRESS_MAX_HOLD_MS, 6.0, 2.0, 6.0,
                               learning_for("press"), floors.get("press"))
        self.rgb = Knob("rgb frame", "ms", learned.get("rgb_frame", RGB_FRAME_MS),
                        RGB_FRAME_MIN_MS, RGB_FRAME_MAX_MS, 2.0, 1.0, 3.0,
                        learning_for("rgb_frame"), floors.get("rgb_frame"), max_boost=0)
        # Waits after erasing and after typing the digits. Failures there
        # are rare (cut or zeroed values) while the field's activation fails
        # often, so they get their own wait. A first run with it starts from
        # the activation wait and only searches downwards.
        self.rgb_type_knob = Knob("rgb typing", "ms",
                                  learned.get("rgb_type", self.rgb.value),
                                  RGB_FRAME_MIN_MS, RGB_FRAME_MAX_MS, 2.0, 1.0, 3.0,
                                  learning_for("rgb_type") or "rgb_type" not in learned,
                                  floors.get("rgb_type"), max_boost=0)
        self.rgb_results = []
        self.rgb_type_results = []
        # Eight samples an image at most, so a small image still gets to
        # judge its waits a few times instead of once.
        share = (cells or 0) // 8
        self.drag_trade = Trade(max(1.0, cell_px),
                                max(PACE_TRADE_MIN_CELLS,
                                    min(PACE_TRADE_DRAG_CELLS, share) or
                                    PACE_TRADE_DRAG_CELLS))
        # A colour brings only a handful of stroke starts, so a hundred of
        # them is twenty colours: a step that does not pay is then paid for
        # twenty colours before the measurement says so.
        jump_sample = max(PACE_TRADE_MIN_CELLS,
                          min(PACE_TRADE_JUMP_CELLS, share // 8) or
                          PACE_TRADE_MIN_CELLS)
        self.jump_trade = Trade(1.0, jump_sample)
        self.single_trade = Trade(1.0, jump_sample)
        # What a cell the checks have to repair costs, measured in the run.
        self._repair_ms = 0.0
        self._repair_cells = 0

    def note_repair(self, milliseconds, cells):
        """Time the checks spent on a colour that had ``cells`` flagged."""
        if cells > 0:
            self._repair_ms += max(0.0, milliseconds)
            self._repair_cells += cells

    @property
    def repair_ms(self):
        """What one repaired cell costs: measured, or a safe guess at first."""
        if self._repair_cells:
            return self._repair_ms / self._repair_cells
        return AUDIT_SETTLE_MS + DRAG_MIN_CELL_DURATION_MS

    interval = property(lambda self: self.speed.value)
    hold = property(lambda self: self.hold_knob.value)
    press = property(lambda self: self.press_knob.value)
    rgb_frame = property(lambda self: self.rgb.value)
    rgb_type = property(lambda self: self.rgb_type_knob.value)

    def snapshot(self):
        knobs = {"interval": self.speed, "hold": self.hold_knob,
                 "press": self.press_knob, "rgb_frame": self.rgb,
                 "rgb_type": self.rgb_type_knob}
        snapshot = {name: knob.value_to_save() for name, knob in knobs.items()}
        snapshot["learning"] = [name for name, knob in knobs.items() if knob.learning]
        floors = {name: knob.limit_to_save() for name, knob in knobs.items()
                  if knob.limit_to_save() is not None}
        if floors:
            snapshot["floors"] = floors
        return snapshot

    def frame_hint(self, cell_px):
        """Shortest game frame the drag speed allows: at a safe speed a cell
        passes in about a frame or more, so a slow (low-FPS) machine never
        tries RGB waits far below its real frame."""
        return max(RGB_FRAME_MIN_MS, self.interval * cell_px / 2)

    def update(self, dragged, drag_missed, jumped, jump_missed):
        """Drag speed and jump hold after a colour; a change string or None."""
        changes = [self._trade(self.speed, self.drag_trade, dragged, drag_missed),
                   self._trade(self.hold_knob, self.jump_trade, jumped, jump_missed)]
        return ", ".join(c for c in changes if c) or None

    def _trade(self, knob, trade, cells, missed):
        """Feed one kind of cell to its knob, judging the value by its cost."""
        if cells <= 0:
            return None
        if missed >= PACE_RUIN_MISSES and missed >= PACE_RUIN_RATE * cells:
            trade.forget()           # no step pays for this many repairs
            return knob.failed(severe=True)
        verdict = trade.add(knob.value, cells, missed, self.repair_ms)
        if verdict == "clean":
            # One step per measured sample: the sample is the evidence.
            return knob.clean(probe_every=1)
        if verdict == "fail":
            return knob.failed()
        return None

    def update_press(self, singles, missed):
        """Single-click hold from the single cells that missed.

        A single cell waits the press after its jump, so these misses judge
        the press, while a stroke's first cell judges the jump hold. Mixing
        them hid a too-short press behind the longer hold and the other way
        round.
        """
        return self._trade(self.press_knob, self.single_trade, singles, missed)

    def update_rgb(self, first_try_ok, cell_px, typing_failed=False):
        """RGB waits from whether the first entry attempt verified.

        ``typing_failed``: the value came out cut or zeroed (typing), not
        255 from digits added to the old text (the field was not active yet).
        """
        if first_try_ok:
            self.rgb_type_results = (self.rgb_type_results + [True])[-RGB_FRAME_WINDOW:]
            changes = [self.rgb_type_knob.clean(floor=self.frame_hint(cell_px),
                                                probe_every=10)]
            self.rgb_results = (self.rgb_results + [True])[-RGB_FRAME_WINDOW:]
            changes.append(self.rgb.clean(floor=self.frame_hint(cell_px), probe_every=10))
            return ", ".join(c for c in changes if c) or None
        if typing_failed:
            self.rgb_type_results = (self.rgb_type_results + [False])[-RGB_FRAME_WINDOW:]
            # Rare at a safe wait: two in ten (or any while searching) means too short.
            if self.rgb_type_knob.learning or self.rgb_type_results.count(False) >= 2:
                self.rgb_type_results = []
                return self.rgb_type_knob.failed()
            self.rgb_type_knob.hiccup()
            return None
        self.rgb_results = (self.rgb_results + [False])[-RGB_FRAME_WINDOW:]
        # ~5% of entries fail at any wait (15-18 ms alike in the log): only a
        # clearly higher rate means the wait is too short.
        if self.rgb_results.count(False) >= RGB_FRAME_FAILURES:
            self.rgb_results = []        # judge the new wait on its own entries
            return self.rgb.failed()
        self.rgb.hiccup()
        return None


def drag_end_hold_ms(interval_ms: float) -> float:
    """Keep a short registration hold without hiding the speed setting."""
    interval_ms = max(0.0, float(interval_ms))
    return max(DRAG_MIN_END_HOLD_MS,
               min(DRAG_MIN_CELL_DURATION_MS, interval_ms * 2.0))


def _dominant_exact_rgb(pixels, center_pixel=None):
    counts = {}
    for pixel in pixels:
        rgb = tuple(int(channel) for channel in pixel)
        counts[rgb] = counts.get(rgb, 0) + 1
    if not counts:
        raise OSError("Cannot read cell color samples")
    maximum = max(counts.values())
    tied = {rgb for rgb, count in counts.items() if count == maximum}
    center = tuple(int(channel) for channel in center_pixel) if center_pixel is not None else None
    if center in tied:
        return center
    if center is not None:
        return min(tied, key=lambda rgb: (
            sum(abs(rgb[channel] - center[channel]) for channel in range(3)), rgb))
    return min(tied)


def _cell_size_px(width, height, rectangle):
    edges = [math.dist(rectangle[i], rectangle[(i + 1) % 4]) for i in range(4)]
    return min(min(edges[0], edges[2]) / width,
               min(edges[1], edges[3]) / height)


def _audit_read_radius(width, height, rectangle):
    return 1 if _cell_size_px(width, height, rectangle) >= 3 else 0


def _split_strokes(strokes, size):
    """First strokes holding about ``size`` steps, and the rest.

    A long stroke is cut at the end of a row (or at a stroke end), so a
    one-colour picture drawn as one serpentine drag still splits. A tail of
    at most half a chunk stays with the chunk: a check on a few cells says
    nothing about the pace.
    """
    steps = 0
    for position, stroke in enumerate(strokes):
        for step, (_column, row, _new) in enumerate(stroke):
            steps += 1
            at_end = step + 1 == len(stroke)
            if steps >= size and (at_end or stroke[step + 1][1] != row):
                rest = ([stroke[step + 1:]] if not at_end else []) + strokes[position + 1:]
                if sum(len(other) for other in rest) <= size // 2:
                    return strokes, []
                return strokes[:position] + [stroke[:step + 1]], rest
    return strokes, []


class PaintInterrupted(Exception):
    """Normal pause, focus loss or failsafe; the active cell stays pending."""


class ColorInputFailed(PaintInterrupted):
    """The RGB fields did not take a colour after every attempt: the run pauses."""


class DesktopBackend:
    """Visible Windows input with interruptible waits.

    The mouse moves through SendInput, keys go through keybd_event (the path
    Roblox TextBoxes accept) and colours are read from the screen. Use
    ``for_window`` for the real Win32 functions; tests pass fakes for the
    callables they need.
    """

    def __init__(self, *, stop_event=None, target_window=None, geometry_reader=None,
                 foreground=None, cursor_position=None, mouse_input=None,
                 mouse_jump=None, mouse_move=None, cursor_path=None, key_press=None,
                 pixel_reader=None, batch_pixel_reader=None, grab=None,
                 failsafe_corners=()):
        self.stop = stop_event or threading.Event()
        self.target_window = target_window
        self.geometry_reader = geometry_reader
        self.foreground = foreground
        self.cursor_position = cursor_position
        self.mouse_input = mouse_input
        self.mouse_jump = mouse_jump
        self.mouse_move = mouse_move
        self.cursor_path = cursor_path
        # Called with the n-th cell the moment a drag reaches it (display only).
        self.progress_hook = None
        self.key_press = key_press
        self.pixel_reader = pixel_reader
        self.batch_pixel_reader = batch_pixel_reader
        self.grab = grab
        # Moving the mouse into a screen corner pauses the run.
        self.failsafe_corners = frozenset(tuple(point) for point in failsafe_corners)
        self.rgb_input_delay_ms = RGB_INPUT_DELAY_MS
        # One game frame for the RGB TextBox steps; the run shortens it on
        # fast machines (see PaintPace.rgb_frame).
        self.rgb_frame_ms = RGB_FRAME_MS
        self.rgb_type_ms = RGB_FRAME_MS  # waits after erasing and typing (PaintPace.rgb_type)
        self.drag_event_interval_ms = PACE_START_INTERVAL_MS
        self.swatch_point = None
        self.swatch_offset = None
        self._logical_cursor = None
        self._left_button_down = False
        self.initial_bounds = (geometry_reader(target_window)
                               if target_window is not None else None)

    @classmethod
    def for_window(cls, hwnd, stop_event=None):
        """Backend that drives the real mouse and keyboard for window ``hwnd``."""
        from . import windows
        width, height = windows.primary_screen_size()
        return cls(
            stop_event=stop_event, target_window=hwnd,
            geometry_reader=windows.client_screen_bounds,
            foreground=windows.foreground_window,
            cursor_position=windows.cursor_position,
            mouse_input=windows.send_mouse_input, mouse_jump=windows.jump_cursor,
            mouse_move=windows.move_cursor, cursor_path=windows.move_cursor_path,
            key_press=windows.press_key, pixel_reader=windows.screen_pixel,
            batch_pixel_reader=windows.screen_pixels, grab=windows.grab_screen,
            failsafe_corners=((0, 0), (width - 1, 0), (0, height - 1),
                              (width - 1, height - 1)))

    def position(self) -> tuple[int, int]:
        x, y = self.cursor_position()
        return int(x), int(y)

    def _check(self):
        if self.stop.is_set():
            raise PaintInterrupted("Paused")
        if self.failsafe_corners and self.position() in self.failsafe_corners:
            raise PaintInterrupted("Paused — the mouse was moved into a screen corner")
        if self.target_window is not None:
            if self.foreground()[0] != self.target_window:
                raise PaintInterrupted("Paused — Roblox lost focus")
            try:
                bounds = self.geometry_reader(self.target_window)
            except OSError as exc:
                raise PaintInterrupted("Paused — cannot read window position") from exc
            if bounds != self.initial_bounds:
                raise PaintInterrupted("Paused — window moved or resized; calibrate again with F5")

    def reset_geometry_guard(self):
        """Only call after explicit F5 calibration; preserves selected-tool state."""
        if self.target_window is not None:
            self.initial_bounds = self.geometry_reader(self.target_window)

    def _wait(self, milliseconds):
        # perf_counter() and time.sleep() are high resolution (Python 3.11+),
        # so waits last what they say instead of Windows' ~15.6 ms ticks.
        deadline = time.perf_counter() + milliseconds / 1000
        while True:
            self._check()
            remaining = deadline - time.perf_counter()
            if remaining <= 0:
                return
            time.sleep(min(.01, remaining))

    def wait(self, milliseconds):
        self._wait(milliseconds)

    def _correct_cursor(self, x: int, y: int, arrival_timeout_ms, movement_delay_ms=None):
        """Use 1 px relative corrections until the pointer is exact."""
        cursor = self.position()
        deadline = time.monotonic() + max(0, arrival_timeout_ms) / 1000
        interval = max(0.0, float(movement_delay_ms or 0))
        while (max(abs(cursor[0] - x), abs(cursor[1] - y)) > 0
               and time.monotonic() < deadline):
            self._check()
            if cursor[1] != y:
                dx, dy = 0, max(-1, min(1, y - cursor[1]))
            else:
                dx, dy = max(-1, min(1, x - cursor[0])), 0
            self.mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE, x=dx, y=dy)
            self._wait(interval)
            cursor = self.position()
        if max(abs(cursor[0] - x), abs(cursor[1] - y)) > 0:
            raise PaintInterrupted(f"Paused — cursor read at {cursor}, target is {(x, y)}; "
                                   "check cursor lock / Shift Lock")

    def _local_target_settle(self, x: int, y: int, movement_delay_ms=None):
        """Make two separated 1 px moves so Roblox notices the target."""
        self._check()
        interval = max(0.0, float(movement_delay_ms or 0))
        for delta_x in (-LOCAL_WIGGLE_PX, LOCAL_WIGGLE_PX):
            self.mouse_input(MOUSEEVENTF_MOVE | MOUSEEVENTF_MOVE_NOCOALESCE, x=delta_x, y=0)
            self._wait(interval)
        self._logical_cursor = (x, y)

    def _swatch_conflict(self, x: int, y: int) -> bool:
        if self.swatch_point is None:
            return False
        return (abs(x - self.swatch_point[0]) <= SWATCH_GUARD_PX
                and abs(y - self.swatch_point[1]) <= SWATCH_GUARD_PX)

    def _guard_target(self, x, y):
        """Refuse targets over the colour swatch or outside the window."""
        if self._swatch_conflict(x, y):
            raise PaintInterrupted(
                "Paused — movement target overlaps the color swatch; adjust the "
                "swatch point (F5). Hovering over the swatch darkens it and corrupts the read")
        if self.initial_bounds is not None:
            left, top, right, bottom = self.initial_bounds
            if not (left <= x < right and top <= y < bottom):
                raise PaintInterrupted("Paused — point is outside the window; calibrate again with F5")

    def move_to(self, x: int, y: int, settle_ms=0, arrival_timeout_ms=250,
                movement_delay_ms=None):
        """Jump to a point, wiggle 1 px in place, then verify arrival."""
        self._check()
        self._guard_target(x, y)
        self.mouse_jump(x, y)
        self._logical_cursor = (x, y)
        self._check()
        self._local_target_settle(x, y, movement_delay_ms)
        self._correct_cursor(x, y, arrival_timeout_ms, movement_delay_ms)
        if settle_ms:
            self._wait(settle_ms)
        self._check()

    def click(self, x: int, y: int, hold_ms=0, settle_ms=0,
              arrival_timeout_ms=250, movement_delay_ms=None):
        if self._logical_cursor != (x, y):
            self.move_to(x, y, settle_ms, arrival_timeout_ms, movement_delay_ms)
        elif settle_ms:
            self._wait(settle_ms)
        self.left_down()
        try:
            if hold_ms > 0:
                self._wait(hold_ms)
        finally:
            self.left_up()

    def left_down(self):
        self._check()
        self.mouse_input(MOUSEEVENTF_LEFTDOWN)
        self._left_button_down = True

    def left_up(self):
        try:
            self.mouse_input(MOUSEEVENTF_LEFTUP)
        finally:
            self._left_button_down = False

    def _drag_to(self, x: int, y: int, movement_delay_ms=None):
        """Glide one axis at a time at ``movement_delay_ms`` per pixel."""
        self._check()
        interval = max(0.1, float(self.drag_event_interval_ms if movement_delay_ms is None
                                  else movement_delay_ms))
        current = self.position()
        if current[1] != y:
            self.mouse_move(current[0], y, mode="relative",
                            duration_ms=abs(y - current[1]) * interval,
                            event_interval_ms=0, max_step_px=1)
            current = self.position()
        if current[0] != x:
            self.mouse_move(x, current[1], mode="relative",
                            duration_ms=abs(x - current[0]) * interval,
                            event_interval_ms=0, max_step_px=1)
        self._logical_cursor = (x, y)

    def teleport_to(self, x: int, y: int):
        """Move instantly with the button up; used between paint strokes."""
        self._check()
        if self._left_button_down:
            raise PaintInterrupted("Paused — teleport attempted while the mouse button was held")
        x, y = int(x), int(y)
        self._guard_target(x, y)
        self.mouse_jump(x, y)
        self._logical_cursor = (x, y)
        self._check()

    def paint_path(self, targets, on_target=None):
        """Drag through cell targets with the button held."""
        self.paint_waypoints([(x, y, True) for x, y in targets], on_target)

    def paint_waypoints(self, waypoints, on_target=None, end_hold=True):
        """Drag through ``(x, y, is_cell)`` waypoints at the drag speed.

        ``on_target(n)`` reports the n-th cell after the drag (and its end
        hold) finished; ``end_hold`` keeps the cursor on the last cell briefly.
        """
        interval_ms = max(0.0, self.drag_event_interval_ms)
        current_x, current_y = self.position()
        mapped = []
        for x, y, is_cell in waypoints:
            x, y = int(x), int(y)
            distance = max(abs(x - current_x), abs(y - current_y))
            mapped.append((x, y, bool(is_cell), interval_ms * distance))
            current_x, current_y = x, y
        extra = {} if self.progress_hook is None else {"on_reach": self.progress_hook}
        end_x, end_y = self.cursor_path(
            mapped, pixel_interval_ms=interval_ms, on_cell=on_target,
            max_step_px=1, check=self._check,
            final_wait_ms=drag_end_hold_ms(interval_ms) if end_hold else 0, **extra)
        self._logical_cursor = (end_x, end_y)

    def read_swatch(self, point, settle_ms: int = 0, expected=None,
                    tolerance: int = SWATCH_TOLERANCE) -> tuple[int, int, int]:
        """Read a robust local sample, re-searching when the locked sample fails.

        A single pixel can hit an antialiased edge, highlight or UI text. Use a
        3x3 median around the calibrated point. If the cached location no longer
        matches the requested RGB, search the nearby flat patch again before
        deciding that the input fields failed.
        """
        self._wait(settle_ms)
        self._check()
        if self.swatch_offset is not None:
            x = point[0] + self.swatch_offset[0]
            y = point[1] + self.swatch_offset[1]
            sample = self._read_swatch_patch((x, y))
            # A fast read can come before the game redraws the swatch after
            # Enter: give it up to three frames before calling a field wrong.
            deadline = time.perf_counter() + SWATCH_REDRAW_FRAMES * RGB_FRAME_MS / 1000
            for _poll in range(SWATCH_REDRAW_POLLS):
                if (expected is None or _within(sample, expected, tolerance)
                        or time.perf_counter() >= deadline):
                    break
                self._wait(SWATCH_POLL_MS)
                self._check()
                sample = self._read_swatch_patch((x, y))
            if expected is None or _within(sample, expected, tolerance):
                return sample
            # Some channels match: the read is aligned and a field really
            # holds a wrong value. Skip the slow re-search (~1.6 s) and let
            # the caller retype only the wrong channels.
            if any(abs(sample[i] - expected[i]) <= tolerance for i in range(3)):
                return sample
        return self._probe_swatch(point, expected, tolerance)

    def _read_swatch_patch(self, center):
        x, y = center
        points = [(x + dx, y + dy)
                  for dy in range(-SWATCH_SAMPLE_RADIUS, SWATCH_SAMPLE_RADIUS + 1)
                  for dx in range(-SWATCH_SAMPLE_RADIUS, SWATCH_SAMPLE_RADIUS + 1)]
        pixels = self.read_pixels(points)
        return tuple(sorted(pixel[channel] for pixel in pixels)[len(pixels) // 2]
                     for channel in range(3))

    def read_pixel(self, x: int, y: int) -> tuple[int, int, int]:
        red, green, blue = self.pixel_reader(int(x), int(y))
        return int(red), int(green), int(blue)

    def read_pixels(self, points) -> list[tuple[int, int, int]]:
        """Read a batch of screen pixels, from one small screen grab if possible."""
        points = [(int(x), int(y)) for x, y in points]
        if len(points) > 1 and self.grab is not None:
            # GetPixel costs ~7 ms per pixel under desktop composition, so a
            # 3x3 swatch read took ~60 ms; one grab takes a few.
            try:
                left = min(x for x, _ in points)
                top = min(y for _, y in points)
                image = self.grab(left, top, max(x for x, _ in points) + 1,
                                  max(y for _, y in points) + 1)
                width = image.size[0]
                data = image.tobytes()
                result = []
                for x, y in points:
                    offset = ((y - top) * width + (x - left)) * 3
                    result.append((data[offset], data[offset + 1], data[offset + 2]))
                return result
            except Exception:
                pass
        if self.batch_pixel_reader is not None:
            return [tuple(int(value) for value in pixel)
                    for pixel in self.batch_pixel_reader(points)]
        return [self.read_pixel(x, y) for x, y in points]

    def read_cells(self, points, radius: int = AUDIT_READ_RADIUS):
        """Return the most frequent exact RGB in a patch around each cell centre.

        A per-channel median can synthesize an RGB triplet that never appeared
        on screen when the patch contains bevels or highlights. The mode keeps
        the result tied to a colour that was actually rendered.
        """
        points = [(int(x), int(y)) for x, y in points]
        if points and self.grab is not None:
            try:
                return self._read_cells_grab(points, radius)
            except Exception:
                pass
        offsets = [(dx, dy) for dy in range(-radius, radius + 1)
                   for dx in range(-radius, radius + 1)]
        probes = [(x + dx, y + dy) for x, y in points for dx, dy in offsets]
        pixels = self.read_pixels(probes)
        size = len(offsets)
        cells = []
        for index in range(len(points)):
            patch = pixels[index * size:(index + 1) * size]
            cells.append(_dominant_exact_rgb(patch, patch[size // 2]))
        return cells

    def _read_cells_grab(self, points, radius):
        """Dominant exact RGB per cell from ONE screen snapshot."""
        left = min(x for x, _ in points) - radius
        top = min(y for _, y in points) - radius
        right = max(x for x, _ in points) + radius + 1
        bottom = max(y for _, y in points) + radius + 1
        image = self.grab(left, top, right, bottom)
        width = image.size[0]
        data = image.tobytes()
        offsets = [(dx, dy) for dy in range(-radius, radius + 1)
                   for dx in range(-radius, radius + 1)]
        cells = []
        for x, y in points:
            patch = []
            for dx, dy in offsets:
                p = ((y + dy - top) * width + (x + dx - left)) * 3
                patch.append((data[p], data[p + 1], data[p + 2]))
            cells.append(_dominant_exact_rgb(patch, patch[len(patch) // 2]))
        return cells

    def _probe_swatch(self, point, expected, tolerance=SWATCH_TOLERANCE):
        probe_started = time.perf_counter()
        candidates = [(offset_x, offset_y)
                      for offset_y in range(-SWATCH_PROBE_RADIUS, SWATCH_PROBE_RADIUS + 1)
                      for offset_x in range(-SWATCH_PROBE_RADIUS, SWATCH_PROBE_RADIUS + 1)]
        probe_points = [
            (point[0] + offset_x + dx, point[1] + offset_y + dy)
            for offset_x, offset_y in candidates
            for dy in range(-SWATCH_SAMPLE_RADIUS, SWATCH_SAMPLE_RADIUS + 1)
            for dx in range(-SWATCH_SAMPLE_RADIUS, SWATCH_SAMPLE_RADIUS + 1)
        ]
        try:
            pixels = self.read_pixels(probe_points)
        except OSError:
            # Pixel readers can fail per point (e.g. off-screen).
            pixels = []
            for x, y in probe_points:
                try:
                    pixels.append(self.read_pixel(x, y))
                except OSError:
                    pixels.append((0, 0, 0))
        patch_size = (2 * SWATCH_SAMPLE_RADIUS + 1) ** 2
        best = None
        for index, (offset_x, offset_y) in enumerate(candidates):
            patch = pixels[index * patch_size:(index + 1) * patch_size]
            if len(patch) != patch_size:
                continue
            sample = tuple(sorted(pixel[channel] for pixel in patch)[patch_size // 2]
                           for channel in range(3))
            score = (max(abs(sample[i] - expected[i]) for i in range(3))
                     if expected is not None else 0)
            rank = (score, offset_x * offset_x + offset_y * offset_y)
            if best is None or rank < best[0]:
                best = (rank, (offset_x, offset_y), sample)
        if best is None:
            raise OSError("Cannot read color swatch pixel")
        _rank, offset, sample = best
        if expected is None or _within(sample, expected, tolerance):
            self.swatch_offset = offset
        logger.info(
            "RGB swatch probe expected=%s detected=%s tolerance=%s offset=%s "
            "max_diff=%s elapsed_ms=%.1f",
            expected, sample, tolerance, offset,
            max(abs(sample[i] - expected[i]) for i in range(3)) if expected else None,
            (time.perf_counter() - probe_started) * 1000)
        return sample

    def enter_rgb(self, fields, color, delay_ms: int, next_target, channels=(0, 1, 2)):
        """Type R, G and/or B into the colour panel, then park over ``next_target``.

        ``channels`` selects which fields to (re)enter, so a verification
        retry only touches the fields that came out wrong.
        """
        for channel in channels:
            (x, y), value = fields[channel], color[channel]
            self._check()
            field_started = time.perf_counter()
            focused = True
            try:
                # Roblox needs two separate clicks to activate the TextBox.
                self.click(x, y, hold_ms=self.rgb_input_delay_ms,
                           arrival_timeout_ms=RGB_ARRIVAL_TIMEOUT_MS,
                           movement_delay_ms=self.rgb_input_delay_ms)
                self._check()
                self._wait(max(self.rgb_input_delay_ms, self.rgb_frame_ms))
                self.click(x, y, hold_ms=self.rgb_input_delay_ms,
                           arrival_timeout_ms=RGB_ARRIVAL_TIMEOUT_MS,
                           movement_delay_ms=self.rgb_input_delay_ms)
                # Two frames for the TextBox to activate: with one (17 ms) ~11%
                # of fields kept their old text and the digits were appended.
                self._wait(max(self.rgb_input_delay_ms, 2 * self.rgb_frame_ms))
                focus_ms = (time.perf_counter() - field_started) * 1000
                submit_started = time.perf_counter()
                # No Ctrl chords: Roblox polls modifiers once per frame, so a
                # fast Ctrl+V sometimes arrived as a bare "v" (-> 0). Plain keys:
                # jump to the end, erase the old value (at most 3 digits) and
                # type the new digits.
                self.key_press("end")
                for _ in range(RGB_FIELD_CLEAR_KEYS):
                    self.key_press("backspace")
                # Digits right of the caret (End dropped, or the click put the
                # caret mid-text) survived the backspaces: 82 -> "8290" -> 255.
                for _ in range(RGB_FIELD_CLEAR_KEYS - 1):
                    self.key_press("delete")
                self._check()
                # One game frame between clearing, typing and Enter: with a
                # 1 ms gap Enter landed before the last digit (173 -> 17) or
                # the clear landed after the digits (-> 0).
                self._wait(max(self.rgb_input_delay_ms, self.rgb_type_ms))
                for digit in str(int(value)):
                    self.key_press(digit)
                self._check()
                self._wait(max(self.rgb_input_delay_ms, self.rgb_type_ms))
                self.key_press("enter")
                focused = False
                logger.info(
                    "RGB field timing channel=%s value=%s focus_ms=%.1f submit_ms=%.1f "
                    "total_ms=%.1f", channel, value, focus_ms,
                    (time.perf_counter() - submit_started) * 1000,
                    (time.perf_counter() - field_started) * 1000)
            finally:
                # Never leave a field focused: later keys would type into it.
                if focused and (self.target_window is None
                                or self.foreground()[0] == self.target_window):
                    self.key_press("enter")
        # Leave the RGB fields at once for the next canvas target.
        target_x, target_y = next_target
        self._check()
        self._guard_target(target_x, target_y)
        self.mouse_jump(target_x, target_y)
        self._logical_cursor = (target_x, target_y)
        self._local_target_settle(target_x, target_y,
                                  movement_delay_ms=self.drag_event_interval_ms)
        self._check()


def validate_calibration(state, image_size, screen_bounds=None):
    corners = [state.get(name) for name in ("top_left", "top_right", "bottom_right", "bottom_left")]
    fields = state.get("rgb_fields")
    # Four corners are required. Inferring the missing two from a diagonal would
    # silently turn a perspective canvas into a rectangle and misplace cells.
    if any(point is None for point in corners) or fields is None:
        raise ValueError("Calibrate the four canvas corners and the R, G, B fields first (F5)")
    if len(fields) != 3 or any(point is None or len(point) != 2 for point in fields):
        raise ValueError("Set the centers of the R, G, and B fields using F5")
    rectangle = offset_quad(tuple(tuple(point) for point in corners),
                            state.get("corner_offsets", {}))
    if screen_bounds is not None:
        left, top, right, bottom = map(int, screen_bounds)
        outside = [(x, y) for x, y in rectangle
                   if not (left <= x < right and top <= y < bottom)]
        if outside:
            raise ValueError(
                "Canvas calibration falls outside the Roblox window. "
                "Restore the visible window size and calibrate again with F5.")
    width, height = image_size
    if width < 1 or height < 1:
        raise ValueError("Image dimensions must be positive")
    if (width, height) != (state["columns"], state["rows"]):
        raise ValueError("The image does not match the grid size")
    if not 0 <= state["next_index"] <= width * height:
        raise ValueError("checkpoint index exceeds image size")
    # A subpixel grid can collapse multiple image cells onto the same integer
    # cursor position. Check every row/column, not just the top row/left column:
    # perspective compression can first appear on the far edge.
    seen = set()
    for row in range(height):
        row_x = set()
        for column in range(width):
            point = map_pixel_center(rectangle, column, row, width, height)
            if point in seen or point[0] in row_x:
                raise ValueError(
                    "Cells share screen positions — zoom in on the canvas "
                    "or use a smaller grid, then calibrate again")
            seen.add(point)
            row_x.add(point[0])
    for column in range(width):
        column_y = set()
        for row in range(height):
            point = map_pixel_center(rectangle, column, row, width, height)
            if point[1] in column_y:
                raise ValueError(
                    "Cells share screen positions — zoom in on the canvas "
                    "or use a smaller grid, then calibrate again")
            column_y.add(point[1])
    return rectangle


def _click_point(rectangle, column: int, row: int, columns: int, rows: int) -> tuple[int, int]:
    """Map the calibrated rectangle to the center of one cell."""
    return map_pixel_center(rectangle, column, row, columns, rows)


def color_groups(image, background) -> list[tuple[tuple[int, int, int], list[int]]]:
    """Group row-major pixel indices by their final RGB colour.

    Colors are sorted by their first appearance in top-left → bottom-right order
    (row-major scan). This ensures painting progresses naturally from top-left
    to bottom-right, changing colors only when necessary.
    """
    background = tuple(background)
    groups: dict[tuple[int, int, int], list[int]] = {}
    for index, pixel in enumerate(image_pixels(image)):
        groups.setdefault(rgb_pixel(pixel, background), []).append(index)
    # Insertion order is first appearance.
    return list(groups.items())


def _audit_park(canvas, backend, swatch, fields):
    """Return one fixed parking point in the client's upper-left corner."""
    left, top, right, bottom = canvas
    bounds = getattr(backend, "initial_bounds", None)
    if bounds is not None:
        if bounds[2] - bounds[0] < 4 or bounds[3] - bounds[1] < 4:
            raise PaintInterrupted("Client area is too small for the fixed parking point")
        return bounds[0] + 2, bounds[1] + 2
    # Test/fallback backends may not expose client geometry. Keep their point
    # deterministic too, while remaining outside the calibrated canvas.
    return left - AUDIT_PARK_MARGIN_PX, top - AUDIT_PARK_MARGIN_PX


def _release_before_teleport(backend):
    """Send a final mouse-up before any parking teleport."""
    release = getattr(backend, "left_up", None)
    if release is not None:
        release()


def _one_channel_contrast(color):
    """``color`` with its first channel flipped to 0 (if bright) or 255."""
    channel = max(range(3), key=lambda i: max(color[i], 255 - color[i]))
    contrast = list(color)
    contrast[channel] = 0 if color[channel] >= 128 else 255
    return tuple(contrast)


def _order_by_shared_channels(groups):
    """Order colour groups so consecutive colours share RGB channels.

    Only the channels that change are typed, so a chain of colours that keep
    one or two channel values saves field entries (238 -> 146 on an 80x80
    fast-mode image). Greedy and deterministic: start at the group that
    appears first on the canvas, then always take the colour with the
    fewest changed channels, ties broken by first canvas index.
    """
    remaining = sorted(groups, key=lambda group: min(group[1]))
    if not remaining:
        return []
    ordered = [remaining.pop(0)]
    while remaining:
        current = ordered[-1][0]
        best = min(remaining, key=lambda group: (
            sum(current[i] != group[0][i] for i in range(3)), min(group[1])))
        remaining.remove(best)
        ordered.append(best)
    return ordered


def dropped_streaks(runs, flagged, min_length=PACE_DROPPED_STREAK):
    """Cells in unbroken streaks of at least ``min_length`` misses along a drag."""
    dropped = set()
    for cells in runs:
        streak = []
        for index in [*cells, None]:
            if index is not None and index in flagged:
                streak.append(index)
                continue
            if len(streak) >= min_length:
                dropped.update(streak)
            streak = []
    return dropped


def work_units(indices, width):
    """How much painting a colour's cells take: one unit per cell, plus
    ETA_STROKE_WEIGHT for every horizontal run (each starts a new stroke)."""
    cells = set(indices)
    runs = sum(1 for index in cells if index % width == 0 or index - 1 not in cells)
    return len(cells) + ETA_STROKE_WEIGHT * runs


def estimate_seconds_left(totals, units_left, colors_left):
    """Time left at this run's pace, or None before the first colour is done.

    Painting is timed per work unit (see work_units) and the RGB entry and
    audit per colour: counting cells alone made the many small, scattered
    colours at the end of a picture look almost free (a real 80×80 run showed
    1:00 left with 2:00 to go).
    """
    if not totals["colors"]:
        return None
    per_unit = totals["paint"] / (totals["units"] or 1)
    per_color = totals["fixed"] / totals["colors"]
    return units_left * per_unit + colors_left * per_color


def _skip_tolerance(look, ceiling):
    """How close an existing cell must be to a colour's look to be kept."""
    if look is None:
        return ceiling
    return min(ceiling, max(SKIP_TOLERANCE_MIN, round(max(look) * SKIP_TOLERANCE_RATIO)))


def _look_plausible(color, look):
    return all(abs(int(l) - int(c)) <= PROBE_LOOK_MAX_DELTA for l, c in zip(look, color))


def _within(sample, expected, tolerance):
    return all(abs(int(a) - int(b)) <= tolerance for a, b in zip(sample, expected))


def _teleport_and_settle(backend, point, settle_ms):
    """Release, jump to the fixed parking point, then wait for rendering."""
    _release_before_teleport(backend)
    teleport = getattr(backend, "teleport_to", None)
    if teleport is None:
        backend.move_to(point[0], point[1], settle_ms=0,
                        movement_delay_ms=0)
    else:
        teleport(point[0], point[1])
    if settle_ms:
        waiter = getattr(backend, "wait", None)
        if waiter is not None:
            waiter(settle_ms)
        else:
            time.sleep(settle_ms / 1000)


def _write_audit(checkpoint_path, state, summary, color=None):
    payload = {
        "image_path": state.get("image_path"),
        "columns": state["columns"],
        "rows": state["rows"],
        "checked": summary["checked"],
        "flagged": summary["flagged"],
        "fixed": summary["fixed"],
        "rounds": summary.get("rounds", 0),
        "remaining": [
            {"index": item["index"], "expected": list(item["expected"]),
             "sample": list(item["sample"]), "reason": item.get("reason", "wrong")}
            for item in summary["remaining"]
        ],

    }
    if color is not None:
        payload["color"] = list(color)
    path = Path(checkpoint_path).with_name("paint_check.json")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
                        encoding="utf-8")
    except OSError:
        pass


def run_paint(state: dict, image, backend, stop_requested: threading.Event,
              events: queue.Queue, checkpoint_path: Path,
              sleep: Callable[[float], None] = time.sleep, skip=frozenset()) -> None:
    """Paint ``image`` on the calibrated canvas, audit it and save progress.

    ``skip`` lists cells that are left unpainted (transparent ones); they count
    as done. Cell 0 is always painted: it is the colour probe cell.

    Only the worker owns this state snapshot. Interrupted cells are retried on
    resume. ``state["paint_settings"]`` may override the built-in values
    (tests and hand-edited checkpoints); normally it is empty.
    """
    rectangle = validate_calibration(state, image.size)
    width, height = image.size
    total = width * height
    unpainted = frozenset(int(index) for index in skip if 0 < int(index) < total)
    settings = state.get("paint_settings") or {}
    fields = tuple(tuple(p) for p in state["rgb_fields"])
    swatch = tuple(state["rgb_swatch"]) if state.get("rgb_swatch") else None
    background = tuple(state["transparent_background"])
    audit_settle_ms = int(settings.get("audit_settle_ms", AUDIT_SETTLE_MS))
    color_tolerance = int(settings.get("color_tolerance", COLOR_TOLERANCE))
    max_audit_rounds = int(settings.get("max_audit_rounds", MAX_AUDIT_ROUNDS))
    start_interval_ms = float(settings.get("drag_event_interval_ms", PACE_START_INTERVAL_MS))
    rgb_input_delay_ms = max(1, int(settings.get("rgb_input_delay_ms", RGB_INPUT_DELAY_MS)))

    # Keep the patch no wider than one calibrated cell.
    read_radius = _audit_read_radius(width, height, rectangle)
    cell_px = _cell_size_px(width, height, rectangle)
    warnings: list[str] = []
    last_progress = 0.0
    # Looks measured by the color probe (each colour painted on the top-left
    # cell and read back). They are the starting point for every colour and
    # stay as its fallback when the canvas gives too little evidence.
    measured_signatures = {}
    for entry in state.get("color_probe") or ():
        try:
            expected, rendered = entry
            expected = tuple(int(v) for v in expected)
            rendered = tuple(int(v) for v in rendered)
        except (TypeError, ValueError):
            continue
        # A look saved by an earlier run from a wrongly entered colour is
        # measured again, not trusted.
        if _look_plausible(expected, rendered):
            measured_signatures[expected] = rendered
    color_probe_enabled = bool(settings.get("color_probe", True))
    # Cells whose paint visibly landed but still look off after a repair that
    # changed nothing: accepted as this colour's local look, never repainted
    # again in this run. index -> sampled pixel
    accepted_variants = {}
    # How each cell looked when its colour last passed an audit (or before
    # painting, for cells that were already right). The final audit trusts a
    # cell that still looks the same: near-white colours look alike on screen,
    # and judging them again from scratch flagged and slowly "repaired" whole
    # colours that were fine.
    verified_look = {}

    def remember_signatures():
        state.pop("render_signatures", None)
        state["color_probe"] = [
            [list(expected), list(rendered)]
            for expected, rendered in sorted(measured_signatures.items())]

    _edges = [math.dist(rectangle[i], rectangle[(i + 1) % 4]) for i in range(4)]
    cell_px = max(1.0, min(min(_edges[0], _edges[2]) / width,
                           min(_edges[1], _edges[3]) / height))
    pace = PaintPace(start_interval_ms, learned=state.get("learned_pace"),
                     cell_px=cell_px, cells=total)
    logger.info("Paint pace start: %s (%s)", pace.snapshot(),
                "saved" if state.get("learned_pace") else "learning")

    def repair_interval():
        # Repairs move slower than the learned speed, so they land first try.
        return max(1.0, round(pace.interval * 1.5, 2))
    paint_stats = {"dragged": set(), "jumped": set(), "passed": set(), "runs": []}
    # Where this run's time went (seconds), logged and shown at the end.
    run_timing = {"paint": 0.0, "rgb": 0.0, "audit": 0.0, "final": 0.0}

    if hasattr(backend, "swatch_point"):
        backend.swatch_point = swatch
    backend.drag_event_interval_ms = pace.interval
    backend.rgb_input_delay_ms = rgb_input_delay_ms
    if hasattr(backend, "swatch_offset"):
        backend.swatch_offset = None

    def check_stop():
        if stop_requested.is_set():
            raise PaintInterrupted("Paused")

    def warn(message):
        logger.warning(message)
        warnings.append(message)
        events.put({"type": "warning", "index": state["next_index"], "message": message})

    def cell_point(index):
        return cell_points[index]

    cell_points = [_click_point(rectangle, index % width, index // width,
                                width, height)
                   for index in range(total)]
    grid_layout = preview_layout(rectangle, width, height)

    def _strictly_inside_polygon(point, polygon):
        signs = []
        for first, second in zip(polygon, polygon[1:] + polygon[:1]):
            cross = ((second[0] - first[0]) * (point[1] - first[1])
                     - (second[1] - first[1]) * (point[0] - first[0]))
            if cross == 0:
                return False
            signs.append(cross > 0)
        return all(sign == signs[0] for sign in signs[1:])

    def cell_entry_nudge(index, point, first_pass=False):
        """Send a short held-button move inside the destination cell.

        ``first_pass`` skips the end hold (a single cell is held afterwards
        and a run keeps dragging) and needs a backend with paint_waypoints.
        """
        column, row = index % width, index // width
        vertical = grid_layout["vertical_lines"]
        row_start, row_end = row / height, (row + 1) / height

        def on_vertical_line(line, fraction):
            first, last = line
            return (round(first[0] + (last[0] - first[0]) * fraction),
                    round(first[1] + (last[1] - first[1]) * fraction))

        polygon = [
            on_vertical_line(vertical[column], row_start),
            on_vertical_line(vertical[column + 1], row_start),
            on_vertical_line(vertical[column + 1], row_end),
            on_vertical_line(vertical[column], row_end),
        ]
        candidates = ((1, 0), (-1, 0), (0, 1), (0, -1),
                      (2, 0), (-2, 0), (0, 2), (0, -2))
        nudge = None
        for dx, dy in candidates:
            candidate = (point[0] + dx, point[1] + dy)
            if _strictly_inside_polygon(candidate, polygon):
                nudge = candidate
                break
        if nudge is None:
            return False
        # The nudge is part of the held-button path: out by a pixel and back,
        # so Roblox sees pointer motion inside the cell while painting.
        painter = getattr(backend, "paint_waypoints", None)
        if painter is not None:
            if first_pass:
                painter([(nudge[0], nudge[1], False), (point[0], point[1], True)],
                        end_hold=False)
            else:
                painter([(nudge[0], nudge[1], False), (point[0], point[1], True)])
            return True
        if first_pass:
            return False
        painter = getattr(backend, "paint_path", None)
        if painter is not None:
            painter([nudge, point])
            return True
        mover = getattr(backend, "_drag_to", None)
        if mover is None:
            return False
        mover(*nudge, movement_delay_ms=repair_interval())
        mover(*point, movement_delay_ms=repair_interval())
        return True

    def approach_slowly(x, y):
        """Repairs: glide to the cell with the button up instead of jumping.

        A long glide from the audit parking spot would waste time, so the
        cursor first jumps to a point a short way off (inside the canvas) and
        covers the final stretch at the Corrections speed. Returns False when
        the backend cannot do paced motion.
        """
        mover = getattr(backend, "_drag_to", None)
        if mover is None:
            return False
        reader = getattr(backend, "position", None)
        current = tuple(reader()) if reader is not None else None
        if current is not None and (abs(current[0] - x) + abs(current[1] - y)
                                    > REPAIR_APPROACH_PX):
            left, top, right, bottom = canvas_box()
            direction = -1 if current[0] < x else 1
            start_x = min(right, max(left, x + direction * REPAIR_APPROACH_PX))
            if start_x == x:
                start_x = min(right, max(left, x - direction * REPAIR_APPROACH_PX))
            teleport = getattr(backend, "teleport_to", None)
            if teleport is not None and start_x != x:
                teleport(start_x, y)
        mover(x, y, movement_delay_ms=repair_interval())
        return True

    def mark_painted():
        nonlocal last_progress
        state["next_index"] += 1
        now = time.monotonic()
        if now - last_progress >= .1 or state["next_index"] == total:
            # The app mirrors next_index from this plan position, not
            # from the row-major pixel number.
            events.put({"type": "painted", "index": state["next_index"] - 1})
            last_progress = now

    active_color = None
    preview_seen = None

    def set_color(color, park):
        """Enter RGB, park the pointer and verify the colour on the swatch.

        The pointer is already away from the swatch (enter_rgb ends on the
        park point). Each retry rewrites only the channels that the swatch
        still reports as wrong. A colour that does not verify is retried
        without limit (slower each time) and never painted with until it does;
        a pause (F6/F7) ends the loop.
        """
        nonlocal active_color, preview_seen
        if active_color == color:
            return
        # Type only the channels that differ from what the fields already
        # hold (the last verified colour); unknown state retypes all three.
        channels = (0, 1, 2) if active_color is None else tuple(
            i for i in range(3) if active_color[i] != color[i])
        # Keep the cursor off the canvas while the newly entered RGB is checked.
        # The caller moves to the first target immediately before pressing paint.
        rgb_exit = (park if swatch is None
                    else _audit_park(canvas_box(), backend, swatch, fields))
        attempt = 0
        while True:
            # No limit: a colour that never verifies is a wrong calibration or a
            # closed panel, and the person decides when to stop (F6 / F7).
            attempt += 1
            check_stop()
            if attempt > RGB_RETRY_BACKOFF_FROM:
                if attempt == RGB_RETRY_BACKOFF_FROM + 1:
                    warn(f"Color {color}: the preview still shows the wrong color; "
                         "retrying until it matches (F6 pauses). Check the R, G, B "
                         "and preview points (F5).")
                backend.wait(min(RGB_RETRY_WAIT_MAX_MS,
                                 100 * (attempt - RGB_RETRY_BACKOFF_FROM)))
                check_stop()
            attempt_started = time.perf_counter()
            backend.rgb_input_delay_ms = rgb_input_delay_ms
            if hasattr(backend, "rgb_frame_ms"):
                # Every retry waits longer than the one that just failed.
                longer = (attempt - 1) * pace.rgb.up
                backend.rgb_frame_ms = min(RGB_FRAME_MAX_MS, pace.rgb_frame + longer)
                backend.rgb_type_ms = min(RGB_FRAME_MAX_MS, pace.rgb_type + longer)
            backend.enter_rgb(fields, color, rgb_input_delay_ms, rgb_exit, channels)
            if swatch is None:
                active_color = color
                return
            entered_ms = (time.perf_counter() - attempt_started) * 1000
            actual = backend.read_swatch(swatch, 0, color, SWATCH_TOLERANCE)
            wrong = tuple(i for i in range(3)
                          if abs(actual[i] - color[i]) > SWATCH_TOLERANCE)
            if not wrong and (preview_seen is None or any(
                    abs(preview_seen[i] - color[i]) <= SWATCH_TOLERANCE for i in channels)):
                # The old preview already matched a typed channel, so a preview
                # the game has not redrawn yet reads the same: look again.
                backend.wait(SWATCH_CONFIRM_FRAMES * pace.rgb_frame)
                check_stop()
                actual = backend.read_swatch(swatch, 0, color, SWATCH_TOLERANCE)
                wrong = tuple(i for i in range(3)
                              if abs(actual[i] - color[i]) > SWATCH_TOLERANCE)
            preview_seen = actual
            logger.info(
                "RGB input readback color=%s attempt=%d channels=%s actual=%s "
                "wrong_channels=%s enter_ms=%.1f total_elapsed_ms=%.1f",
                color, attempt, channels, actual, wrong, entered_ms,
                (time.perf_counter() - attempt_started) * 1000)
            if attempt == 1:
                # Digits added to the old text read as 255 (field not active
                # yet); anything else came from the typing itself.
                typing_failed = any(actual[i] < 255 - SWATCH_TOLERANCE for i in wrong)
                change = pace.update_rgb(not wrong, cell_px, typing_failed)
                if change:
                    logger.info("RGB pace %s: %s", color, change)
            if not wrong:
                # The fields hold the typed value; the preview is only close.
                active_color = color
                return
            # The fields' content is unknown now (also if the run is paused
            # before the next try): the next colour retypes all three.
            active_color = None
            # Retry the channels the swatch says are wrong; every third try
            # all three, in case the preview is misread rather than the typing.
            channels = wrong if attempt % 3 else (0, 1, 2)
            rgb_exit = _audit_park(canvas_box(), backend, swatch, fields)

    def paint_one_stroke(color, stroke, on_new, repair):
        # Repairs move slower than the learned speed, so they land first try.
        backend.drag_event_interval_ms = repair_interval() if repair else pace.interval
        cells = [((column, row), cell_points[row * width + column], new)
                 for column, row, new in stroke]
        set_color(color, cells[0][1])

        def count_new(cell, is_new):
            index = cell[1] * width + cell[0]
            if is_new and not (prepaint_complete and index in prepaint_good):
                on_new()

        # Split only at a logical gap. A contiguous logical route stays under
        # one held-button drag, including direct diagonal screen transitions.
        runs = []
        run = [cells[0]]
        for cell in cells[1:]:
            previous_column, previous_row = run[-1][0]
            column, row = cell[0]
            if abs(column - previous_column) + abs(row - previous_row) != 1:
                runs.append(run)
                run = []
            run.append(cell)
        runs.append(run)

        if not repair:
            # Where each cell was reached, for the adaptive pace.
            for run in runs:
                paint_stats["runs"].append(
                    [row * width + column for (column, row), _point, is_new in run if is_new])
                for position, ((column, row), _point, is_new) in enumerate(run):
                    index = row * width + column
                    if not is_new:
                        paint_stats["passed"].add(index)
                    elif position:
                        paint_stats["dragged"].add(index)
                    else:
                        paint_stats["jumped"].add(index)

        for run in runs:
            first_x, first_y = run[0][1]
            interval = (repair_interval() if repair
                        else pace.interval)
            moved = False
            cursor_reader = getattr(backend, "position", None)
            if cursor_reader is None or tuple(cursor_reader()) != (first_x, first_y):
                # Repairs glide in slowly so the game sees the pointer arrive;
                # first-pass strokes jump (speed).
                slow = repair
                if not (slow and approach_slowly(first_x, first_y)):
                    teleport = getattr(backend, "teleport_to", None)
                    if teleport is not None:
                        teleport(first_x, first_y)
                    else:
                        backend.move_to(first_x, first_y, settle_ms=0,
                                        movement_delay_ms=0)
                moved = True
                check_stop()

            backend.left_down()
            try:
                # After a jump the press can reach Roblox before the new pointer
                # position does, so the click lands on the old spot: in the
                # first test run 16.5% of single cells and 6% of run starts
                # missed, but no cell reached by dragging. A one-pixel held
                # move inside the cell makes the game paint it (~4 ms).
                nudged = False
                if moved and any(cell[2] for cell in run):
                    entry = run[0]
                    nudged = cell_entry_nudge(entry[0][1] * width + entry[0][0], entry[1],
                                              first_pass=not repair)
                waiter = getattr(backend, "wait", None)
                if len(run) > 1:
                    if nudged and not repair and waiter is not None and pace.hold > 0:
                        # Stay on the first cell briefly: the game picks up
                        # the press a frame late, and leaving at once missed
                        # the first cell (and sometimes a few more) in ~6% of runs.
                        waiter(pace.hold)
                    count_new(run[0][0], run[0][2])
                    waypoints = []
                    new_cells = [is_new for _cell, _point, is_new in run[1:]]
                    for _cell, point, _is_new in run[1:]:
                        # Every logical cell is a waypoint; on_target decides
                        # whether it advances progress for a new cell.
                        waypoints.append((point[0], point[1], True))

                    def on_target(position, new_cells=new_cells, cells=run[1:]):
                        if new_cells[position]:
                            count_new(cells[position][0], True)

                    paint_waypoints = getattr(backend, "paint_waypoints", None)
                    if paint_waypoints is not None:
                        # Cells are counted when the drag ends; one held drag
                        # can cover the whole canvas, so show progress live.
                        live = hasattr(backend, "progress_hook")
                        if live:
                            base = state["next_index"]
                            counted, shown_counts = 0, []
                            for (column, row), _point, is_new in run[1:]:
                                # A repair re-paints cells the count already holds.
                                counted += bool(is_new and not repair and not (
                                    prepaint_complete and row * width + column in prepaint_good))
                                shown_counts.append(base + counted)

                            def show_progress(position, shown_counts=shown_counts):
                                nonlocal last_progress
                                now = time.monotonic()
                                if now - last_progress >= .1:
                                    last_progress = now
                                    events.put({"type": "progress",
                                                "shown": shown_counts[position]})
                            backend.progress_hook = show_progress
                        try:
                            paint_waypoints(waypoints, on_target=on_target)
                        finally:
                            if live:
                                backend.progress_hook = None
                    else:
                        fallback_points = [point for _cell, point, _is_new in run[1:]]
                        if fallback_points:
                            backend.paint_path(
                                fallback_points,
                                on_target=lambda position,
                                new_cells=new_cells,
                                cells=run[1:]: count_new(cells[position][0], True)
                                if new_cells[position] else None)
                else:
                    # A click shorter than the game's own ~60 Hz step is
                    # dropped or picked up a frame late, and then the next
                    # stroke's press lands at the wrong place: with the
                    # click at 6 ms, a fifth of the stroke starts missed and
                    # whole strokes painted nothing, which a longer jump
                    # hold could not repair. Both waits keep a whole step,
                    # so the shorter of the two never shortens the other.
                    # Repairs keep two steps.
                    min_hold = (max(pace.hold, pace.press) if nudged and not repair
                                else DRAG_MIN_CELL_DURATION_MS)
                    hold_ms = max(interval, min_hold)
                    if waiter is not None and hold_ms:
                        waiter(hold_ms)
                    count_new(run[0][0], run[0][2])
            finally:
                backend.left_up()
            check_stop()

    def paint_strokes(color, strokes, on_new, repair=False):
        """Paint strokes with the configured drag cadence.

        Verification happens once after all strokes for this colour finish.
        """
        for stroke in strokes:
            check_stop()
            paint_one_stroke(color, stroke, on_new, repair)

    def read_cells(indices):
        points = [cell_point(index) for index in indices]
        reader = getattr(backend, "read_cells", None)
        pixels = (list(reader(points, read_radius)) if reader is not None else
                  [backend.read_pixel(x, y) for x, y in points])
        if len(pixels) != len(points):
            raise PaintInterrupted(
                f"Incomplete color read: expected {len(points)}, received {len(pixels)}")
        for pixel in pixels:
            if (not isinstance(pixel, (tuple, list)) or len(pixel) != 3
                    or any(not isinstance(channel, int) or isinstance(channel, bool)
                           or not 0 <= channel <= 255 for channel in pixel)):
                raise PaintInterrupted("Invalid RGB read from the painted image")
        return [tuple(pixel) for pixel in pixels]

    def canvas_box():
        return (min(point[0] for point in rectangle), min(point[1] for point in rectangle),
                max(point[0] for point in rectangle), max(point[1] for point in rectangle))

    def accept_if_landed(item):
        """Accept a cell whose repaint changed nothing although paint landed.

        The cell no longer looks like the pre-paint scan, and repainting it
        with the verified RGB produced the exact same pixel: that pixel is how
        the game shows this colour at this spot (local lighting), not an
        error. Repainting it again would only waste time.
        """
        index, sample = item["index"], tuple(item["sample"])
        before = baseline.get(index) if baseline else None
        landed = (before is not None
                  and max(abs(a - b) for a, b in zip(sample, before)) > color_tolerance)
        if before is None:
            landed = item.get("reason") != UNPAINTED
        if not landed:
            return False
        accepted_variants[index] = sample
        logger.info("Accepted local render variant: cell=%s expected=%s sampled=%s "
                    "(unchanged after repair)", index, tuple(item["expected"]), sample)
        return True

    early_audit = {"on": True, "reads": 0, "stale": 0}

    def confirm_early_read(color, indices, extra, pixels):
        """Read again, after the full wait, the cells an early read doubted.

        Cells of this colour that look wrong, and extra cells (bridged over)
        that do not show this colour yet. Returns the corrected pixels.
        """
        pixels = list(pixels)
        offset = len(indices)
        looks = measured_signatures
        probe_fresh = None
        if 0 in extra:
            # Cell 0 among the extras is the colour probe (bridges never
            # include it): only a visible change since the last probe proves
            # the frame is new. Its pixel is the look this scan records.
            pixel = pixels[offset + extra.index(0)]
            probe_fresh = probe["before"] is not None and probe_changed(pixel, probe["before"])
            if probe_fresh and tuple(color) not in looks:
                looks = {**measured_signatures, tuple(color): tuple(pixel)}
        if tuple(color) not in looks:
            doubtful = list(range(len(pixels)))  # nothing to judge by: read all again
        else:
            positions = {index: position for position, index in enumerate(indices)}
            doubtful = [positions[item["index"]] for item in audit(
                [(index, pixel, intended[index]) for index, pixel in zip(indices, pixels)],
                looks, color_tolerance, baseline)]
            for position, index in enumerate(extra):
                fresh = (probe_fresh if index == 0 else
                         not audit([(index, pixels[offset + position], tuple(color))],
                                   looks, color_tolerance, baseline))
                if not fresh:
                    doubtful.append(offset + position)
        early_audit["reads"] += 1
        if not doubtful:
            return pixels
        waiter = getattr(backend, "wait", None)
        rest = audit_settle_ms - AUDIT_EARLY_SETTLE_MS
        if waiter is not None:
            waiter(rest)
        else:
            time.sleep(rest / 1000)
        check_stop()
        everything = list(indices) + list(extra)
        again = read_cells([everything[position] for position in doubtful])
        if len(again) != len(doubtful):
            raise PaintInterrupted(
                f"Incomplete cell scan: expected {len(doubtful)}, received {len(again)}")
        changed = 0
        for position, pixel in zip(doubtful, again):
            changed += pixel != pixels[position]
            pixels[position] = pixel
        if changed:
            early_audit["stale"] += 1
            if (early_audit["stale"] >= AUDIT_EARLY_STALE_MIN
                    and 2 * early_audit["stale"] > early_audit["reads"]):
                early_audit["on"] = False
                logger.info("Color checks: the early read was too early %s of %s times; "
                            "using the full %s ms wait for this run",
                            early_audit["stale"], early_audit["reads"], audit_settle_ms)
        return pixels

    def verify_color(color, indices, extra_reads=(), on_first_scan=None,
                     after_first_audit=None):
        """Audit one completed colour and repaint it until clean or bounded out.

        ``extra_reads`` are cells read in the same first scan (the probe cell,
        cells a bridge painted over); ``on_first_scan`` gets their pixels
        before the audit runs. ``after_first_audit`` gets the indices flagged
        by the first audit (before any repair).
        """
        extra_reads = [index for index in dict.fromkeys(extra_reads)]
        park = _audit_park(canvas_box(), backend, swatch, fields)
        flagged = []
        ever_flagged = {}
        rounds_completed = 0
        # What this colour's misses cost: every round and repair after the
        # first scan, over the cells that scan flagged. The knobs weigh
        # their waits against it.
        repair_clock = {"flagged": 0, "started": None}

        def account_repair():
            if repair_clock["flagged"] and repair_clock["started"] is not None:
                pace.note_repair(
                    (time.perf_counter() - repair_clock["started"]) * 1000,
                    repair_clock["flagged"])
                repair_clock["started"] = None

        attempted_samples = {}
        unchanged_repairs = {}
        events.put({"type": "color_audit_start", "color": color,
                    "total": len(indices), "max_rounds": max_audit_rounds})
        for round_index in range(max_audit_rounds + 1):
            check_stop()
            audit_started = time.perf_counter()
            extra = extra_reads if round_index == 0 else []
            # Without a measured look any change counts as painted, so a
            # half-drawn frame could pass: full wait then, unless this scan
            # measures the look (cell 0 among the extras is the probe).
            early = (early_audit["on"] and AUDIT_EARLY_SETTLE_MS < audit_settle_ms
                     and (measured_signatures.get(tuple(color)) is not None
                          or (0 in extra and not probe["dead"])))
            _teleport_and_settle(backend, park,
                                 AUDIT_EARLY_SETTLE_MS if early else audit_settle_ms)
            samples = []
            to_read = list(indices) + extra
            pixels_read = []
            for start in range(0, len(to_read), AUDIT_PROGRESS_EVERY):
                check_stop()
                chunk = to_read[start:start + AUDIT_PROGRESS_EVERY]
                pixels = read_cells(chunk)
                if len(pixels) != len(chunk):
                    raise PaintInterrupted(
                        f"Incomplete cell scan: expected {len(chunk)}, "
                        f"received {len(pixels)}")
                pixels_read.extend(pixels)
                events.put({"type": "color_audit_progress", "color": color,
                            "checked": min(len(indices), start + len(chunk)),
                            "total": len(indices), "round": round_index + 1})
            if early:
                pixels_read = confirm_early_read(color, indices, extra, pixels_read)
            samples = [(index, pixel, intended[index])
                       for index, pixel in zip(indices, pixels_read)]
            if extra and on_first_scan is not None:
                on_first_scan(dict(zip(extra, pixels_read[len(indices):])))
            flagged = audit(samples, measured_signatures, color_tolerance, baseline)
            flagged = [item for item in flagged
                       if accepted_variants.get(item["index"]) != tuple(item["sample"])]
            ever_flagged.update({item["index"]: item for item in flagged})
            for item in flagged:
                column, row = item["index"] % width, item["index"] // width
                screen_x, screen_y = cell_point(item["index"])
                logger.warning(
                    "Paint verification mismatch: color=%s grid=(%s,%s) screen=(%s,%s) "
                    "expected=%s sampled=%s reason=%s tolerance=%s",
                    color, column, row, screen_x, screen_y, item["expected"],
                    item["sample"], item["reason"], color_tolerance)
            logger.info(f"Color audit {color}: round={round_index}, "
                        f"checked={len(samples)}, flagged={len(flagged)}, "
                        f"elapsed_ms={(time.perf_counter() - audit_started) * 1000:.1f}")
            flagged_now = {item["index"] for item in flagged}
            for index, pixel, _expected in samples:
                if index not in flagged_now:
                    verified_look[index] = tuple(pixel)
            if round_index == 0:
                repair_clock.update(flagged=len(flagged_now),
                                    started=time.perf_counter())
                if after_first_audit is not None:
                    after_first_audit(flagged_now)
            if not flagged:
                account_repair()
                events.put({"type": "color_audit_done", "color": color,
                            "checked": len(samples), "rounds": round_index,
                            "remaining": 0})
                return []
            if round_index >= max_audit_rounds:
                break
            events.put({"type": "color_audit_fix", "color": color,
                        "flagged": len(flagged), "round": round_index + 1})
            repairable = []
            for item in flagged:
                index = item["index"]
                if attempted_samples.get(index) != tuple(item["sample"]):
                    unchanged_repairs.pop(index, None)
                    repairable.append(item)
                elif accept_if_landed(item):
                    continue
                else:
                    # Still the pre-paint pixel: the paint may have missed
                    # again, so it gets one more attempt before giving up.
                    unchanged_repairs[index] = unchanged_repairs.get(index, 0) + 1
                    if unchanged_repairs[index] < UNCHANGED_REPAIR_LIMIT:
                        repairable.append(item)
            flagged = [item for item in flagged
                       if accepted_variants.get(item["index"]) != tuple(item["sample"])]
            if not flagged:
                account_repair()
                events.put({"type": "color_audit_done", "color": color,
                            "checked": len(samples), "rounds": round_index,
                            "remaining": 0})
                return []
            if not repairable:
                logger.warning("Color audit stalled: %s cells unchanged after repair",
                               len(flagged))
                break
            rounds_completed = round_index + 1
            repair_indices = [item["index"] for item in repairable]
            attempted_samples.update(
                {item["index"]: tuple(item["sample"]) for item in repairable})
            # Only the flagged cells: a drag through correct neighbours would
            # repaint them, and with a press that lands on a cell edge it
            # would damage them.
            paint_strokes(color, plan_raster_strokes(repair_indices, width),
                          lambda: None, repair=True)

        rounds_completed = round_index
        account_repair()
        _write_audit(checkpoint_path, state, {
            "checked": len(indices), "flagged": len(ever_flagged),
            "fixed": max(0, len(ever_flagged) - len(flagged)),
            "remaining": flagged,
            "rounds": rounds_completed,
        }, color=color)
        events.put({"type": "color_audit_done", "color": color,
                    "checked": len(indices), "rounds": rounds_completed,
                    "remaining": len(flagged)})
        return flagged

    def take_baseline():
        """Retry pairs of full-canvas snapshots until a stable read is obtained.

        The audit later treats a cell that still looks like its snapshot (within
        the colour tolerance) while it should have changed as unpainted. This
        does not depend on guessing the colour of an unpainted block or on scene
        lighting. Two snapshots agree when no cell differs by more than that same
        tolerance: a level or two of shimmer in a few cells changes no decision,
        while a moving scene or window changes cells by far more.
        """
        if getattr(backend, "read_cells", None) is None:
            return None
        park = _audit_park(canvas_box(), backend, swatch, fields)
        # Move cursor away and wait for it to settle before screenshot
        _teleport_and_settle(backend, park, audit_settle_ms)
        cell_indices = list(range(total))
        last_problem = "unstable screen reads"
        for attempt in range(BASELINE_SCAN_ATTEMPTS):
            snapshots = []
            for read_number in range(2):
                check_stop()
                pixels = []
                try:
                    for start in range(0, total, 4000):
                        check_stop()
                        pixels.extend(read_cells(cell_indices[start:start + 4000]))
                except PaintInterrupted:
                    # An incomplete or invalid screen read means the scan cannot
                    # be trusted at all; stop before painting anything.
                    raise
                except Exception as exc:
                    last_problem = f"scan read failed: {exc}"
                    logger.warning("Baseline scan attempt %s/%s failed: %s",
                                   attempt + 1, BASELINE_SCAN_ATTEMPTS, exc)
                    break
                if len(pixels) != total:
                    last_problem = f"incomplete scan ({len(pixels)}/{total} cells)"
                    logger.warning("Baseline scan attempt %s/%s incomplete: %s",
                                   attempt + 1, BASELINE_SCAN_ATTEMPTS, last_problem)
                    break
                snapshots.append(pixels)
                if read_number == 0:
                    sleep(max(1, audit_settle_ms) / 1000)
            if len(snapshots) == 2:
                first, second = snapshots
                changed = [index for index, (before, after) in enumerate(zip(first, second))
                           if not _within(before, after, color_tolerance)]
                if not changed:
                    shimmer = sum(before != after for before, after in zip(first, second))
                    logger.info("Baseline scan stable on attempt %s/%s: %s cells "
                                "(%s differ by less than the tolerance)",
                                attempt + 1, BASELINE_SCAN_ATTEMPTS, total, shimmer)
                    return dict(enumerate(second))
                last_problem = f"unstable scan ({len(changed)}/{total} cells changed)"
                logger.warning("Baseline scan attempt %s/%s: %s: %s",
                               attempt + 1, BASELINE_SCAN_ATTEMPTS, last_problem,
                               "; ".join(f"#{index} at {cell_point(index)} "
                                         f"{first[index]}->{second[index]}"
                                         for index in changed[:10]))
            if attempt + 1 < BASELINE_SCAN_ATTEMPTS:
                check_stop()
                sleep(max(1, audit_settle_ms) / 1000)
        logger.error("Baseline scan failed after %s attempts: %s",
                     BASELINE_SCAN_ATTEMPTS, last_problem)
        return None

    def still_verified(item):
        look = verified_look.get(item["index"])
        return (look is not None
                and max(abs(a - b) for a, b in zip(item["sample"], look)) <= color_tolerance)

    def partial_cells(indices):
        """Cells with a corner still in the pre-paint colour: {index: aim point}.

        A press near a cell edge paints the neighbour, and the centre read
        (which then sees that neighbour) calls the cell done. The corners cover
        the whole cell. Cells next to a cell that was meant to stay unpainted
        are skipped: their corners can legitimately show the pre-paint colour.

        Two things look like bare canvas and are not. A dark colour can show
        almost exactly what the dark bare canvas shows, so a pixel that matches
        the look the cell was painted to counts as paint. And the canvas is
        anti-aliased: a corner on the cell edge can mix this cell and its
        neighbour into the pre-paint colour by chance, so a corner counts only
        when the pixel one step closer to the centre is bare as well.
        """
        if baseline is None or cell_px < 3:
            return {}
        corner = max(1, round(cell_px * 0.45))

        def around(index):
            column, row = index % width, index // width
            return [(row + dr) * width + column + dc
                    for dr in (-1, 0, 1) for dc in (-1, 0, 1)
                    if 0 <= row + dr < height and 0 <= column + dc < width]

        def clean(index):
            return not any(near in prepaint_good for near in around(index))

        def nearest_cell(index, point):
            return min(around(index), key=lambda near: math.dist(cell_point(near), point))

        def looks_bare(index, pixel):
            color = tuple(intended[index])
            painted_looks = (verified_look.get(index), measured_signatures.get(color, color))
            return (_within(pixel, baseline[index], color_tolerance)
                    and not any(look is not None and _within(pixel, look, color_tolerance)
                                for look in painted_looks))

        candidates = []
        for dx, dy in ((-corner, -corner), (corner, -corner),
                       (-corner, corner), (corner, corner)):
            for start in range(0, len(indices), AUDIT_PROGRESS_EVERY):
                check_stop()
                chunk = indices[start:start + AUDIT_PROGRESS_EVERY]
                points = [(cell_point(index)[0] + dx, cell_point(index)[1] + dy)
                          for index in chunk]
                pixels = list(backend.read_cells(points, 0))
                for index, point, pixel in zip(chunk, points, pixels):
                    if index in prepaint_good or not looks_bare(index, pixel):
                        continue
                    if (clean(index) and nearest_cell(index, point) == index
                            and _strictly_inside_polygon(point, list(rectangle))):
                        candidates.append((index, point, dx, dy))
        # Only the corners that passed are read again, one pixel closer to the
        # centre (a cell too small for that is read at the same spot).
        step = 1 if corner > 1 else 0
        found = {}
        for start in range(0, len(candidates), AUDIT_PROGRESS_EVERY):
            check_stop()
            chunk = candidates[start:start + AUDIT_PROGRESS_EVERY]
            inner = [(point[0] - step if dx > 0 else point[0] + step,
                      point[1] - step if dy > 0 else point[1] + step)
                     for _, point, dx, dy in chunk]
            for (index, point, _, _), pixel in zip(chunk, backend.read_cells(inner, 0)):
                if looks_bare(index, pixel):
                    found.setdefault(index, []).append(point)
        # One bare corner can be the cell next door; two agreeing mean this cell.
        return {index: (round(sum(x for x, _ in points) / len(points)),
                        round(sum(y for _, y in points) / len(points)))
                for index, points in found.items() if len(points) >= 2}

    def audit_run():
        """One full scan after the last colour; reports, never repaints.

        Every colour was audited and repaired right after it was painted. A
        cell that still looks as it did then is fine; any other is reported
        (paint_check.json, warning) so a real problem is visible.
        """
        events.put({"type": "audit_start", "total": total})
        park = _audit_park(canvas_box(), backend, swatch, fields)
        _teleport_and_settle(backend, park, audit_settle_ms)
        samples = []
        for start in range(0, total, AUDIT_PROGRESS_EVERY):
            check_stop()
            chunk = list(range(start, min(total, start + AUDIT_PROGRESS_EVERY)))
            pixels = read_cells(chunk)
            if len(pixels) != len(chunk):
                raise PaintInterrupted(
                    f"Incomplete full scan: expected {len(chunk)}, received {len(pixels)}")
            samples.extend((index, pixel, intended[index])
                           for index, pixel in zip(chunk, pixels) if index not in unpainted)
            events.put({"type": "audit_progress",
                        "checked": min(total, start + AUDIT_PROGRESS_EVERY),
                        "total": total, "round": 1})
        flagged = [item for item in audit(samples, measured_signatures,
                                          color_tolerance, baseline)
                   if accepted_variants.get(item["index"]) != tuple(item["sample"])
                   and not still_verified(item)]
        for item in flagged:
            column, row = item["index"] % width, item["index"] // width
            logger.warning(
                "Final check mismatch: grid=(%s,%s) screen=%s expected=%s sampled=%s "
                "reason=%s tolerance=%s", column, row, cell_point(item["index"]),
                item["expected"], item["sample"], item["reason"], color_tolerance)
        indices = [index for index in range(total) if index not in unpainted]
        aim = partial_cells(indices)
        listed = {item["index"] for item in flagged}
        for index, point in aim.items():
            logger.warning("Final check partial cell: grid=(%s,%s) screen=%s "
                           "unpainted part at %s", index % width, index // width,
                           cell_point(index), point)
            if index not in listed:
                flagged.append({"index": index, "expected": tuple(intended[index]),
                                "sample": tuple(baseline[index]), "reason": "partial"})
        fixed = 0
        rounds = 0
        if flagged:
            # One repair round for what is still wrong (cells a colour audit
            # gave up on while the pace was still too fast, cells changed
            # later), at the speed learned by now; then re-read only those.
            rounds = 1
            events.put({"type": "audit_fix", "flagged": len(flagged), "round": 1})
            by_color = {}
            for item in flagged:
                by_color.setdefault(item["expected"], []).append(item["index"])
            usual_points = {index: cell_points[index] for index in aim}
            for color, group in by_color.items():
                check_stop()
                # Aim at the part of the cell that is still unpainted.
                for index in group:
                    if index in aim:
                        cell_points[index] = aim[index]
                try:
                    paint_strokes(color, plan_raster_strokes(group, width),
                                  lambda: None, repair=True)
                finally:
                    for index, point in usual_points.items():
                        cell_points[index] = point
            _teleport_and_settle(backend, park, audit_settle_ms)
            recheck = [item["index"] for item in flagged]
            pixels = read_cells(recheck)
            still = {item["index"] for item in audit(
                [(index, pixel, intended[index]) for index, pixel in zip(recheck, pixels)],
                measured_signatures, color_tolerance, baseline)}
            still |= set(partial_cells(recheck))
            fixed = len(flagged) - len(still)
            logger.info("Final check repair: %s of %s cells fixed", fixed, len(flagged))
            flagged = [item for item in flagged if item["index"] in still]
        summary = {"checked": total, "flagged": len(flagged) + fixed, "fixed": fixed,
                   "remaining": flagged, "rounds": rounds}
        _write_audit(checkpoint_path, state, summary)
        events.put({"type": "audit_done", "checked": total, "flagged": summary["flagged"],
                    "fixed": fixed, "remaining": len(flagged), "rounds": rounds})
        return summary

    probe = {"before": None, "dead": False, "done": 0, "total": 0,
             "measured": 0, "cell0": None, "misses": 0}

    def probe_changed(first, second):
        return max(abs(a - b) for a, b in zip(first, second)) > PROBE_CHANGE_THRESHOLD

    def probe_finish(reading):
        probe["before"] = probe["cell0"] = reading
        probe["done"] += 1
        if probe["done"] % 10 == 0:
            remember_signatures()
            save_state(checkpoint_path, state)

    def probe_record(color, look):
        measured_signatures[color] = look
        probe["measured"] += 1
        probe["misses"] = 0
        logger.info("Color probe %s/%s: typed=%s looks=%s delta=%s",
                    probe["done"] + 1, probe["total"], color, look,
                    tuple(look[i] - color[i] for i in range(3)))
        probe_finish(look)

    def probe_color(color):
        """Paint ``color`` on the top-left cell and record how it looks.

        Runs right before that colour is painted, so its RGB is entered once
        for both the probe and the painting. Every reading is compared with
        the reading just before it: a look is recorded only when the cell
        visibly changed, so a missed click is never mistaken for a colour.
        When a colour looks exactly like the previous one, a contrasting
        colour is painted in between to prove the click landed.
        """
        nonlocal active_color
        if probe["dead"]:
            return
        park = _audit_park(canvas_box(), backend, swatch, fields)

        trail = []

        def look():
            _teleport_and_settle(backend, park, audit_settle_ms)
            trail.append(read_cells([0])[0])
            return trail[-1]

        def paint(paint_color):
            # Jump + held nudge like the first pass; a miss is caught by the
            # before/after comparison and painted again.
            trail.append(("paint", paint_color))
            paint_one_stroke(paint_color, [(0, 0, True)], lambda: None, False)

        check_stop()
        events.put({"type": "color_probe_progress", "done": probe["done"],
                    "total": probe["total"], "color": color})
        before = start = probe["before"] if probe["before"] is not None else look()
        paint(color)
        after = look()
        if not probe_changed(after, before):
            # Flipping one channel shows clearly and costs one field each
            # way; black or white (all three fields) only if that did not.
            for contrast in (_one_channel_contrast(color),
                             (0, 0, 0) if sum(before) > 382 else (255, 255, 255)):
                paint(contrast)
                middle = look()
                if probe_changed(middle, before):
                    break
            if not probe_changed(middle, before):
                logger.warning("Color probe: cell 0 stayed %s after painting %s "
                               "and contrast %s (before %s, then %s)",
                               before, color, contrast, probe["before"], trail)
                probe["misses"] += 1
                if probe["misses"] >= PROBE_MAX_MISSES:
                    warn("Color probe stopped: the top-left cell does not change "
                         "when painted. Check that the paint tool is equipped and "
                         "the canvas calibration is right.")
                    probe["dead"] = True
                probe["before"] = probe["cell0"] = middle
                return
            before = middle
            for _attempt in range(2):
                paint(color)
                after = look()
                if probe_changed(after, before):
                    break
            else:
                if (_look_plausible(color, after) and not _look_plausible(contrast, after)
                        and probe_changed(after, start)):
                    # The cell shows a look that fits this colour and cannot
                    # be the contrast's: the colour's first paint showed up
                    # late and the contrast never landed. Its own look.
                    logger.info("Color probe: %s showed its look late (%s; the "
                                "contrast %s did not land)", color, after, contrast)
                    probe_record(color, after)
                    return
                logger.warning("Color probe: %s left cell 0 unchanged at %s twice; "
                               "no look recorded (before %s, then %s)",
                               color, after, probe["before"], trail)
                probe_finish(after)
                return
        for _retry in range(PROBE_LOOK_RETRIES):
            if _look_plausible(color, after):
                break
            # The brush was not this colour (a typed channel read back late or
            # stuck): enter all three again and look once more.
            logger.warning("Color probe: %s looks %s, far from what was typed; "
                           "entering it again", color, after)
            active_color = None
            before = after
            paint(color)
            after = look()
        if not _look_plausible(color, after):
            logger.warning("Color probe: %s still looks %s; no look recorded",
                           color, after)
            probe_finish(after)
            return
        probe_record(color, after)

    def probe_from_scan(color, reading):
        """Probe merged into the colour's audit: cell 0 was painted with the
        colour's strokes and read in its first audit scan, so no separate
        park, settle and read is needed. An unchanged cell (missed click, or
        the same look as the previous colour) falls back to the full probe."""
        nonlocal active_color
        if probe["dead"]:
            return
        before = probe["before"]
        if before is not None and probe_changed(reading, before):
            if _look_plausible(color, reading):
                events.put({"type": "color_probe_progress", "done": probe["done"],
                            "total": probe["total"], "color": color})
                probe_record(color, reading)
                return
            # The strokes of this colour were painted with another brush
            # colour: the probe enters it again, the audit then repairs them.
            active_color = None
        probe_color(color)

    baseline = None
    groups = [(color, [index for index in indices if index not in unpainted])
              for color, indices in color_groups(image, background)]
    groups = [group for group in groups if group[1]]
    paint_groups = groups
    intended = [None] * total
    for color, indices in groups:
        for index in indices:
            intended[index] = color

    try:
        # Tool 3 must already be equipped with its colour panel open: the RGB
        # fields and the colour preview are read from that panel, and pressing
        # '3' again would hide it mid-run.
        check_stop()
        previous_status = state.get("status")
        state["status"] = "running"
        logger.info(f"Paint start: {total} cells, next={state['next_index']}, "
                   f"tolerance={color_tolerance}, swatch={'set' if swatch else 'disabled'}")
        events.put({"type": "paint_start", "total": total, "index": state["next_index"]})
        if swatch is None:
            logger.warning("RGB swatch not set - verification disabled")
            warn("Color swatch not set — RGB verification disabled "
                 "(capture the swatch with F5 to enable it)")
        force_restart = bool(state.get("restart_from_beginning", False))
        checkpoint_next_index = state["next_index"]
        can_scan = getattr(backend, "read_cells", None) is not None
        painted = force_restart or state["next_index"] < total
        to_probe = []
        # What the game did to colours in earlier runs: a hint for which cells
        # could already show their colour, never a look to trust.
        saved_looks = dict(measured_signatures)
        if color_probe_enabled and can_scan and painted:
            # A run from the beginning measures every colour again (game
            # settings may have changed); a resume only measures new colours.
            if force_restart or (checkpoint_next_index == 0
                                 and previous_status != "paused"):
                measured_signatures.clear()
            to_probe = [color for color, _indices in groups
                        if color not in measured_signatures]
        pending_probe = set(to_probe)
        probing = bool(to_probe)
        prepaint_complete = False
        prepaint_good = set()

        def looks_done(index, pixel):
            # Kept only when it already shows its colour's measured look (or
            # its RGB, for a colour without a look).
            target = intended[index]
            look = measured_signatures.get(target)
            return classify(pixel, target, look,
                            _skip_tolerance(look, color_tolerance)) == OK

        if force_restart:
            state["next_index"] = 0
        if painted and (force_restart or can_scan):
            # Every start, resume and restart scans the canvas first (README:
            # two identical full reads). The scan, not next_index, decides
            # which cells still need paint.
            baseline = take_baseline()
            if baseline is None:
                raise PaintInterrupted(
                    "Cannot safely start painting without scanning the existing "
                    "canvas. Enable screen reading, check the window, and try again.")
            # Colours still to be probed are judged once their look is known;
            # cell 0 is the probe cell, judged after the last probe.
            prepaint_good = {
                index for index in range(total)
                if index in unpainted or (
                    intended[index] not in pending_probe
                    and not (probing and index == 0)
                    and looks_done(index, baseline[index]))
            }
            verified_look.update({index: tuple(baseline[index]) for index in prepaint_good
                                  if index not in unpainted})
            prepaint_complete = True
            probe["before"] = baseline[0]
            # The run has begun from the beginning: a pause and resume of it
            # continues instead of starting over.
            state["restart_from_beginning"] = False
        if painted:
            plan_index = 0 if prepaint_complete or force_restart else state["next_index"]
            if prepaint_complete:
                already_done = len(prepaint_good)
                # The baseline scan is authoritative for cells that must be repainted.
                state["next_index"] = already_done
                if already_done:
                    events.put({"type": "painted", "index": already_done - 1})
                plan_index = 0
                paint_groups = [
                    (color, indices) for color, indices in groups
                    if any(index not in prepaint_good for index in indices)]
                paint_groups = [group for group in paint_groups if group[1]]
                paint_groups = _order_by_shared_channels(paint_groups)
                if probing:
                    # The probe repaints cell 0 with every colour, so the
                    # colour that belongs there is painted last.
                    paint_groups.sort(key=lambda group: intended[0] == group[0])
            if probing:
                probe["total"] = len(to_probe)
                logger.info("Color probe start: %s colors on cell 0", len(to_probe))
                events.put({"type": "color_probe_start", "total": len(to_probe)})
            fresh_plan = prepaint_complete and plan_index == 0
            rank = {group_color: position
                    for position, (group_color, _group) in enumerate(paint_groups)}

            shift_cache = {}

            def look_shift():
                """Lowest and highest (look - typed) per channel over every
                look known so far (saved by earlier runs, measured in this
                one). The game may darken colours far more than the built-in
                range assumes; it is only ever widened."""
                # One more look is measured per probed colour (also one that
                # an earlier run saved), so the count says when to redo it.
                if shift_cache.get("size") != len(measured_signatures):
                    low, high = [-PROBE_LOOK_DROP] * 3, [PROBE_LOOK_LIFT] * 3
                    for typed, look in {**saved_looks, **measured_signatures}.items():
                        for c in range(3):
                            low[c] = min(low[c], look[c] - typed[c])
                            high[c] = max(high[c], look[c] - typed[c])
                    shift_cache.update(size=len(measured_signatures), low=low, high=high)
                return shift_cache["low"], shift_cache["high"]

            def maybe_done(index):
                """Could this cell already show its colour? A known look is
                classified; for a colour not probed yet, any look the tone
                mapping could give it counts."""
                pixel, target = baseline[index], intended[index]
                if target in measured_signatures:
                    return looks_done(index, pixel)
                low, high = look_shift()
                return all(target[c] + low[c] - color_tolerance <= pixel[c]
                           <= min(255, target[c] + high[c]) + color_tolerance
                           for c in range(3))

            # Cells a bridge may cross: still to be painted by their own
            # colour and surely not already showing it (never cell 0).
            bridge_pool = ({index for index in range(1, total)
                            if index not in prepaint_good and not maybe_done(index)}
                           if fresh_plan else set())
            # Cells some bridge painted over; their own colour repaints them.
            bridged_all = set()

            # Where each colour's time goes (RGB entry / audit incl. repairs
            # without their RGB / painting = the rest), for tuning from logs.
            color_time = {"rgb": 0.0, "audit": 0.0}
            untimed_set_color, untimed_verify_color = set_color, verify_color

            def set_color(color, park):
                started = time.perf_counter()
                try:
                    return untimed_set_color(color, park)
                finally:
                    color_time["rgb"] += time.perf_counter() - started

            def verify_color(*args, **kwargs):
                started, rgb_before = time.perf_counter(), color_time["rgb"]
                try:
                    return untimed_verify_color(*args, **kwargs)
                finally:
                    color_time["audit"] += (time.perf_counter() - started
                                            - (color_time["rgb"] - rgb_before))

            # What each colour still has to paint, for the time-left estimate.
            todo = [work_units([index for index in group if index not in prepaint_good],
                               width)
                    for _color, group in paint_groups]
            eta_totals = {"paint": 0.0, "units": 0.0, "fixed": 0.0, "colors": 0}

            for position, (color, indices) in enumerate(paint_groups):
                color_started = time.perf_counter()
                color_time["rgb"] = color_time["audit"] = 0.0
                merged_probe = False
                if color in pending_probe:
                    # Enter this colour once: probe it, then paint it. When no
                    # cell of it can already look right, the probe cell is
                    # painted with the colour and read in its audit scan.
                    merged_probe = (fresh_plan and not probe["dead"]
                                    and color != intended[0]
                                    and not any(maybe_done(index) for index in indices
                                                if index not in prepaint_good
                                                and index not in bridged_all))
                    if not merged_probe:
                        probe_color(color)
                    pending_probe.discard(color)
                    newly_done = set() if merged_probe else {
                        index for index in indices
                        if index != 0 and index not in prepaint_good
                        and looks_done(index, baseline[index])}
                    if not merged_probe:
                        redo = [index for index in indices
                                if index != 0 and index not in prepaint_good
                                and index not in newly_done]
                        if redo:
                            look = measured_signatures.get(color)
                            logger.info(
                                "Colour %s: %s of %s cells already show it; %s to paint "
                                "(tolerance %s, look %s): %s", color, len(newly_done),
                                len(indices), len(redo), _skip_tolerance(look, color_tolerance),
                                look, "; ".join(f"#{index} reads {tuple(baseline[index])}"
                                                for index in redo[:5]))
                else:
                    newly_done = set()
                if probing and intended[0] == color and probe["cell0"] is not None:
                    baseline[0] = probe["cell0"]
                    if looks_done(0, probe["cell0"]):
                        newly_done.add(0)
                if newly_done:
                    verified_look.update({index: tuple(baseline[index])
                                          for index in newly_done})
                    prepaint_good |= newly_done
                    state["next_index"] += len(newly_done)
                    events.put({"type": "painted", "index": state["next_index"] - 1})
                # A fresh baseline enables the raster method to drive through
                # short correct runs. A checkpoint has an explicit resume
                # boundary; never walk back through cells it already finished.
                candidates = indices
                if plan_index >= len(candidates):
                    plan_index -= len(candidates)
                    continue
                skip = plan_index
                plan_index = 0
                bridgeable = ({index for index in bridge_pool
                               if index not in prepaint_good
                               and rank.get(intended[index], -1) > rank[color]}
                              if fresh_plan else ())
                strokes_to_paint = trim_strokes(
                    plan_raster_strokes(
                        candidates, width,
                        already_painted=(prepaint_good if prepaint_complete else ()),
                        skip_threshold=RASTER_PREPAINT_SKIP_THRESHOLD,
                        bridgeable=bridgeable, max_bridge=BRIDGE_MAX_CELLS), skip)
                if merged_probe and not strokes_to_paint:
                    probe_color(color)
                    merged_probe = False
                if strokes_to_paint:
                    if merged_probe:
                        paint_one_stroke(color, [(0, 0, True)], lambda: None, False)
                    for key in paint_stats:
                        paint_stats[key].clear()

                    def learn_pace(flagged, bridged_count, color=color):
                        jumped = paint_stats["jumped"]
                        # A stroke whose first two cells both missed lost its
                        # press (the game ignored it), not its speed: leave it
                        # out of the drag count. A missed single cell or first
                        # cell alone is a jump miss (jump hold), not a lost
                        # press: counting those kept the click at ~50 ms at
                        # 144 FPS (1-3 per colour at any click length, 27-53 ms).
                        lost = [cells for cells in paint_stats["runs"]
                                if len(cells) >= 2 and cells[0] in jumped
                                and cells[0] in flagged and cells[1] in flagged]
                        lost_cells = {index for cells in lost for index in cells}
                        dropped = dropped_streaks(paint_stats["runs"], flagged) - lost_cells
                        dragged = paint_stats["dragged"] - lost_cells - dropped
                        drag_missed = len(flagged & dragged)
                        # Each wait is judged on the cells that wait it: a
                        # stroke's first cell waits the jump hold, a single
                        # cell waits the press.
                        starts = [cells[0] for cells in paint_stats["runs"]
                                  if len(cells) >= 2 and cells[0] in jumped]
                        singles = [cells[0] for cells in paint_stats["runs"]
                                   if len(cells) == 1 and cells[0] in jumped]
                        jump_missed = sum(1 for index in starts if index in flagged)
                        single_missed = sum(1 for index in singles if index in flagged)
                        changes = [pace.update(len(dragged), drag_missed,
                                               len(starts), jump_missed),
                                   pace.update_press(len(singles), single_missed)]
                        change = ", ".join(c for c in changes if c)
                        logger.info(
                            "Paint pace %s: dragged=%s missed=%s dropped=%s starts=%s "
                            "missed=%s singles=%s missed=%s lost_runs=%s lost_cells=%s "
                            "bridged=%s interval=%.2f hold=%.1f press=%.1f "
                            "rgb_frame=%.1f rgb_type=%.1f%s",
                            color, len(dragged), drag_missed, len(dropped), len(starts),
                            jump_missed, len(singles), single_missed, len(lost),
                            len(lost_cells), bridged_count, pace.interval, pace.hold,
                            pace.press, pace.rgb_frame, pace.rgb_type,
                            f" ({change})" if change else "")
                        state["learned_pace"] = pace.snapshot()

                    def check_chunk(chunk):
                        """Read a painted chunk once and learn the pace from it."""
                        cells = [row * width + column for stroke in chunk
                                 for column, row, new in stroke if new]
                        _teleport_and_settle(
                            backend, _audit_park(canvas_box(), backend, swatch, fields),
                            audit_settle_ms)
                        pixels = read_cells(cells)
                        flagged = {item["index"] for item in audit(
                            [(index, pixel, intended[index])
                             for index, pixel in zip(cells, pixels)],
                            measured_signatures, color_tolerance, baseline)
                            if accepted_variants.get(item["index"]) != tuple(item["sample"])}
                        for index, pixel in zip(cells, pixels):
                            if index not in flagged:
                                verified_look[index] = tuple(pixel)
                        return flagged

                    pending_strokes = list(strokes_to_paint)
                    chunk_size = PACE_TRADE_DRAG_CELLS
                    passed_cells = set()
                    while pending_strokes:
                        if baseline is None:
                            chunk, pending_strokes = pending_strokes, []
                        else:
                            chunk, pending_strokes = _split_strokes(
                                pending_strokes, chunk_size)
                        paint_strokes(color, chunk, mark_painted)
                        if not pending_strokes:
                            break
                        before = pace.snapshot()
                        learn_pace(check_chunk(chunk), 0)
                        passed_cells |= paint_stats["passed"]
                        for key in paint_stats:
                            paint_stats[key].clear()
                        chunk_size = (PACE_TRADE_DRAG_CELLS if pace.snapshot() != before
                                      else min(chunk_size * 2,
                                               PACE_CHUNK_MAX_SAMPLES * PACE_TRADE_DRAG_CELLS))
                    bridged = sorted((passed_cells | paint_stats["passed"])
                                     - set(indices) - {0})
                    bridged_all.update(bridged)
                    extra_reads = ([0] if merged_probe else []) + bridged

                    def on_first_scan(pixels, color=color, bridged=bridged,
                                      merged_probe=merged_probe):
                        # Bridged cells now show this colour: that is their
                        # "before" look for the colour that paints them later.
                        for index in bridged:
                            baseline[index] = pixels[index]
                        if merged_probe:
                            probe_from_scan(color, pixels[0])

                    def after_first_audit(flagged, bridged=bridged):
                        learn_pace(flagged, len(bridged))

                    unresolved = verify_color(color, indices, extra_reads,
                                              on_first_scan, after_first_audit)
                    if unresolved:
                        warn(f"Color {color}: {len(unresolved)} cells still look wrong "
                             "after repairs; the final check retries them.")
                    # Save only after the colour audit; never interrupt a drag.
                    save_state(checkpoint_path, state)
                total_ms = (time.perf_counter() - color_started) * 1000
                fixed_ms = 1000 * (color_time["rgb"] + color_time["audit"])
                logger.info("Color timing %s: total_ms=%.0f rgb_ms=%.0f audit_ms=%.0f "
                            "paint_ms=%.0f cells=%s", color, total_ms,
                            color_time["rgb"] * 1000, color_time["audit"] * 1000,
                            total_ms - fixed_ms, len(indices))
                eta_totals["paint"] += (total_ms - fixed_ms) / 1000
                run_timing["paint"] += (total_ms - fixed_ms) / 1000
                run_timing["rgb"] += color_time["rgb"]
                run_timing["audit"] += color_time["audit"]
                eta_totals["fixed"] += fixed_ms / 1000
                eta_totals["units"] += todo[position]
                eta_totals["colors"] += 1
                events.put({"type": "eta", "seconds": estimate_seconds_left(
                    eta_totals, sum(todo[position + 1:]), len(todo) - position - 1)})
            if probing:
                remember_signatures()
                save_state(checkpoint_path, state)
                events.put({"type": "color_probe_done", "total": probe["total"],
                            "measured": probe["measured"]})
        final_started = time.perf_counter()
        audit_summary = audit_run() if painted else None
        run_timing["final"] = time.perf_counter() - final_started
        logger.info("Run timing: paint=%.1fs rgb=%.1fs color_checks=%.1fs final_check=%.1fs",
                    run_timing["paint"], run_timing["rgb"], run_timing["audit"],
                    run_timing["final"])
        if audit_summary and audit_summary["remaining"]:
            warn(f"The final check still finds {len(audit_summary['remaining'])} "
                 "wrong cells after its repair round; they are listed in "
                 "paint_check.json in the painter's data folder.")
        if prepaint_complete:
            state["next_index"] = total
        state["restart_from_beginning"] = False
        # README: unresolved audit cells are reported as warnings (status line,
        # console, paint_check.json) and the run still completes.
        state["status"] = "finished"
        remember_signatures()
        if warnings:
            logger.warning("Paint run complete with %s warning(s); inspect paint_check.json",
                           len(warnings))
        else:
            logger.info(f"Paint complete: {total} cells done, audit passed")
        save_state(checkpoint_path, state)
        events.put({"type": "finished", "index": state["next_index"],
                    "warnings": list(warnings), "audit": audit_summary,
                    "timing": dict(run_timing)})
    except PaintInterrupted as exc:
        state["status"] = "paused"
        if baseline is not None:
            # The next start scans the canvas again, so next_index is now only
            # the count the overlay shows. Cells the mouse passed are not proof:
            # a drag the game dropped passes them too. Show the checked ones.
            state["next_index"] = min(state["next_index"], len(verified_look))
        logger.info("Paint paused at index=%s: %s", state["next_index"], exc)
        if probe["measured"]:
            remember_signatures()  # the resume measures only the missing colours
        save_state(checkpoint_path, state)
        events.put({"type": "stopped", "index": state["next_index"], "message": str(exc)})
    except Exception:
        state["status"] = "error"
        logger.exception("Unhandled paint error at index=%s", state.get("next_index"))
        save_state(checkpoint_path, state)
        raise
