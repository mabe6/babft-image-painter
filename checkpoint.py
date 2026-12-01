"""The saved state: calibration, image, progress and what the runs learned."""
from __future__ import annotations

import json
import os
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 6
CORNERS = ("top_left", "top_right", "bottom_right", "bottom_left")
STATUSES = {"idle", "running", "paused", "error", "finished"}
MERGE_STRENGTH_MAX = 20
# Optional overrides for painting.run_paint (tests or a hand-edited file):
# name -> (allowed types, lowest, highest). The app never writes them.
PAINT_OVERRIDES = {
    "color_tolerance": ((int,), 0, 64),
    "max_audit_rounds": ((int,), 0, 10),
    "audit_settle_ms": ((int,), 0, 1000),
    "rgb_input_delay_ms": ((int,), 1, 1000),
    "rgb_set_max_attempts": ((int,), 1, 10),
    "drag_event_interval_ms": ((int, float), 0.5, 100),
    "color_probe": ((bool,), False, True),
}


def default_state() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "top_left": None,
        "top_right": None,
        "bottom_right": None,
        "bottom_left": None,
        # Painting grid (cells across and down); the image is resized to it.
        "columns": 5,
        "rows": 5,
        "next_index": 0,
        "restart_from_beginning": False,
        "status": "idle",
        "image_path": None,
        "rgb_fields": [None, None, None],
        "rgb_swatch": None,
        "corner_offsets": {name: [0, 0] for name in CORNERS},
        # Roblox client area [left, top, right, bottom] when the points were
        # captured: a moved window shifts them, a resized one needs F5 again.
        "window_bounds": None,
        "transparent_background": [255, 255, 255],
        # Merge similar colours (fewer RGB entries = faster painting).
        "merge_colors": False,
        "merge_strength": 4,
        # Measured by the color probe on the top-left cell: [[typed, seen], ...]
        "color_probe": [],
        # Timings learned while painting (painting.PaintPace.snapshot()):
        # the next run starts from them instead of searching again.
        "learned_pace": None,
        "paint_settings": {},
        # Write a log file next to the saved state (off unless the user asks).
        "log_enabled": False,
        # Leave cells that are this transparent (or more) unpainted.
        "skip_transparent": False,
        "skip_transparent_percent": 100,
    }


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _valid_point(value: Any) -> bool:
    return isinstance(value, list) and len(value) == 2 and all(_is_int(item) for item in value)


def _valid_rgb(value: Any) -> bool:
    return (isinstance(value, list) and len(value) == 3
            and all(_is_int(item) and 0 <= item <= 255 for item in value))


def _valid_offset(value: Any) -> bool:
    return _valid_point(value) and all(-500 <= item <= 500 for item in value)


def _clean_paint_settings(settings: Any) -> dict[str, Any]:
    if not isinstance(settings, dict):
        return {}
    clean = {}
    for name, (types, low, high) in PAINT_OVERRIDES.items():
        value = settings.get(name)
        if (isinstance(value, types) and (bool in types or not isinstance(value, bool))
                and low <= value <= high):
            clean[name] = value
    return clean


def _migrate(raw: dict[str, Any]) -> dict[str, Any]:
    state = default_state()
    for key in state:
        if key in raw and key not in {"schema_version", "status"}:
            state[key] = deepcopy(raw[key])
    version = raw.get("schema_version")
    if version not in {4, 5, SCHEMA_VERSION}:
        # Before schema 4 next_index was a row-major position and corners were
        # block centres: start from the first cell and calibrate again.
        state["next_index"] = 0
        for name in CORNERS:
            state[name] = None
    if version != SCHEMA_VERSION:
        # Every tuning value is learned or built in now; old saved settings
        # (e.g. the former colour tolerance 22) must not override them.
        state["paint_settings"] = {}
    if "fast_mode" in raw:
        # Schema 5 "Fast mode" painted a merged copy saved next to the state;
        # the merge now happens in memory from the original image.
        original = raw.get("fast_mode_previous_image")
        if raw.get("fast_mode") and isinstance(original, str) and Path(original).is_file():
            state["image_path"] = original
        threshold = raw.get("fast_mode_threshold", 4)
        state["merge_strength"] = (min(MERGE_STRENGTH_MAX, threshold)
                                   if _is_int(threshold) and threshold > 0 else 4)
        state["merge_colors"] = bool(raw.get("fast_mode")) and threshold != 0
    state["schema_version"] = SCHEMA_VERSION
    if not isinstance(state["corner_offsets"], dict):
        state["corner_offsets"] = {}
    state["corner_offsets"] = {
        name: (list(state["corner_offsets"][name])
               if _valid_offset(state["corner_offsets"].get(name)) else [0, 0])
        for name in CORNERS}
    if state["rgb_fields"] is None:
        state["rgb_fields"] = [None, None, None]
    state["restart_from_beginning"] = bool(state.get("restart_from_beginning", False))
    state["merge_colors"] = bool(state["merge_colors"])
    if not (_is_int(state["merge_strength"])
            and 1 <= state["merge_strength"] <= MERGE_STRENGTH_MAX):
        state["merge_strength"] = 4
    state["paint_settings"] = _clean_paint_settings(state["paint_settings"])
    status = raw.get("status", "idle")
    state["status"] = status if status in STATUSES else "idle"
    if version not in {4, 5, SCHEMA_VERSION}:
        state["status"] = "idle"
    return state


