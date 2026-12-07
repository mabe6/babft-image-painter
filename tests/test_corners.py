import os
import random
import unittest

from PIL import Image, ImageDraw

from babft_image_painter.corners import CornerError, refine_corners

CANVAS = (206, 107, 194)
SCREEN = (900, 700)


def scene(box, background=(30, 90, 140), noise=0, blocks=0, seed=1, frame=None):
    """A screen with a canvas filling ``box`` = (left, top, right, bottom)."""
    random.seed(seed)
    image = Image.new("RGB", SCREEN, background)
    pixels = image.load()
    if noise:
        for x in range(SCREEN[0]):
            for y in range(SCREEN[1]):
                pixels[x, y] = tuple(max(0, min(255, c + random.randint(-noise, noise)))
                                     for c in background)
    left, top, right, bottom = box
    draw = ImageDraw.Draw(image)
    if frame:
        draw.rectangle([left - 4, top - 4, right + 3, bottom + 3], fill=frame)
    draw.rectangle([left, top, right - 1, bottom - 1], fill=CANVAS)
    for _ in range(blocks):
        x = random.randrange(left, right - 8)
        y = random.randrange(top, bottom - 8)
        draw.rectangle([x, y, x + 7, y + 7],
                       fill=tuple(random.randrange(256) for _ in range(3)))
    return image


def grabber(image):
    return lambda left, top, right, bottom: image.crop((left, top, right, bottom))


def corners_of(box):
    left, top, right, bottom = box
    return ((left, top), (right, top), (right, bottom), (left, bottom))


def shifted(corners, deltas):
    return tuple((x + dx, y + dy) for (x, y), (dx, dy) in zip(corners, deltas))


class RefineCornersTests(unittest.TestCase):
    box = (200, 150, 620, 480)

    def check(self, fix, expected, tolerance=1):
        for found, truth in zip(fix.corners, expected):
            self.assertLessEqual(max(abs(found[0] - truth[0]), abs(found[1] - truth[1])),
                                 tolerance, (fix.corners, expected))

    def test_corners_set_a_few_pixels_off_land_on_the_canvas_edges(self):
        truth = corners_of(self.box)
        set_by_player = shifted(truth, [(-7, 5), (6, -4), (-5, 7), (8, 3)])
        fix = refine_corners(set_by_player, grabber(scene(self.box)))
        self.assertEqual(fix.corners, truth)

    def test_corners_set_inside_the_canvas_are_moved_out_to_the_edges(self):
        truth = corners_of(self.box)
        set_by_player = shifted(truth, [(9, 9), (-9, 9), (-9, -9), (9, -9)])
        fix = refine_corners(set_by_player, grabber(scene(self.box)))
        self.assertEqual(fix.corners, truth)

    def test_right_and_bottom_corners_lie_after_the_last_canvas_pixel(self):
        image = scene(self.box)
        fix = refine_corners(shifted(corners_of(self.box), [(2, 2)] * 4), grabber(image))
        right, bottom = fix.corners[2]
        self.assertEqual(image.getpixel((right - 1, bottom - 1)), CANVAS)
        self.assertNotEqual(image.getpixel((right, bottom)), CANVAS)

    def test_a_half_covered_edge_pixel_stays_inside_the_frame(self):
        # The game draws the canvas anti-aliased: the left edge lies inside
        # pixel 199 and the top one inside pixel 149. The frame line sits on
        # the pixel at its corner, so the left and top corners must be on
        # those pixels or the half-covered ones stay outside it.
        image = scene(self.box)
        left, top, right, bottom = self.box
        pixels = image.load()
        mix = lambda part: tuple(round(b + part * (c - b)) for b, c in zip((30, 90, 140), CANVAS))
        for y in range(top, bottom):
            pixels[left - 1, y] = mix(0.44)
        for x in range(left, right):
            pixels[x, top - 1] = mix(0.73)
        pixels[left - 1, top - 1] = mix(0.44 * 0.73)
        for start in ([(0, 0)] * 4, [(6, 5), (-4, 6), (-5, -6), (7, -3)]):
            fix = refine_corners(shifted(corners_of(self.box), start), grabber(image))
            self.assertEqual(fix.corners, ((left - 1, top - 1), (right, top - 1),
                                           (right, bottom), (left - 1, bottom)))

    def test_noisy_background_and_a_painted_canvas(self):
        truth = corners_of(self.box)
        image = scene(self.box, noise=18, blocks=700, seed=3)
        fix = refine_corners(shifted(truth, [(-6, -5), (7, -6), (6, 6), (-5, 7)]),
                             grabber(image))
        self.check(fix, truth)

    def test_a_tilted_canvas(self):
        truth = ((200, 150), (640, 170), (610, 500), (190, 470))
        image = Image.new("RGB", SCREEN, (30, 90, 140))
        ImageDraw.Draw(image).polygon(truth, fill=CANVAS)
        fix = refine_corners(shifted(truth, [(-6, 4), (5, -6), (-4, 5), (6, 5)]),
                             grabber(image))
        self.check(fix, truth, tolerance=2)

    def test_a_picture_with_strong_contrast_inside_does_not_hide_the_edge(self):
        # Black and white cells right behind the border are stronger steps than
        # the canvas edge; the outermost clear step is the edge.
        truth = corners_of(self.box)
        image = scene(self.box)
        draw = ImageDraw.Draw(image)
        left, top, right, bottom = self.box
        for x in range(left + 3, right - 3, 6):
            draw.rectangle([x, top + 3, x + 2, top + 8], fill=(0, 0, 0))
            draw.rectangle([x, bottom - 9, x + 2, bottom - 4], fill=(255, 255, 255))
        for y in range(top + 3, bottom - 3, 6):
            draw.rectangle([left + 3, y, left + 8, y + 2], fill=(255, 255, 255))
            draw.rectangle([right - 9, y, right - 4, y + 2], fill=(0, 0, 0))
        fix = refine_corners(shifted(truth, [(-5, -4), (6, -5), (5, 6), (-4, 5)]),
                             grabber(image))
        self.check(fix, truth)

    def test_scenery_edge_well_outside_the_canvas_is_not_taken_for_it(self):
        # A pale wall ends 17 px left of the canvas along most of its height:
        # a line nearly as well supported as the canvas edge, but not the edge.
        truth = corners_of(self.box)
        image = scene(self.box)
        left, top, right, bottom = self.box
        ImageDraw.Draw(image).rectangle(
            [left - 80, top, left - 18, top + int(0.8 * (bottom - top))], fill=(190, 210, 230))
        fix = refine_corners(truth, grabber(image))
        self.check(fix, truth)

    def test_nothing_changes_without_a_clear_edge(self):
        flat = Image.new("RGB", SCREEN, (30, 90, 140))
        with self.assertRaises(CornerError) as caught:
            refine_corners(corners_of(self.box), grabber(flat))
        self.assertIn("No clear canvas edge", str(caught.exception))

    def test_corners_far_from_the_canvas_are_refused(self):
        far = shifted(corners_of(self.box), [(-70, -70), (70, -70), (70, 70), (-70, 70)])
        with self.assertRaises(CornerError):
            refine_corners(far, grabber(scene(self.box)))

    def test_it_reports_how_far_each_corner_moved(self):
        truth = corners_of(self.box)
        fix = refine_corners(shifted(truth, [(-4, 3), (2, -2), (3, 4), (-2, -3)]),
                             grabber(scene(self.box)))
        self.assertEqual(fix.moved, ((4, -3), (-2, 2), (-3, -4), (2, 3)))
        self.assertTrue(all(count >= 7 for count in fix.agreeing))


