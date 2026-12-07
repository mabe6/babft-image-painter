import ctypes
import json
import logging
import os
import queue
import sys
import tempfile
import time
import tkinter as tk
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

from PIL import Image

from babft_image_painter.app import (ERROR_COLOR, MAX_GRID, OK_COLOR, WARN_COLOR, PainterApp,
                                     data_dir, migrate_old_state)
from babft_image_painter.checkpoint import load_state
from babft_image_painter.tests.test_corners import corners_of, grabber, scene
from babft_image_painter.tests.test_paint_run import FakeBackend
from babft_image_painter.windows import enable_dpi_awareness, overlay_flags

CORNERS = dict(top_left=[10, 20], top_right=[110, 20], bottom_right=[110, 120],
               bottom_left=[10, 120])
PANEL = dict(rgb_fields=[[200, 300], [200, 330], [200, 360]], rgb_swatch=[300, 400])


@unittest.skipUnless(hasattr(ctypes, "WinDLL"), "needs Windows")
class GuiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        enable_dpi_awareness()

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.folder = Path(self.temp.name)
        self.root = tk.Tk()
        self.root.geometry("+40+40")
        self.app = PainterApp(self.root, self.folder / "state.json", hotkeys=False)
        self.app.warn_delay_ms = 0  # the yellow-warning wait has its own tests
        self.root.update()

    def tearDown(self):
        try:
            self.app.close()
        except tk.TclError:
            pass
        self.temp.cleanup()

    def image(self, name, size, colors=((255, 0, 0), (0, 255, 0))):
        path = self.folder / name
        image = Image.new("RGB", size)
        image.putdata([colors[index % len(colors)] for index in range(size[0] * size[1])])
        image.save(path)
        return path

    def load(self, path):
        with patch("babft_image_painter.app.filedialog.askopenfilename",
                   return_value=str(path)):
            self.app.load_image()

    def drain(self):
        while True:
            try:
                self.app._handle_event(self.app.events.get_nowait())
            except queue.Empty:
                return

    def f5(self, point, title="Roblox"):
        self.app._handle_event({"type": "hotkey", "key": "f5", "point": point,
                                "foreground": (123, title)})

    # ------------------------------------------------- skip transparent

    def rgba_image(self, name, alphas):
        path = self.folder / name
        image = Image.new("RGBA", (len(alphas), 1))
        for x, alpha in enumerate(alphas):
            image.putpixel((x, 0), (200, 30, 30, alpha))
        image.save(path)
        return path

    def test_skipping_transparent_pixels_replaces_the_fill_color_controls(self):
        self.load(self.rgba_image("logo.png", [255, 0, 0, 255]))
        self.assertEqual(str(self.app.background_button.cget("state")), "normal")
        self.assertEqual(str(self.app.skip_spin.cget("state")), "disabled")
        self.app.skip_var.set(True)
        self.app._commit_skip()
        self.assertTrue(self.app.state["skip_transparent"])
        self.assertEqual(str(self.app.background_button.cget("state")), "disabled")
        self.assertEqual(str(self.app.skip_spin.cget("state")), "normal")
        self.assertEqual(self.app._skip_cells(), {1, 2})
        self.assertIn("2 skipped", self.app.image_var.get())
        self.app.skip_var.set(False)
        self.app._commit_skip()
        self.assertEqual(self.app._skip_cells(), frozenset())
        self.assertEqual(str(self.app.background_button.cget("state")), "normal")

    def test_the_percentage_changes_what_is_skipped_and_bad_input_is_refused(self):
        self.load(self.rgba_image("fade.png", [255, 0, 100, 255]))
        self.app.skip_var.set(True)
        self.app._commit_skip()
        self.assertEqual(self.app._skip_cells(), {1})
        self.app.skip_percent_var.set("50")
        self.app._commit_skip()
        self.assertEqual(self.app._skip_cells(), {1, 2})
        self.app.skip_percent_var.set("0")
        self.app._commit_skip()
        self.assertEqual(self.app.state["skip_transparent_percent"], 50)
        self.assertEqual(self.app.skip_percent_var.get(), "50")

    # ------------------------------------------------- log file and errors

    def test_the_log_file_is_off_until_the_box_is_ticked(self):
        self.assertFalse(self.app.state["log_enabled"])
        self.assertFalse((self.folder / "painter.log").exists())
        self.app.log_var.set(True)
        self.app._toggle_log()
        logger = logging.getLogger("babft_painter")
        logger.info("hello from the test")
        self.assertTrue((self.folder / "painter.log").exists())
        self.assertTrue(self.app.state["log_enabled"])
        self.app.log_var.set(False)
        self.app._toggle_log()
        size = (self.folder / "painter.log").stat().st_size
        logger.info("this line must not be written")
        self.assertEqual((self.folder / "painter.log").stat().st_size, size)
        self.assertFalse(self.app.state["log_enabled"])

    def test_problems_show_red_on_the_overlay_and_normal_messages_green(self):
        shown = []
        with patch.object(self.app.overlay, "show",
                          side_effect=lambda text, color="", **kw: shown.append((text, color))):
            self.app._status("Ready")
            self.app._handle_event({"type": "error", "message": "boom"})
            self.app._handle_event({"type": "stopped", "message": "Paused"})
            self.app._handle_event({"type": "stopped",
                                    "message": "Paused — Roblox lost focus"})
        self.assertEqual(shown[0][1], OK_COLOR)
        self.assertEqual(shown[1][1], ERROR_COLOR)
        self.assertIn("tick “Save log file”", shown[1][0])
        self.assertEqual(shown[2][1], OK_COLOR)
        self.assertEqual(shown[3][1], ERROR_COLOR)

    def test_the_data_folder_is_one_folder_in_appdata_and_old_state_is_copied(self):
        with patch.dict(os.environ, {"APPDATA": str(self.folder)}, clear=False):
            os.environ.pop("BABFT_PAINTER_DATA", None)
            self.assertEqual(data_dir(), self.folder / "BABFT Image Painter")
        with patch.dict(os.environ, {"BABFT_PAINTER_DATA": str(self.folder / "x")}):
            self.assertEqual(data_dir(), self.folder / "x")
        old = self.folder / "old"
        (old / "state").mkdir(parents=True)
        (old / "state" / "movement_state.json").write_text("{}", encoding="utf-8")
        data = self.folder / "new"
        with patch("babft_image_painter.app.app_dir", return_value=old):
            migrate_old_state(data)
            (data / "movement_state.json").write_text("kept", encoding="utf-8")
            migrate_old_state(data)
        self.assertEqual((data / "movement_state.json").read_text(encoding="utf-8"), "kept")

    # ----------------------------------------------------------- calibration

    def test_f5_sequence_fills_all_eight_points(self):
        points = [(10, 20), (110, 20), (110, 120), (10, 120), (200, 30), (200, 60),
                  (200, 90), (400, 200)]
        self.assertEqual(self.app.calibrate_button.cget("text"),
                         "Calibrate missing points — F5")
        self.app.arm_calibration()
        for point in points:
            self.f5(point, title="Other")
        self.assertEqual(self.app.state["top_left"], [10, 20])
        self.assertEqual(self.app.state["bottom_left"], [10, 120])
        self.assertEqual(self.app.state["rgb_fields"], [[200, 30], [200, 60], [200, 90]])
        self.assertEqual(self.app.state["rgb_swatch"], [400, 200])
        self.assertEqual(self.app.point_vars["rgb_b"].get(), "200, 90")
        self.assertEqual(self.app.point_vars["rgb_swatch"].get(), "400, 200")
        self.assertIsNone(self.app.calibration.pending)
        self.assertEqual(self.app.calibrate_button.cget("text"), "Recalibrate all points")
        saved = json.loads(self.app.state_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["top_right"], [110, 20])

    def test_calibrate_arms_only_missing_points_then_all_when_complete(self):
        self.app.state["top_left"] = [10, 20]
        self.app.state["rgb_fields"][0] = [200, 30]
        self.app.arm_calibration()
        pending = []
        while self.app.calibration.pending:
            pending.append(self.app.calibration.pending)
            self.f5((100, 100), title="Other")
        self.assertEqual(pending, ["top_right", "bottom_right", "bottom_left",
                                   "rgb_g", "rgb_b", "rgb_swatch"])
        self.app.arm_calibration()
        self.assertEqual(self.app.calibration.pending, "top_left")

    def test_f5_after_a_complete_calibration_changes_nothing(self):
        self.app.state.update(CORNERS, **PANEL)
        self.f5((1, 1))
        self.assertEqual(self.app.state["top_left"], [10, 20])
        self.assertIn("Calibration is complete", self.app.status_var.get())

    def test_set_redoes_one_point_with_any_window_focused(self):
        self.app.arm_calibration("rgb_r")
        self.f5((7, 8), title="Other application")
        self.assertEqual(self.app.state["rgb_fields"][0], [7, 8])
        self.assertIsNone(self.app.calibration.pending)
        self.assertIsNone(self.app.state["window_bounds"])

    def test_f5_in_roblox_records_the_window_for_later_moves(self):
        with patch("babft_image_painter.app.client_screen_bounds",
                   return_value=(0, 0, 800, 600)):
            self.app.arm_calibration("top_left")
            self.f5((10, 20))
        self.assertEqual(self.app.state["window_bounds"], [0, 0, 800, 600])

    def test_a_moved_window_shifts_the_calibration(self):
        self.app.state.update(CORNERS, **PANEL, window_bounds=[0, 0, 800, 600])
        note = self.app._follow_window([10, -5, 810, 595])
        self.assertIn("+10, -5", note)
        self.assertEqual(self.app.state["top_left"], [20, 15])
        self.assertEqual(self.app.state["rgb_fields"][2], [210, 355])
        self.assertEqual(self.app.state["rgb_swatch"], [310, 395])
        self.assertEqual(self.app.point_vars["top_left"].get(), "20, 15")
        self.assertEqual(load_state(self.app.state_path)[0]["top_left"], [20, 15])
        self.assertIsNone(self.app._follow_window([10, -5, 810, 595]))

    def test_a_resized_window_needs_a_new_calibration(self):
        self.app.state.update(CORNERS, **PANEL, window_bounds=[0, 0, 800, 600])
        with self.assertRaisesRegex(ValueError, "changed size"):
            self.app._follow_window([0, 0, 1024, 768])
        self.assertEqual(self.app.state["top_left"], [10, 20])

    def test_corner_offsets_move_the_grid_and_bad_values_are_restored(self):
        self.app.state.update(CORNERS, columns=2, rows=2)
        self.app.offsets_open.set(True)
        self.app._show_offsets()
        self.app.corner_offset_vars["top_left"][0].set("-2")
        self.app.corner_offset_vars["top_left"][1].set("3")
        self.assertEqual(self.app.state["corner_offsets"]["top_left"], [-2, 3])
        self.assertEqual(self.app._canvas_points()[0], (8, 23))
        self.app.corner_offset_vars["top_left"][0].set("abc")
        self.app._offsets_changed(restore=True)
        self.assertEqual(self.app.corner_offset_vars["top_left"][0].get(), "-2")

    def test_f7_cancels_calibration_and_never_starts_painting(self):
        self.app.arm_calibration()
        self.app._handle_event({"type": "hotkey", "key": "f7", "foreground": (123, "Roblox")})
        self.assertIsNone(self.app.calibration.pending)
        self.assertTrue(self.app.stop_event.is_set())
        self.assertIsNone(self.app.worker)
        self.assertTrue(self.app.state["restart_from_beginning"])

    # ----------------------------------------------------------------- image

    def test_a_new_image_sets_the_grid_and_clears_the_previous_run(self):
        self.app.state.update(next_index=3, status="paused", restart_from_beginning=True)
        self.app.cancel_requested = True
        self.app.stop_event.set()
        self.load(self.image("small.png", (4, 3)))
        state = self.app.state
        self.assertEqual((state["columns"], state["rows"]), (4, 3))
        self.assertEqual((state["next_index"], state["status"]), (0, "idle"))
        self.assertFalse(state["restart_from_beginning"])
        self.assertFalse(self.app.cancel_requested)
        self.assertFalse(self.app.stop_event.is_set())
        self.assertIn("small.png", self.app.image_var.get())
        self.assertEqual(self.app.colors_var.get(), "2 colors")

    def test_the_grid_is_always_the_image_size_and_only_shown(self):
        self.load(self.image("wide.png", (20, 10)))
        self.assertEqual((self.app.state["columns"], self.app.state["rows"]), (20, 10))
        self.assertIn("20 × 10", self.app.image_var.get())
        self.assertFalse(hasattr(self.app, "columns_var"))  # nothing to edit

    def test_an_image_bigger_than_a_canvas_is_refused(self):
        self.load(self.image("small.png", (8, 8)))
        with patch("babft_image_painter.app.messagebox.showerror") as error:
            self.load(self.image("photo.png", (MAX_GRID + 1, 50)))
        self.assertIn("resize it", error.call_args[0][1])
        self.assertIn("small.png", self.app.state["image_path"])

    def test_a_grid_saved_by_hand_is_set_back_to_the_image_size(self):
        self.load(self.image("small.png", (8, 6)))
        self.app.state.update(columns=40, rows=30, next_index=5)
        self.app._match_grid_to_image()
        self.assertEqual((self.app.state["columns"], self.app.state["rows"]), (8, 6))
        self.assertEqual(self.app.state["next_index"], 0)

    def test_merging_colors_reports_the_count_and_restarts_progress(self):
        colors = [(100 + offset, 100, 100) for offset in range(6)] + [(10, 200, 10)]
        self.load(self.image("shades.png", (7, 1), colors))
        self.assertEqual(str(self.app.strength_spin.cget("state")), "disabled")
        self.app.state["next_index"] = 4
        self.app.merge_var.set(True)
        self.app._commit_merge()
        self.assertTrue(self.app.state["merge_colors"])
        self.assertEqual(self.app.state["next_index"], 0)
        self.assertEqual(str(self.app.strength_spin.cget("state")), "normal")
        before, after = (int(part.split()[0]) for part
                         in self.app.colors_var.get().split("→"))
        self.assertEqual(before, 7)
        self.assertLess(after, 7)
        self.app.strength_var.set("99")
        self.app._commit_merge()
        self.assertEqual(self.app.strength_var.get(), "4")

    def test_changing_the_transparent_color_keeps_progress(self):
        self.load(self.image("small.png", (4, 3)))
        self.app.state.update(next_index=5, status="paused")
        with patch("babft_image_painter.app.colorchooser.askcolor",
                   return_value=((1, 2, 3), "#010203")):
            self.app._choose_background()
        self.assertEqual(self.app.state["transparent_background"], [1, 2, 3])
        self.assertEqual(self.app.state["next_index"], 5)
        self.assertEqual(self.app.background_var.get(), "RGB 1, 2, 3")

    def test_relearn_forgets_the_learned_speed(self):
        self.app.state["learned_pace"] = {"interval": 2.8, "hold": 4.0, "press": 57.3,
                                          "rgb_frame": 23.0, "learning": []}
        self.app._refresh_all()
        self.assertIn("2.8 ms/px", self.app.pace_var.get())
        self.app.relearn_pace()
        self.assertIsNone(self.app.state["learned_pace"])
        self.assertIn("not learned", self.app.pace_var.get())

    # ---------------------------------------------------------- grid preview

    def test_grid_preview_draws_targets_and_one_first_cell_marker(self):
        self.app.state.update(CORNERS, columns=4, rows=3)
        self.app.toggle_grid_preview()
        self.root.update()
        canvas = self.app.grid_overlay.canvas
        self.assertTrue(self.app.grid_overlay.visible)
        self.assertGreater(len(canvas.find_all()), 4 * 3)
        polygons = [item for item in canvas.find_all() if canvas.type(item) == "polygon"]
        self.assertEqual(len(polygons), 1)
        self.assertEqual(canvas.itemcget(polygons[0], "outline"), "#39ff14")
        self.app.toggle_grid_preview()
        self.assertFalse(self.app.grid_overlay.visible)

    def test_grid_preview_dots_show_the_colors_that_will_be_painted(self):
        path = self.image("two.png", (2, 1))
        self.app.state.update(CORNERS, image_path=str(path), columns=2, rows=1)
        self.app.toggle_grid_preview()
        self.root.update()
        canvas = self.app.grid_overlay.canvas
        dots = [item for item in canvas.find_all() if canvas.type(item) == "oval"]
        self.assertEqual({canvas.itemcget(item, "fill") for item in dots},
                         {"#ff0000", "#00ff00"})

    def test_grid_preview_needs_the_corners_and_stays_off_while_painting(self):
        self.app.toggle_grid_preview()
        self.assertFalse(self.app.grid_overlay.visible)
        self.app.state.update(CORNERS)
        self.app.running_event.set()
        try:
            self.app._handle_event({"type": "hotkey", "key": "f8",
                                    "foreground": (1, "Roblox")})
            self.assertFalse(self.app.grid_overlay.visible)
            self.assertIn("off while painting", self.app.status_var.get())
        finally:
            self.app.running_event.clear()

    # --------------------------------------------------------------- painting

    def test_f6_outside_roblox_only_asks_to_switch(self):
        self.app.toggle_paint((5, "Notepad"))
        self.assertIsNone(self.app.worker)
        self.assertIn("Switch to Roblox", self.app.status_var.get())

    def test_f6_needs_every_calibration_point(self):
        # Without the color preview a mistyped color would go unnoticed.
        self.app.state.update(CORNERS, rgb_fields=PANEL["rgb_fields"])
        self.load(self.image("small.png", (4, 3)))
        with patch("babft_image_painter.app.client_screen_bounds",
                   return_value=(0, 0, 800, 600)):
            self.app.toggle_paint((9, "Roblox"))
        self.assertIsNone(self.app.worker)
        self.assertIn("missing: Color preview", self.app.status_var.get())
        self.assertEqual(self.app.state["status"], "idle")

    def start_with_corners(self, size, corners):
        self.app.backend = FakeBackend()
        self.app.backend.area_reach = 1000
        self.app.state.update(corners, **PANEL)
        self.app.state["paint_settings"] = {"color_probe": False}
        self.load(self.image("shape.png", size))
        with patch("babft_image_painter.app.client_screen_bounds",
                   return_value=(0, 0, 800, 600)), \
                patch("babft_image_painter.app.exact_pointer_motion",
                      return_value=nullcontext()):
            self.app.toggle_paint((9, "Roblox"))

    def test_cells_that_are_not_square_warn_in_yellow_then_start_anyway(self):
        self.app.warn_delay_ms = 150
        shown = []
        original = self.app.overlay.show
        with patch.object(self.app.overlay, "show",
                          side_effect=lambda text, color="", **kw: (
                              shown.append((text, color)), original(text, color=color, **kw))):
            # 100 x 100 px canvas, 4 x 3 cells: 25 x 33 px cells, not square.
            self.start_with_corners((4, 3), CORNERS)
            self.assertIsNone(self.app.worker)
            self.assertIn("Cells not square", shown[-1][0])
            self.assertEqual(shown[-1][1], WARN_COLOR)
            with patch("babft_image_painter.app.client_screen_bounds",
                       return_value=(0, 0, 800, 600)), \
                    patch("babft_image_painter.app.exact_pointer_motion",
                          return_value=nullcontext()):
                deadline = time.monotonic() + 20
                while (self.app.worker is None or self.app._busy()) \
                        and time.monotonic() < deadline:
                    self.root.update()
                    time.sleep(.01)
        self.drain()
        self.assertEqual(self.app.state["status"], "finished")

    def test_square_cells_start_at_once_and_f6_cancels_the_wait(self):
        self.app.warn_delay_ms = 5000
        self.start_with_corners((4, 4), CORNERS)  # 25 x 25 px cells
        self.assertIsNotNone(self.app.worker)
        self.app.stop_event.set()
        self.app.worker.join(20)
        self.drain()
        self.app.worker = None
        self.app.running_event.clear()
        self.app.state.update(next_index=0, status="idle")
        self.start_with_corners((4, 3), CORNERS)
        self.assertIsNotNone(self.app.pending_start)
        self.app.toggle_paint((9, "Roblox"))
        self.assertIsNone(self.app.pending_start)
        self.assertIn("Start cancelled", self.app.status_var.get())

    def test_a_whole_run_from_f6_to_finished(self):
        backend = FakeBackend()
        backend.area_reach = 1000  # cells here are far wider than the fake's default
        self.app.backend = backend
        self.app.state.update(CORNERS, **PANEL)
        self.app.state["paint_settings"] = {"color_probe": False}
        self.load(self.image("small.png", (4, 3)))
        self.app.state.update(CORNERS)
        self.app.toggle_grid_preview()
        with patch("babft_image_painter.app.client_screen_bounds",
                   return_value=(0, 0, 800, 600)), \
                patch("babft_image_painter.app.exact_pointer_motion",
                      return_value=nullcontext()):
            self.app._handle_event({"type": "hotkey", "key": "f6", "action": "start",
                                    "foreground": (9, "Roblox")})
            self.assertFalse(self.app.grid_overlay.visible)
            self.assertEqual(str(self.app.load_button.cget("state")), "disabled")
            deadline = time.monotonic() + 20
            while self.app._busy() and time.monotonic() < deadline:
                self.root.update()
                time.sleep(.01)
            self.root.update()
        self.drain()
        self.assertEqual(self.app.state["status"], "finished")
        self.assertEqual(self.app.state["next_index"], 12)
        self.assertEqual(self.app.state["window_bounds"], [0, 0, 800, 600])
        self.assertIsNotNone(self.app.state["learned_pace"])
        self.assertIn("Finished in", self.app.status_var.get())
        self.assertEqual(str(self.app.load_button.cget("state")), "normal")
        self.assertEqual(len(backend.painted), 12)
        saved, _ = load_state(self.app.state_path)
        self.assertEqual(saved["status"], "finished")

    def test_worker_setup_error_cannot_leave_the_state_running(self):
        snapshot = dict(self.app.state, status="running")
        with patch("babft_image_painter.app.exact_pointer_motion",
                   return_value=nullcontext()), \
                patch("babft_image_painter.app.run_paint",
                      side_effect=RuntimeError("setup failed")):
            self.app._paint_worker(snapshot, None, None)
        self.drain()
        self.assertEqual(self.app.state["status"], "error")
        self.assertIn("setup failed", self.app.status_var.get())
        self.assertEqual(load_state(self.app.state_path)[0]["status"], "error")

    def test_a_paused_color_entry_is_shown_as_a_pause(self):
        self.app.state.update(columns=4, rows=5, image_path="sample.png")
        self.app._handle_event({"type": "stopped", "index": 7,
                                "message": "Paused — color (1, 2, 3) could not be set"})
        self.assertEqual(self.app.state["status"], "paused")
        self.assertEqual(self.app.state["next_index"], 7)
        self.assertIn("could not be set", self.app.status_var.get())

    def test_progress_is_shown_in_the_overlay(self):
        self.app.state.update(columns=4, rows=5, image_path="sample.png", status="running")
        self.app._handle_event({"type": "painted", "index": 9})
        self.assertIn("50.0%", self.app.overlay.last_message)
        self.assertIn("10 / 20", self.app.overlay.last_message)

    def test_the_overlay_counts_down_the_workers_time_left_estimate(self):
        self.app.state.update(columns=10, rows=10, image_path="sample.png", status="running")
        self.app.running_event.set()
        clock = "babft_image_painter.app.time.monotonic"
        try:
            self.app._handle_event({"type": "painted", "index": 19})
            self.assertIn("estimating", self.app.overlay.last_message)
            with patch(clock, return_value=1000.0):
                self.app._handle_event({"type": "eta", "seconds": 180})
            self.assertIn("~3:00 left", self.app.overlay.last_message)
            with patch(clock, return_value=1030.0):
                self.app._handle_event({"type": "painted", "index": 39})
            self.assertIn("~2:30 left", self.app.overlay.last_message)
            with patch(clock, return_value=2000.0):
                # Overdue: it waits for the next estimate instead of showing 0:00.
                self.app._handle_event({"type": "painted", "index": 49})
            self.assertIn("~0:01 left", self.app.overlay.last_message)
        finally:
            self.app.running_event.clear()
        self.app._handle_event({"type": "painted", "index": 59})
        self.assertNotIn("left", self.app.overlay.last_message)

    def test_the_countdown_moves_between_worker_events(self):
        self.app.state.update(columns=10, rows=10, image_path="sample.png", status="running")
        self.app.running_event.set()
        clock = "babft_image_painter.app.time.monotonic"
        try:
            with patch(clock, return_value=1000.0):
                self.app._handle_event({"type": "eta", "seconds": 180})
            self.assertIn("~3:00 left", self.app.overlay.last_message)
            # No events while a colour is typed: the timer still redraws it.
            with patch(clock, return_value=1005.5):
                self.app._refresh_progress()
            self.assertIn("~2:54 left", self.app.overlay.last_message)
            with patch(clock, return_value=1005.6), \
                    patch.object(self.app.overlay, "show") as show:
                self.app._refresh_progress()  # too soon
                show.assert_not_called()
            with patch(clock, return_value=1005.8), \
                    patch.object(self.app.overlay, "show") as show:
                self.app._refresh_progress()  # same text: nothing to redraw
                show.assert_not_called()
            self.app._status("Paused")  # not a progress line: left alone
            with patch(clock, return_value=1010.0):
                self.app._refresh_progress()
            self.assertEqual("Paused", self.app.overlay.last_message)
        finally:
            self.app.running_event.clear()

    def test_before_the_first_estimate_the_cell_pace_is_shown(self):
        self.app.state.update(columns=10, rows=10, image_path="sample.png", status="running")
        self.app.running_event.set()
        clock = "babft_image_painter.app.time.monotonic"
        try:
            with patch(clock, return_value=1000.0):
                self.app._handle_event({"type": "painted", "index": 9})  # 10 already right
            with patch(clock, return_value=1005.0):
                self.app._handle_event({"type": "progress", "shown": 20})
            self.assertIn("estimating", self.app.overlay.last_message)  # too early
            with patch(clock, return_value=1020.0):
                self.app._handle_event({"type": "progress", "shown": 30})
            # 20 cells in 20 s; 70 cells left.
            self.assertIn("~1:10 left", self.app.overlay.last_message)
            with patch(clock, return_value=1021.0):
                self.app._handle_event({"type": "eta", "seconds": 300})
            self.assertIn("~5:00 left", self.app.overlay.last_message)
        finally:
            self.app.running_event.clear()

    def test_the_overlay_follows_a_long_drag_while_it_runs(self):
        self.app.state.update(columns=10, rows=10, image_path="sample.png",
                              status="running", next_index=10)
        self.app.running_event.set()
        try:
            self.app._handle_event({"type": "progress", "shown": 64})
            self.assertIn("64 / 100", self.app.overlay.last_message)
            self.assertIn("F6 pause", self.app.overlay.last_message)
        finally:
            self.app.running_event.clear()
        # After the run only the saved count is shown.
        self.app._status("Paused", progress=True)
        self.assertIn("10 / 100", self.app.overlay.last_message)

    def test_a_finished_run_offers_f6_start_again(self):
        self.app.state.update(columns=2, rows=2, image_path="sample.png", status="running")
        self.app.running_event.set()
        self.app.run_started = time.monotonic()
        self.app._handle_event({"type": "finished", "index": 4, "audit": {}})
        self.assertIn("F6 pause", self.app.overlay.last_message)  # still running here
        self.app._handle_event({"type": "worker_done", "index": 4, "status": "finished"})
        message = self.app.overlay.last_message
        self.assertIn("Finished in", message)
        self.assertIn("F6 start (in Roblox)", message)
        self.assertNotIn("F6 pause", message)

    def test_a_run_that_began_from_the_beginning_is_resumed_not_restarted(self):
        # F7 sets the flag; once a run has begun from the beginning (and was
        # paused or finished) the next F6 continues instead of starting over.
        self.app.state.update(columns=2, rows=2, image_path="sample.png", status="running",
                              restart_from_beginning=True)
        self.app.running_event.set()
        self.app.run_started = time.monotonic()
        self.app._handle_event({"type": "worker_done", "index": 2, "status": "paused",
                                "restart_from_beginning": False})
        self.assertFalse(self.app.state["restart_from_beginning"])

    def test_the_progress_overlay_grows_with_long_messages(self):
        self.app.overlay.show("short")
        self.assertEqual(self.app.overlay.size, (420, 72))
        self.app.overlay.show("● 50.0%  ·  3,200 / 6,400  ·  ~1:02:03 left\n"
                              "Repairing 1,234 cells of color (255, 238, 102) (round 3)…"
                              "  |  F6 pause  ·  F7 stop\nthird line")
        self.root.update_idletasks()
        width, height = self.app.overlay.size
        self.assertGreater(width, 420)
        self.assertGreater(height, 72)
        self.assertEqual(int(self.app.overlay.canvas.cget("width")), width)

    def test_unexpected_window_errors_are_reported(self):
        with self.assertLogs("babft_painter.app", level="ERROR"):
            self.app._report_error(ValueError, ValueError("boom"), None)
        self.assertIn("boom", self.app.status_var.get())

    def test_window_is_compact(self):
        self.root.update_idletasks()
        self.assertLessEqual(self.root.winfo_height(), 700)
        self.assertLessEqual(self.root.winfo_width(), 720)

    @unittest.skipUnless(sys.platform == "win32", "Windows window styles")
    def test_overlays_are_layered_click_through_and_never_activate(self):
        self.app._status("● 40%  ·  16 / 40\nPainting")
        self.app.state.update(CORNERS, columns=4, rows=3)
        self.app.toggle_grid_preview()
        self.root.update()
        for hwnd in (self.app.overlay.hwnd, self.app.grid_overlay.hwnd):
            flags = overlay_flags(hwnd)
            self.assertEqual(flags & (0x80000 | 0x20 | 0x08000000),
                             0x80000 | 0x20 | 0x08000000)

    # ------------------------------------------------ auto-correct corners

    CANVAS_BOX = (200, 150, 620, 480)

    def set_rough_corners(self):
        truth = corners_of(self.CANVAS_BOX)
        rough = [[x + dx, y + dy] for (x, y), (dx, dy)
                 in zip(truth, [(-5, 4), (6, -5), (4, 6), (-6, -3)])]
        for name, point in zip(("top_left", "top_right", "bottom_right", "bottom_left"), rough):
            self.app.state[name] = point
        return truth, rough

    def test_auto_correct_moves_the_corners_onto_the_canvas_edges(self):
        truth, _rough = self.set_rough_corners()
        self.app.state["corner_offsets"]["top_left"] = [2, 1]
        self.app.grab_screen = grabber(scene(self.CANVAS_BOX))

        self.app.auto_correct_corners()

        for name, point in zip(("top_left", "top_right", "bottom_right", "bottom_left"), truth):
            self.assertEqual(self.app.state[name], list(point))
        self.assertTrue(all(offset == [0, 0]
                            for offset in self.app.state["corner_offsets"].values()))
        self.assertIn("Corners moved onto the canvas edges", self.app.status_var.get())
        self.assertEqual(load_state(self.folder / "state.json")[0]["top_left"], list(truth[0]))

    def test_undo_restores_the_corners_and_offsets(self):
        _truth, rough = self.set_rough_corners()
        self.app.state["corner_offsets"]["top_left"] = [2, 1]
        self.app.grab_screen = grabber(scene(self.CANVAS_BOX))
        self.app.auto_correct_corners()

        self.app.undo_corner_correction()

        self.assertEqual(self.app.state["top_left"], rough[0])
        self.assertEqual(self.app.state["bottom_right"], rough[2])
        self.assertEqual(self.app.state["corner_offsets"]["top_left"], [2, 1])
        self.app.undo_corner_correction()
        self.assertIn("no corner correction to undo", self.app.status_var.get())

    def test_auto_correct_leaves_the_corners_alone_without_a_clear_edge(self):
        _truth, rough = self.set_rough_corners()
        self.app.grab_screen = grabber(scene(self.CANVAS_BOX, background=(206, 107, 194)))

        self.app.auto_correct_corners()

        self.assertEqual(self.app.state["top_left"], rough[0])
        self.assertIn("No clear canvas edge", self.app.status_var.get())
        self.assertIsNone(self.app.corners_before)

    def test_auto_correct_needs_four_corners(self):
        self.app.state["top_left"] = None
        self.app.auto_correct_corners()
        self.assertIn("Set the four canvas corners", self.app.status_var.get())


if __name__ == "__main__":
    unittest.main()