def _validate_state(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("checkpoint must contain a JSON object")
    state = _migrate(value)
    if not _is_int(state["columns"]) or state["columns"] < 1:
        raise ValueError("invalid columns")
    if not _is_int(state["rows"]) or state["rows"] < 1:
        raise ValueError("invalid rows")
    for name in CORNERS:
        if state[name] is not None and not _valid_point(state[name]):
            raise ValueError(f"invalid {name} point")
    if not isinstance(state["rgb_fields"], list) or len(state["rgb_fields"]) != 3:
        raise ValueError("invalid RGB fields")
    if any(point is not None and not _valid_point(point) for point in state["rgb_fields"]):
        raise ValueError("invalid RGB field point")
    if state["rgb_swatch"] is not None and not _valid_point(state["rgb_swatch"]):
        raise ValueError("invalid RGB swatch point")
    total = state["columns"] * state["rows"]
    if not _is_int(state["next_index"]) or not 0 <= state["next_index"] <= total:
        raise ValueError("invalid next_index")
    state["log_enabled"] = state["log_enabled"] is True
    state["skip_transparent"] = state["skip_transparent"] is True
    percent = state["skip_transparent_percent"]
    if not _is_int(percent) or not 1 <= percent <= 100:
        state["skip_transparent_percent"] = 100
    if state["image_path"] is not None and not isinstance(state["image_path"], str):
        raise ValueError("invalid image path")
    if not _valid_rgb(state["transparent_background"]):
        raise ValueError("invalid transparent background")
    bounds = state["window_bounds"]
    if bounds is not None and not (
            isinstance(bounds, list) and len(bounds) == 4
            and all(_is_int(item) for item in bounds)
            and bounds[0] < bounds[2] and bounds[1] < bounds[3]):
        state["window_bounds"] = None
    probe = state["color_probe"]
    if (not isinstance(probe, list)
            or any(not isinstance(entry, list) or len(entry) != 2
                   or not all(_valid_rgb(rgb) for rgb in entry) for entry in probe)):
        state["color_probe"] = []
    pace = state["learned_pace"]
    if pace is not None and not (
            isinstance(pace, dict)
            and all(isinstance(pace.get(key), (int, float))
                    and not isinstance(pace.get(key), bool)
                    and 0 <= pace[key] <= 100
                    for key in ("interval", "hold", "press", "rgb_frame"))
            and isinstance(pace.get("learning", []), list)):
        state["learned_pace"] = None
    elif pace is not None and "rgb_type" in pace and not (
            isinstance(pace["rgb_type"], (int, float))
            and not isinstance(pace["rgb_type"], bool) and 0 <= pace["rgb_type"] <= 100):
        # Added later: a bad value is relearned, the rest is kept.
        del pace["rgb_type"]
    if isinstance(pace, dict) and "floors" in pace and not (
            isinstance(pace["floors"], dict)
            and all(isinstance(value, (int, float)) and not isinstance(value, bool)
                    and 0 <= value <= 100 for value in pace["floors"].values())):
        del pace["floors"]
    return state


def load_state(path: Path) -> tuple[dict[str, Any], str | None]:
    """The saved state, or a fresh one plus a message if the file is unusable."""
    if not path.exists():
        return default_state(), None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return _validate_state(raw), None
    except (OSError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return default_state(), f"checkpoint recovery: {exc}"


def save_state(path: Path, state: dict[str, Any]) -> None:
    """Write the state atomically (a crash never leaves half a file)."""
    validated = _validate_state(state)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(validated, handle, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
    except BaseException:
        try:
            os.unlink(temporary_name)
        except FileNotFoundError:
            pass
        raise
