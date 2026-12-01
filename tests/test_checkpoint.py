import json
import tempfile
import unittest
from pathlib import Path

from babft_image_painter.checkpoint import SCHEMA_VERSION, default_state, load_state, save_state


class StateFileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / "state.json"

    def tearDown(self):
        self.temp.cleanup()

    def load_raw(self, raw):
        self.path.write_text(json.dumps(raw), encoding="utf-8")
        state, error = load_state(self.path)
        self.assertIsNone(error)
        return state

    def test_default_state_holds_only_painting_data(self):
        state = default_state()
        self.assertEqual(state["schema_version"], SCHEMA_VERSION)
        self.assertEqual((state["columns"], state["rows"]), (5, 5))
        self.assertEqual(state["status"], "idle")
        self.assertEqual(state["paint_settings"], {})
        self.assertIsNone(state["window_bounds"])
        self.assertIsNone(state["learned_pace"])
        self.assertEqual((state["merge_colors"], state["merge_strength"]), (False, 4))
        self.assertEqual(state["corner_offsets"], {
            "top_left": [0, 0], "top_right": [0, 0],
            "bottom_right": [0, 0], "bottom_left": [0, 0]})
        for legacy in ("log", "movement", "fast_mode", "fast_mode_threshold",
                       "fast_mode_previous_image", "image_size", "calibration_mode"):
            self.assertNotIn(legacy, state)

    def test_save_and_load_round_trip(self):
        state = default_state()
        state.update(next_index=7, top_left=[10, 20], bottom_right=[110, 120],
                     window_bounds=[0, 0, 800, 600], merge_colors=True, merge_strength=9)
        state["learned_pace"] = {"interval": 0.9, "hold": 1.0, "press": 12.0,
                                 "rgb_frame": 5.0, "learning": []}
        save_state(self.path, state)
        loaded, message = load_state(self.path)
        self.assertIsNone(message)
        self.assertEqual(loaded, state)

    def test_bad_learned_values_are_dropped(self):
        state = default_state()
        state["learned_pace"] = {"interval": "fast"}
        save_state(self.path, state)
        self.assertIsNone(load_state(self.path)[0]["learned_pace"])

    def test_a_bad_typing_wait_is_relearned_and_the_rest_kept(self):
        state = default_state()
        state["learned_pace"] = {"interval": 0.9, "hold": 1.0, "press": 12.0,
                                 "rgb_frame": 5.0, "rgb_type": "x", "learning": []}
        save_state(self.path, state)
        self.assertEqual(load_state(self.path)[0]["learned_pace"],
                         {"interval": 0.9, "hold": 1.0, "press": 12.0,
                          "rgb_frame": 5.0, "learning": []})

    def test_saved_floors_are_kept_and_bad_ones_dropped(self):
        state = default_state()
        pace = {"interval": 0.9, "hold": 1.0, "press": 12.0, "rgb_frame": 5.0,
                "learning": [], "floors": {"interval": 0.9}}
        state["learned_pace"] = dict(pace)
        save_state(self.path, state)
        self.assertEqual(load_state(self.path)[0]["learned_pace"], pace)
        state["learned_pace"] = dict(pace, floors={"interval": "x"})
        save_state(self.path, state)
        self.assertNotIn("floors", load_state(self.path)[0]["learned_pace"])

    def test_malformed_file_recovers_in_memory_and_is_left_alone(self):
        self.path.write_text("{not valid json", encoding="utf-8")
        loaded, message = load_state(self.path)
        self.assertEqual(loaded, default_state())
        self.assertIsNotNone(message)
        self.assertEqual(self.path.read_text(encoding="utf-8"), "{not valid json")

    def test_very_old_schema_resets_progress_and_corners(self):
        old = default_state()
        old.update(schema_version=2, next_index=12, status="paused", top_left=[1, 2],
                   calibration_mode="centers", log=["old"], movement={"step": 4})
        loaded = self.load_raw(old)
        self.assertEqual(loaded["schema_version"], SCHEMA_VERSION)
        self.assertEqual(loaded["next_index"], 0)
        self.assertEqual(loaded["status"], "idle")
        self.assertIsNone(loaded["top_left"])
        for legacy in ("calibration_mode", "log", "movement"):
            self.assertNotIn(legacy, loaded)

    def test_schema_5_settings_are_dropped_and_calibration_kept(self):
        old = default_state()
        old.update(schema_version=5, top_left=[515, 348], columns=80, rows=80,
                   next_index=40, status="paused",
                   image_size=[80, 80], rgb_fields=[[46, 627], [46, 685], [47, 739]])
        old["paint_settings"] = {"color_tolerance": 22, "drag_event_interval_ms": 2,
                                 "rgb_paste_settle_ms": 0, "color_probe": True}
        loaded = self.load_raw(old)
        self.assertEqual(loaded["paint_settings"], {})
        self.assertEqual(loaded["top_left"], [515, 348])
        self.assertEqual(loaded["rgb_fields"], [[46, 627], [46, 685], [47, 739]])
        self.assertEqual((loaded["next_index"], loaded["status"]), (40, "paused"))
        self.assertNotIn("image_size", loaded)

    def test_fast_mode_becomes_merge_and_paints_the_original_image(self):
        original = Path(self.temp.name) / "picture.png"
        original.write_bytes(b"png")
        old = default_state()
        old.update(schema_version=5, image_path=str(original.with_name("picture-fast-7.png")),
                   fast_mode=True, fast_mode_threshold=7,
                   fast_mode_previous_image=str(original))
        loaded = self.load_raw(old)
        self.assertEqual(loaded["image_path"], str(original))
        self.assertEqual((loaded["merge_colors"], loaded["merge_strength"]), (True, 7))
        self.assertNotIn("fast_mode", loaded)

    def test_fast_mode_keeps_the_merged_file_when_the_original_is_gone(self):
        old = default_state()
        old.update(schema_version=5, image_path="picture-fast-4.png", fast_mode=True,
                   fast_mode_threshold=4, fast_mode_previous_image="missing.png")
        loaded = self.load_raw(old)
        self.assertEqual(loaded["image_path"], "picture-fast-4.png")
        self.assertTrue(loaded["merge_colors"])

    def test_fast_mode_off_keeps_its_strength_for_later(self):
        old = default_state()
        old.update(schema_version=5, fast_mode=False, fast_mode_threshold=30)
        loaded = self.load_raw(old)
        self.assertFalse(loaded["merge_colors"])
        self.assertEqual(loaded["merge_strength"], 20)

    def test_hand_written_overrides_are_validated(self):
        state = default_state()
        state["paint_settings"] = {"color_tolerance": 20, "max_audit_rounds": 99,
                                   "drag_event_interval_ms": 1.5, "color_probe": "yes",
                                   "unknown": 1}
        save_state(self.path, state)
        loaded, _ = load_state(self.path)
        self.assertEqual(loaded["paint_settings"],
                         {"color_tolerance": 20, "drag_event_interval_ms": 1.5})

    def test_invalid_window_bounds_and_status_are_reset(self):
        state = default_state()
        state.update(window_bounds=[10, 10, 5, 5], status="stopped")
        save_state(self.path, state)
        loaded, _ = load_state(self.path)
        self.assertIsNone(loaded["window_bounds"])
        self.assertEqual(loaded["status"], "idle")

    def test_large_grids_are_not_capped_by_the_file(self):
        state = default_state()
        state.update(columns=1200, rows=1400)
        save_state(self.path, state)
        loaded, error = load_state(self.path)
        self.assertIsNone(error)
        self.assertEqual((loaded["columns"], loaded["rows"]), (1200, 1400))

    def test_corner_offsets_round_trip_and_legacy_files_default_them(self):
        state = default_state()
        state["corner_offsets"]["top_left"] = [-3, 2]
        save_state(self.path, state)
        self.assertEqual(load_state(self.path)[0]["corner_offsets"]["top_left"], [-3, 2])
        legacy = default_state()
        legacy.pop("corner_offsets")
        self.assertEqual(self.load_raw(legacy)["corner_offsets"]["top_left"], [0, 0])

    def test_an_invalid_state_is_never_written(self):
        state = default_state()
        state["next_index"] = 99  # beyond 5 x 5
        with self.assertRaises(ValueError):
            save_state(self.path, state)
        self.assertFalse(self.path.exists())
        self.assertEqual(list(Path(self.temp.name).iterdir()), [])


