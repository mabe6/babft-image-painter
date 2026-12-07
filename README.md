# BABFT Image Painter

Paints a picture onto a canvas in Roblox **Build A Boat For Treasure**, block by block.
It uses only ordinary, visible mouse and keyboard input — the same clicks and key
presses a player makes.

## Features

- **Paints any image** (PNG, JPG, BMP, GIF, WebP, TIFF) onto the BABFT canvas, one image pixel per block, up to 400 × 400.
- **Self-tuning speed.** It learns how fast your game takes input (any FPS), saves it, keeps trying a little faster and slows down at once when cells are missed. It prefers the shortest total time, even with a few extra repairs.
- **Checks its own work.** After each color it reads the canvas, repairs missed cells (up to 3 rounds) and does a final full check. Cells it could not fix are listed in `paint_check.json` in the data folder.
- **Resumes after a pause or a crash.** Progress is saved after every color; F6 pauses and resumes (the colors already measured are kept, so a resume does not measure them again), and a closed painter continues where it stopped.
- **Starting again is cheap.** After F7 or a finished picture, a new start leaves cells that already look right alone: a finished picture is only checked, not painted again.
- **Fewer colors, faster painting.** Optional merging of similar colors with a strength setting, using real colors from your image.
- **Fewer retypes.** Colors are ordered so that neighbouring colors share R, G or B values.
- **Transparent areas** get a color you choose, with soft edges blended into it.
- **Skip transparent pixels** (new). Leave transparent cells unpainted instead of filling them: fewer cells and colors, so faster, and the canvas keeps whatever was there. You set how transparent a pixel must be (default 100 %, fully transparent) to be skipped.
- **Grid preview (F8)** shows the canvas outline and the color of every click target over Roblox, without clicking.
- **Safe to stop.** F7 stops, a push of the mouse into any screen corner stops at once, and switching to another window pauses.
- **Follows a moved Roblox window** and warns when the window was resized or the points are no longer valid.
- **Progress overlay** with percentage and estimated time left.
- **Errors on the overlay.** Problems show in red on the always-visible overlay, so you see them without alt-tabbing.
- **Optional log file** for bug reports. Off by default; tick *Save log file* to turn it on. It stays on your PC.

## Requirements

- Windows 10 or 11.
- Roblox in a window or a borderless window. Any FPS works: the painter learns how
  fast your game can take input.
- Either the ready-made **`BABFT_Image_Painter.exe`** from the
  [Releases](https://github.com/mabe6/babft-image-painter/releases) page (no Python needed;
  Windows may show a SmartScreen warning because the file is not code-signed),
- or Python 3.10 or newer from [python.org](https://www.python.org/downloads/) (with
  the `py` launcher) and the library Pillow, which `run.bat` installs for you.

## Start