class RealCanvasTests(unittest.TestCase):
    """A dark picture on a canvas against varied scenery (trees, water, sky).

    The fixture is a real screenshot, kept only within 40 px of the canvas
    edges. Its left edge is dark against dark trees: steps of only 12-20.
    """
    ORIGIN = (360, 260)                       # screen position of the fixture's corner
    TRUE = ((402.6, 305.3), (1086.15, 305.3), (1086.15, 844.95), (402.6, 844.95))
    SET = ((403, 305), (1087, 304), (1087, 843), (407, 840))  # as the player set them

    def grab(self, left, top, right, bottom):
        ring = Image.open(os.path.join(os.path.dirname(__file__), "fixtures",
                                       "dark_canvas_ring.png")).convert("RGB")
        screen = Image.new("RGB", (right - left, bottom - top))
        screen.paste(ring, (self.ORIGIN[0] - left, self.ORIGIN[1] - top))
        return screen

    def test_dark_canvas_edge_next_to_dark_scenery_is_found(self):
        fix = refine_corners(self.SET, self.grab)
        for found, true in zip(fix.corners, self.TRUE):
            self.assertLessEqual(abs(found[0] - true[0]), 0.8)
            self.assertLessEqual(abs(found[1] - true[1]), 0.8)
        self.assertTrue(all(count >= 15 for count in fix.agreeing))


class RealPanelBesideCanvasTests(unittest.TestCase):
    """The game's colour panel open next to the canvas, as a real screenshot.

    The panel's dark border ends 9 px left of the canvas and its body 17 px
    left of it; both are straight edges that cover about three quarters of
    the canvas height, so they are read nearly as often as the canvas edge
    itself (17 of 21 readings against 20). The fixture is kept within 40 px
    of the canvas edges.
    """
    ORIGIN = (360, 266)
    EXPECTED = ((404, 303), (1088, 303), (1088, 843), (404, 843))

    def grab(self, left, top, right, bottom):
        ring = Image.open(os.path.join(os.path.dirname(__file__), "fixtures",
                                       "panel_beside_canvas_ring.png")).convert("RGB")
        screen = Image.new("RGB", (right - left, bottom - top))
        screen.paste(ring, (self.ORIGIN[0] - left, self.ORIGIN[1] - top))
        return screen

    def test_the_panel_is_not_taken_for_the_canvas_edge(self):
        for start in (((405, 303), (1088, 303), (1088, 843), (404, 843)),
                      ((400, 300), (1091, 300), (1091, 846), (400, 846)),
                      ((409, 307), (1085, 307), (1085, 839), (409, 839))):
            fix = refine_corners(start, self.grab)
            self.assertEqual(fix.corners, self.EXPECTED, start)


if __name__ == "__main__":
    unittest.main()
