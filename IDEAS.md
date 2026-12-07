# Ideas and status

**Status (December 2026):** the painter is considered feature-complete and is frozen on purpose.
It works, and further changes risk breaking a working macro. The ideas below are optional and
untested; none of them is planned. Existing tests stay in `tests/`.

## 1. Check the background under the paint area

After the user marks the canvas on screen, sample what the game shows under the area
(canvas background versus scenery) and keep it as a reference. Target colours that are
indistinguishable from that background could then be treated as "cannot be verified by a pixel
read" instead of being guessed at later.

## 2. Make `partial_cells` agree with the skip logic

`partial_cells` (painting.py) flags a cell when at least two corner reads are within
`color_tolerance` (12) of the pre-paint baseline. Cells are skipped as "already done" with a
smaller, colour-dependent tolerance (`_skip_tolerance`, 3 to 10). For dark colours on a dark
background the two disagree, so correctly painted cells look "unpainted".

In one logged run, 978 of 995 flagged cells were within 12 of their target colour, and the repair
round changed only 17 of them. Possible fix: do not flag a cell when the target colour is
within the tolerance of the baseline (the read cannot tell painted from unpainted), or use the
same tolerance in both places. Add a test: a correctly painted dark cell on a dark baseline is
not flagged.

## 3. Late auto-repair touches cells that are already correct

At the end of a run the repair pass re-paints cells that already have the right colour. It is
probably the same false-positive issue as item 2, but this is not confirmed. Not worth the risk
while everything else works.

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