**Easiest:** download `BABFT_Image_Painter.exe` from
[Releases](https://github.com/mabe6/babft-image-painter/releases) and double-click it.

**From the source:** the folder must be named **`babft_image_painter`** (with an
underscore), because the code is a Python package of that name. Clone it like this:

```powershell
git clone https://github.com/mabe6/babft-image-painter babft_image_painter
```

or download the ZIP and rename the extracted folder to `babft_image_painter`. Then
double-click **`run.bat`** in that folder. The first time it installs Pillow, then it
opens the painter.

Or, in a terminal opened in the folder that *contains* `babft_image_painter`:

```powershell
py -m pip install -r babft_image_painter\requirements.txt
py -m babft_image_painter.app
```

The window has three sections. Do them in order; the grey line at the
bottom always says what comes next.

## 1 Calibrate

In Roblox, stand where you can see the whole canvas, equip the paint tool and open its
color panel. Then click **Calibrate missing points — F5**, switch to Roblox, and for
each prompt put the mouse on the point and press **F5** (the position is taken when
you release the key). The overlay in a screen corner shows which point is next:

1. the outer edge of the canvas **top-left** corner,
2. the outer edge of the **top-right** corner,
3. the outer edge of the **bottom-right** corner,
4. the outer edge of the **bottom-left** corner,
5. the center of the **R** field,
6. the center of the **G** field,
7. the center of the **B** field,
8. the center of the **color preview** — a flat part of it, away from its border.

F7 cancels. Four separate corners also handle a camera that looks at the canvas at an
angle.

- **Set** redoes one point. Once everything is set, the big button becomes
  **Recalibrate all points**.
- **Read color preview** reads the preview pixel. Type a known color in the game (for
  example 255, 0, 0) and check that it reads about the same.
- **Auto-correct corners** looks around the four corners you set (up to 30 px away),
  finds where the canvas edges really are and moves the corners onto them. Set the
  corners roughly first (F5), keep the whole canvas visible and nothing in front of
  it (the painter window steps aside by itself), then press the button and check the
  result with F8. **Undo correction** brings back the corners and fine-tune values you
  had. Each side is read at 21 places and the straight line most of them
  agree on is the edge, so even a weak colour step (a dark picture against dark
  scenery) is enough. If no such line is found it says so and changes nothing. A
  straight frame or border outside the canvas can be mistaken for its edge, so
  always check the result with F8.
- **Fine-tune corners (px)** nudges each corner by whole pixels when the grid preview
  (F8) is slightly off.
- **Moving the Roblox window is fine.** When you calibrate with Roblox focused, the
  painter remembers where its window was and shifts the points when you move it.
  **Resizing** the window, zooming or moving the camera moves the canvas inside the
  window: calibrate again.

## 2 Image

- **Select image…** — PNG, JPG, BMP, GIF, WebP or TIFF. One image pixel is one block:
  a 20 × 20 image is painted on a 20 × 20 grid, shown next to the file name. Make the
  image the size of your canvas in blocks first; images over 400 px on a side are
  refused.
  A free editor in the browser such as [Photopea](https://www.photopea.com/) can help:
  resize or crop the picture to your canvas size, remove a background and save it as
  a PNG with transparency (then use **Skip transparent pixels**).
- **Merge similar colors** and **Strength** (1–20, default 4) — every color means one
  more color entry in the game, so fewer colors paint faster. The label shows how many
  colors are left (for example `2,175 → 681 colors`). Each merged group is painted with
  a real color from the image, the one that represents the group best, never a washed-out
  average. Your image file is not changed. Higher strength is faster, lower is closer to
  the original.
- **Transparent areas** — the color painted where the image is transparent (white by
  default). Slightly transparent pixels are blended with this color.

### Skip transparent pixels

Tick **Skip transparent pixels** to leave transparent cells unpainted instead of filling
them. Whatever is on the canvas there stays, and the painter has fewer cells and fewer
colors to do, so a logo or sprite with an empty background paints much faster.

- **from … % transparent** (1–100, default **100**) decides which cells are skipped:
  100 skips only fully transparent cells, 50 also skips the half-transparent ones.
  Cells that are less transparent are painted, blended with the transparent-areas color
  as before.
- While the box is ticked, **Transparent areas** is greyed out ("not used"), because no
  fill color is needed.
- The number of skipped cells is shown next to the image name, for example
  `logo.png · 80 × 80 · 5,912 skipped`. The preview (F8) draws no dot on skipped cells.
- Skipped cells count as done, are not checked or repaired, and resuming a paused run keeps
  working the same way.
- The **top-left cell is always painted**, because the painter measures each color on it.
  If that pixel is transparent it gets the transparent-areas color.

Changing the grid, the merge settings or the transparency settings starts the painting from the beginning.

## 3 Paint

1. In Roblox: equip the paint tool and open its color panel. Keep the panel open the
   whole time — the painter types into its R, G and B fields.
2. Press **F6** in Roblox.
3. Leave the mouse and keyboard alone. The progress overlay sits in a screen corner,
   away from the canvas and the color panel. It shows the percentage done and, after
   the first strokes, an estimate of the time left at the pace of the current run.

- **F6** pauses after the current stroke; F6 again resumes where it stopped. While
  paused, the overlay counts only the cells already checked right.
- **F7** stops. The next start begins from the first cell and measures how every color
  looks again, but cells that already look right are skipped.
- **To stop at once, push the mouse into any corner of the screen.** Switching to
  another window also pauses.
- You can close the painter while it is paused; the next start continues.

**Speed.** The painter learns how fast your game can take input — the drag speed in
milliseconds per pixel, the click length and the wait while typing a color — and
shows it on the *Speed* line. The first run starts at a safe 3 ms/px and speeds up
after every clean color (and after every few hundred cells of a big color, so a
one-color picture speeds up while it is painted) until cells start to be missed, then settles just below
that. The result is saved together with the limit it found. Later runs try a little
faster now and then and slow down as soon as cells are missed. A miss at a speed that
already worked is treated as lag: the painter slows down for one color and goes
straight back, so short lags don't make it slower for good. If the game stays slower,
a new limit is set within a few colors; if it gets faster, the old limit is dropped.
Typical results: 60 FPS ≈ 2.8 ms/px, 144 FPS ≈ 1.8 ms/px, 240 FPS ≈ 0.9 ms/px.
Every wait is kept while the time it saves is worth more than the checks it
makes work: the painter measures what one repaired cell costs (about 55 ms
here) and compares it with the milliseconds a shorter wait saves on every
cell that waits it. So a run with a few more repaired cells but a shorter
total is preferred to a spotless slow one.
The click on a single cell never goes below one game step (~16.7 ms, Roblox's
own input step whatever your FPS): a shorter one is dropped or picked up a
frame late, and then the next stroke's press lands at the wrong place — at
12 ms a tenth of the stroke starts missed, at 6 ms a fifth, while the single
cells themselves were fine, so the cost lands where the knob cannot see it. Each wait is learned from the cells that wait it — a stroke's
first cell from the jump hold, a single cell from the click.
**Relearn** forgets the saved values: press it after changing your FPS or moving to
another PC, so the first run searches again quickly. When a run finishes, the status
line shows how long painting, typing colors and the checks took.

**Preview grid — F8** draws over Roblox the canvas outline, a dot on every click
target in the color it will get, and a green frame on the first cell. It never clicks
or takes focus, and it hides itself when painting starts (the painter reads the screen,
so nothing may cover the canvas).

## What happens during a run

1. Colors are put in an order where the next color shares as many R, G, B values as
   possible with the previous one, so fewer fields have to be retyped.
2. The canvas is read twice, 60 ms apart (up to 5 attempts). The reads must agree
   within the color tolerance (12 levels); a canvas that changes more — a shadow, the
   camera, a player walking by — blocks the start with a message. Cells that already
   show their color are skipped.
3. For each color the painter types R, G and B (End, Backspace ×4, Delete ×3, the
   digits, Enter) and reads the color preview. A wrong channel is typed again, with no
   limit, waiting a little longer after each try. After the fifth try a warning
   says the preview is still wrong: check the panel and the points (F5), or press F6
   to pause.
4. The game shows colors a little differently than they are typed (lighting, color
   correction; dark colors often show 20–25 levels lower). The painter paints each
   color once on the top-left cell, reads how it looks, and uses that look for all
   checks. A look far from the typed color (a stuck channel, for example 255 in blue)
   is never kept: the color is entered and measured again. A look that shows up a
   little late is still recorded. The looks are saved when you pause and when a run
   ends: a resume measures only the colors that are missing, a restart (F7) measures
   all again. When a typed value is within 2 of the previous one, the preview is read a
   second time after a short wait, because a preview the game has not redrawn yet
   would look right. Cells that already look right are kept only when they match
   closely (about 6% of the brightness, at least 3, at most the color tolerance), so
   dark tints are repainted. How far the game may darken a color is learned from every
   look measured so far, so a restart on a finished picture does not paint it again.
5. Strokes: rows go left → right, then right → left, holding the button across cells
   of the same color. A stroke may run over one or two cells of a color that is painted
   later, which saves a release and a jump.
6. After each color, every cell of that color is read; missed cells are painted again
   (up to 3 rounds).
7. At the end the whole canvas is read once more and cells that changed since their
   color was checked get one more repair round. A cell counts as unpainted only when
   it still reads like the bare canvas and does not match the look it was painted to,
   so correctly painted dark cells are left alone. Cells that still look wrong are
   listed in `paint_check.json` in the data folder and shown as a warning.

The checks compare pixels on your screen; they cannot see what the game server saved.
Shadows, a moving camera, or something covering the canvas can cause false alarms.

## Window reference

Everything in the painter window, top to bottom.

**Calibrate**

| Item | What it does |
|---|---|
| Canvas corners: Top-left, Top-right, Bottom-right, Bottom-left | Shows each corner point (`—` until set). |
| Color panel: R field, G field, B field, Color preview | Shows where the painter types the color and reads it back. |
| **Set** (next to each point) | Sets or redoes that one point. |
| **Calibrate missing points — F5** | Walks you through every point that is not set; becomes **Recalibrate all points** when all are set. |
| **Read color preview** | Reads the preview pixel so you can check it. |
| **Auto-correct corners** | Moves the four corners onto the canvas edges found next to them. |
| **Undo correction** | Restores the corners and fine-tune values from before the last auto-correction. |
| **Fine-tune corners (px)** | Shows X and Y boxes per corner to nudge the grid by whole pixels. |

**Image**

| Item | What it does |
|---|---|
| **Select image…** | Opens a picture. The file name and the grid size (for example 80 × 80) appear next to it. |
| **Merge similar colors** | Reduces the number of colors; the label shows how many are left. |
| **Strength** | 1–20, default 4. Higher is faster, lower is closer to the original. Active only when merging is on. |
| **Skip transparent pixels** | Leaves transparent cells unpainted; the number of skipped cells appears next to the image name. |
| **from … % transparent** | 1–100, default 100 (fully transparent only). Active only when skipping is on. |
| **Transparent areas** + **Change…** | The color painted where the image is transparent (white by default); greyed out while skipping. |

**Paint**

| Item | What it does |
|---|---|
| **Speed** line | Shows the learned pace, or *not learned yet — the first run learns it*. |
| **Relearn** | Forgets the learned speed. Use after changing FPS or PC. |
| **Start / Resume — F6** | Starts painting; becomes **Pause — F6** while it runs. |
| **Preview grid — F8** | Draws the grid preview over Roblox. |
| Status line | What the painter is doing, the last result, and the run times. |
| Hint line | The next step, and the hotkeys: F5 calibrate, F6 start or pause, F7 stop, F8 grid. |
| **Save log file** | Writes `painter.log` to the data folder (off by default). |
| **Open data folder** | Opens the folder with the saved state, `paint_check.json` and the log. |

Buttons that would disturb a running paint are disabled while it runs. Problems and
warnings appear in red on the overlay; normal progress is green.

## Files

Everything the painter saves lives in one folder, `%APPDATA%\BABFT Image Painter`
(click **Open data folder** in the window to get there):

- `movement_state.json` — calibration, settings, progress, learned speed and
  measured colors. Saved after every color, so a crash repeats at most one color.
- `paint_check.json` — cells the final check could not fix.
- `painter.log` — only when **Save log file** is ticked: a detailed log with timings for
  every color and every speed change. It is rotated (at most about 15 MB) and never
  sent anywhere. Attach it when you report a problem.

Nothing is written next to the program or the exe. Older versions kept a `state` folder
next to the program; the first start of this version copies its `movement_state.json`
to the new folder.

## Troubleshooting

| Message or problem | What to do |
|---|---|
| *Switch to Roblox and press F6 there to start* | F6 starts only while Roblox has focus. |
| *Calibrate first (1) — missing: …* | Set the listed points with F5. |
| *Cannot safely start painting without scanning the existing canvas* | The canvas changed between the two scans before painting: a shadow, the camera, a player or a window over it. Keep the camera still, clear the canvas and press F6 again. With *Save log file* on, `painter.log` names the cells that differ. |
| *The final check still finds N wrong cells* | They are listed in `paint_check.json`. Look for something covering or shading those cells, then start again with F6: cells that look right are skipped. |
| *The Roblox window changed size since calibration* | Restore the window size, or **Recalibrate all points**. |
| *Canvas calibration falls outside the Roblox window* | The window got smaller or the points are old: calibrate again. |
| *Color …: the preview still shows the wrong color; retrying* | The color panel was closed, or the R, G, B or preview point is off. The painter keeps trying; fix it, or press F6 to pause. |
| *No clear canvas edge found at the … side* / *The … side of the canvas is not a clear straight edge* | Auto-correct could not separate the canvas from what is around it. Make sure the whole canvas is visible and uncovered, set the corners closer (F5), or use **Fine-tune corners**. Nothing was changed. |
| *Cells not square: canvas may need N rows. Starting…* (yellow) | The corners you set make cells wider than tall (or the other way round), so the image has a different row count than the game canvas. Rows of the game canvas would be skipped and show as unpainted lines. Painting starts after a few seconds anyway; press F6 to cancel, fix the image size (for example in Photopea) and start again. |
| *Cells share screen positions* | The cells are smaller than a screen pixel: zoom in, bring the camera closer, or use a smaller grid, then calibrate again. |
| Many missed cells in the first colors | Normal while the speed is learned; repairs fix them. If it keeps happening, press **Relearn**. |
| Paint lands next to the cells | Check with F8 and use **Fine-tune corners**. Turn Shift Lock off — it pulls the mouse to the center. Keep the camera still. |

## Build the exe

Run `build_exe.bat`. It installs PyInstaller and writes
`dist\BABFT_Image_Painter.exe`, a single file you can give to other players.

## Tests

From the folder that contains `babft_image_painter`:

```powershell
py -m unittest discover -s babft_image_painter\tests -t .
```

On Windows a few tests briefly click a test window and press F5 and F7; don't run
them while Roblox has focus.

[TESTING.md](TESTING.md) says what the tests cover, how to run them on Linux, and has a
checklist to run in the game after a change to the painting logic, with the `painter.log`
lines to look at.