class LogSettingTests(unittest.TestCase):
    def test_the_log_is_off_by_default_and_only_a_real_true_turns_it_on(self):
        self.assertIs(default_state()["log_enabled"], False)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            state = default_state()
            state["log_enabled"] = "yes"
            save_state(path, state)
            self.assertIs(load_state(path)[0]["log_enabled"], False)
            state["log_enabled"] = True
            save_state(path, state)
            self.assertIs(load_state(path)[0]["log_enabled"], True)


class SkipSettingTests(unittest.TestCase):
    def test_skipping_is_off_at_100_percent_by_default_and_bad_values_are_reset(self):
        state = default_state()
        self.assertEqual((state["skip_transparent"], state["skip_transparent_percent"]),
                         (False, 100))
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "state.json"
            state.update(skip_transparent="yes", skip_transparent_percent=250)
            save_state(path, state)
            loaded = load_state(path)[0]
            self.assertEqual((loaded["skip_transparent"], loaded["skip_transparent_percent"]),
                             (False, 100))
            state.update(skip_transparent=True, skip_transparent_percent=40)
            save_state(path, state)
            loaded = load_state(path)[0]
            self.assertEqual((loaded["skip_transparent"], loaded["skip_transparent_percent"]),
                             (True, 40))


if __name__ == "__main__":
    unittest.main()
