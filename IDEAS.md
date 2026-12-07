# Ideas and status

**Status (December 2026):** the painter is considered feature-complete and is frozen on purpose,
except for fixes of bugs found in live runs (items 2 and 3 below were two of them). Further changes
risk breaking a working macro, so every fix starts with a failing test and is then checked in the
game with the checklist in `TESTING.md`. The ideas below are optional and untested; none of them
is planned. Existing tests stay in `tests/`.

## 1. Check the background under the paint area

After the user marks the canvas on screen, sample what the game shows under the area
(canvas background versus scenery) and keep it as a reference. Target colours that are
indistinguishable from that background could then be treated as "cannot be verified by a pixel
read" instead of being guessed at later.

## 2. Make `partial_cells` agree with the skip logic — fixed (db5397a)

`partial_cells` (painting.py) used to flag a cell when at least two corner reads were within
`color_tolerance` (12) of the pre-paint baseline, while cells are skipped as "already done" with a
smaller, colour-dependent tolerance (`_skip_tolerance`). For dark colours on a dark background the
two disagreed, so correctly painted cells looked "unpainted": in one logged run 978 of 995 flagged
cells were within 12 of their target colour and the repair round changed only 17 of them.

Now a corner counts as bare only if it does not match the look the cell was painted to, and the
pixel one step closer to the centre is bare too. On the real canvas pixels of 24 flagged cells the
old rule flagged 19, the new one 0. Tests: `FinalCheckFalseAlarmTests`.

## 3. Late auto-repair touches cells that are already correct — fixed (db5397a)

It was the same false positive as item 2. A final check on a clean run now repairs 0 to 2 cells,
and those really were damaged: a stroke bridged over them (bridges may cross cells that are not
painted yet, and the final check catches the damage).

## 4. Stress test: many start/pause/stop cycles with settings changed in between

Not tested so far. Run many Start, Pause (F6) and Stop cycles in one session, without restarting
the program, and change everything the GUI allows between them: image, canvas corners,
calibration, RGB/colour options, transparency threshold, pace settings, hotkeys. Questions to answer:

- Does a changed value take effect on the next start, or does the program keep using a stale one?
- Does resuming after a pause or stop with changed settings paint correctly, or corrupt the picture?
- Does anything leak or accumulate over many cycles (threads, key states stuck down, overlay,
  learned pace, saved state file)?
- Does the program recover cleanly after a refused start (baseline scan failure) and after a stop in the
  middle of a chunk?

Record what breaks and what does not. The result decides whether any setting needs to be locked
while painting or while paused.

## 5. Next project

Switch to the NBS song maker (note block music building). This repository stays as it is.

Things to check and change there (to think over, nothing decided):

- Repeated passages (the same notes or patterns) should play in a loop instead of being built
  again and again. This would reduce the number of notes to place and the time it takes to build a song.
- Review the rest of the current NBS macro for other things worth checking or changing.

## 6. First run on a finished canvas, with no saved looks

Expected from the code, not seen in a live run. The colour probe has no look range yet; the built-in
range assumes the game darkens a colour by at most 8 levels, while dark colours show 20 to 25 lower.
So cells of the first colours can be painted once more, and a stroke can bridge over finished cells.
The looks that are saved and the range learned from them (`look_shift`) fix this for every later
run. Possible fix: take the range from the first measured colour before anything else is painted.
Only matters for a first run, or after `movement_state.json` was deleted.
