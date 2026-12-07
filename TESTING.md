# Testing

Two layers: automated tests that need no game, and a short checklist to run in
Roblox after any change to the painting logic (`painting.py`, `app.py`). The
checklist exists because the tests use a fake game: they prove the logic, not
what the real game shows.

## Automated tests

The folder must be named `babft_image_painter` (the code is a package of that
name). Run from the folder that *contains* it.

Windows:

```powershell
py -m unittest discover -s babft_image_painter\tests -t .
```

Linux or macOS (pytest; leaves out the three files that need a Windows desktop):

```bash
python3 -m pytest babft_image_painter/tests -q \
  --ignore=babft_image_painter/tests/test_gui.py \
  --ignore=babft_image_painter/tests/test_hotkeys_windows.py \
  --ignore=babft_image_painter/tests/test_sendinput_path.py
```

`test_gui.py`, `test_hotkeys_windows.py` and `test_sendinput_path.py` need Windows
and skip themselves elsewhere. Run the whole suite on Windows before a release.
There, a few tests briefly click a test window and press F5 and F7; don't run
them while Roblox has focus.

| File | What it covers |
|---|---|
| `test_paint_run.py` | The whole painting run against a fake game (`FakeBackend`): baseline scan, colour probe and looks, skipping cells that are done, bridges, pause, resume, restart, repairs, final check. Most regressions land here. |
| `test_backend.py` | Mouse movement, colour entry (R, G, B fields), reading cells and the colour preview. |
| `test_checkpoint.py` | The saved state file and the settings stored in it. |
| `test_strokes_plan.py`, `test_geometry.py`, `test_palette.py`, `test_transparency_background.py` | Stroke planning, grid geometry, colour merging, transparent pixels. |
| `test_audit.py`, `test_corners.py`, `test_controls.py`, `test_hotkeys.py` | Cell classification, corner auto-correction, controls, hotkey edges. |
| `test_gui.py` | The window: buttons, state changes, what the worker's events do to the app. |

### Rules for a new test

- A fix starts with a test that fails for the right reason, then the fix, then green.
  Check the red run: a test that never failed proves nothing.
- Build the case from a real log line where you can (the colours, the looks, the
  numbers that went wrong), with `FakeBackend` or a small subclass of it
  (`ToneMappedBackend`, `DarkCanvasBackend`, `SlowRenderBackend` are examples).
- No fixed timing constants in the code under test. Waits come from the learned
  pace; a floor that was measured on one PC breaks on another.

## Behaviour that must keep working

| Behaviour | Pinned by |
|---|---|
| A pause (F6) and a resume continue the run; only F7 + a new start restarts. | `test_a_run_that_began_from_the_beginning_is_resumed_not_restarted` (GUI), `test_a_resume_after_a_paused_restart_keeps_the_looks_already_measured` |
| A start is not refused because a few cells flicker by a level or two between the two baseline scans. | `test_a_baseline_that_only_flickers_within_the_colour_tolerance_still_starts` |
| Colour entry speeds up in 1 ms steps, every retry waits longer than the one that failed. | `test_color_entry_speeds_up_in_small_steps`, `test_every_retry_of_a_color_entry_waits_longer` |
| Cell 0 is the probe cell: an interrupted probe leaves it in a probe colour and the next start paints it with its own colour last; a late redraw is not a missed click. | `test_an_interrupted_probe_leaves_cell_0_wrong_and_the_next_start_paints_it`, `test_a_late_redraw_of_the_probe_cell_is_not_mistaken_for_a_missed_click` |
| A finished canvas is not painted again, however much the game darkens colours; the look range widens from every look known, also one saved by an earlier run. | `test_a_finished_canvas_is_not_repainted_when_the_game_darkens_colours_a_lot`, `test_a_darker_game_than_the_saved_looks_widens_the_range_for_the_next_colours` |
| A colour's look that shows up late is still recorded. | `test_a_look_that_arrives_late_after_the_contrast_is_recorded_as_the_colours_look` |
| The final check does not call correctly painted dark cells unpainted. | `FinalCheckFalseAlarmTests` |

Design rules the tests assume (do not break them without a reason):

- The painter does not stop itself because the painting looks wrong (wrong colour,
  missed cells, a failed check). It warns, repairs and goes on. It pauses only for the
  user (F6, F7, a screen corner) or when going on would be unsafe: Roblox lost focus,
  the window moved or was resized, the mouse is not where it was sent (Shift Lock), a
  point lies outside the window, or a screen read failed. A start is refused only
  before the first stroke (a baseline scan that never settles, a calibration that is
  no longer valid).
- Speed values are learned from failures, not set to constants.
- Input is ordinary mouse and keyboard input, nothing else.

## Checklist in the game

Setup: Roblox with the paint tool equipped and its colour panel open, the canvas
calibrated (F5), **Save log file** ticked. The data folder is
`%APPDATA%\BABFT Image Painter` (**Open data folder** in the window); read
`painter.log` there afterwards. Press F6 only while Roblox has focus.

**Roblox kicks an idle player after 20 minutes without input.** The painter's own
clicks count as activity, but a paused or finished run does not: during a long test
click in the game (in empty sky, not on the canvas) at least every 15 minutes.

1. **One-colour fill.** Make a picture of one colour at the grid size the painter shows
   for your usual image, for example
   `py -c "from PIL import Image; Image.new('RGB', (128, 101), (40, 110, 200)).save('solid.png')"`,
   select it, press F6. Expect: one colour measured, the status ends *Finished*, and
   `Final check repair` absent or tiny. Reference: 97 s for 12 928 cells.
2. **A real picture from scratch, with a pause.** Press F6, after about 30 s press F6
   (pause), then F6 again. Expect: after the resume `Color probe start: N colors` where
   N is only the colours not measured before the pause, never the whole palette again.
   Reference: 152 s in total for 94 colours (painting 96 s, colour entry 31 s, checks 24 s).
3. **Focus loss.** Click another window while painting. Expect: it pauses. Click
   Roblox, press F6: it continues, no new `Color probe start` for colours already
   measured.
4. **F7 and a new start on a finished picture.** Expect: no `Paint pace (r, g, b)` lines
   (no colour painted anything), no `Colour …: n of m cells already show it` lines
   with a large "to paint" count, `Final check` flags 0. Reference: 44 s (colour entry
   31 s, 11 s painting the probe cell).

If a step fails, keep `painter.log` and `paint_check.json`: the lines below tell what
went wrong.

## Reading painter.log

| Line | Meaning |
|---|---|
| `Paint start: N cells, next=K …` | A run begins. `next=0` is a start or a restart. |
| `Baseline scan stable on attempt k/5` | The two scans before painting agree within the colour tolerance. |
| `Baseline scan attempt k/5 failed …` | The scans differ by more: something moves on the canvas (shadow, camera, a player). The log names the cells. After 5 attempts the start is refused. |
| `Color probe start: N colors on cell 0` | N colours are measured: all after F7 + a new start, only the missing ones after a pause. |
| `Color probe i/N: typed=… looks=… delta=…` | One measured look. A delta of −20…−25 on dark colours is normal. |
| `Color probe: … showed its look late` | Fine: the look arrived after the contrast paint and was recorded. |
| `Color probe: … no look recorded` (warning) | The colour got no look; its cells are judged against the typed colour and may end as "look wrong". The line lists every read and paint of the probe. Keep it for a bug report. |
| `Colour (r, g, b): n of m cells already show it; k to paint …` | Logged only when k > 0. A few per run are normal; many on a restart of a finished picture mean the look range is wrong. |
| `Paint pace (r, g, b): dragged=… missed=… dropped=…` | One colour that painted something, with its misses. |
| `RGB input readback color=… attempt=n …` | A typed colour that did not read back; attempt 2 or more is a retry. Most colours need 1, some 2. 5 or more: the colour panel is closed or a point is off. |
| `Final check partial cell: …` and `Final check repair: x of y cells fixed` | Cells the final check flagged, and how many its one repair round fixed. One or two collateral cells per run are normal (a stroke bridged over them). |
| `Run timing: paint=…s rgb=…s color_checks=…s final_check=…s` | Where the time went. |
| `Paint paused at index=…: reason` | A pause and why. |

## Not covered

- Many start, pause and stop cycles with settings changed in between (`IDEAS.md`, item 4).
- A first run with no saved looks on an already finished canvas: the colour probe has
  no look range yet, so cells of the first colours can be painted once more. The next
  runs have the looks and skip them.
- Anything the server saved: the checks read pixels on your screen.
