import tempfile
import unittest
from pathlib import Path

from PIL import Image

from babft_image_painter.image_data import (image_pixels, load_image_with_background,
                                            open_resized_image, transparent_cells)


class TransparencyBackgroundTests(unittest.TestCase):
    def test_transparent_png_pixels_use_selected_rgb_background(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "transparent.png"
            Image.new("RGBA", (2, 1), (240, 20, 10, 0)).save(path)
            result = load_image_with_background(path, 2, 1, (12, 34, 56))

        self.assertEqual(result.mode, "RGB")
        self.assertEqual(list(image_pixels(result)), [(12, 34, 56), (12, 34, 56)])

    def test_opaque_pixels_are_preserved_over_selected_background(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "opaque.png"
            Image.new("RGBA", (1, 1), (240, 20, 10, 255)).save(path)
            result = load_image_with_background(path, 1, 1, (12, 34, 56))

        self.assertEqual(result.getpixel((0, 0)), (240, 20, 10))


class TransparentCellsTests(unittest.TestCase):
    def cells(self, alphas, percent):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "image.png"
            image = Image.new("RGBA", (len(alphas), 1))
            for x, alpha in enumerate(alphas):
                image.putpixel((x, 0), (10, 20, 30, alpha))
            image.save(path)
            return transparent_cells(path, len(alphas), 1, percent)

    def test_100_percent_skips_only_fully_transparent_cells(self):
        # Cell 0 is never listed: the painter needs it for its colour probe.
        self.assertEqual(self.cells([0, 0, 1, 128, 255], 100), {1})

    def test_a_lower_percentage_skips_the_faintly_visible_too(self):
        self.assertEqual(self.cells([0, 0, 20, 128, 255], 90), {1, 2})
        self.assertEqual(self.cells([0, 0, 20, 100, 255], 50), {1, 2, 3})

    def test_an_opaque_image_skips_nothing(self):
        self.assertEqual(self.cells([255, 255, 255], 1), frozenset())


class SoftEdgeTests(unittest.TestCase):
    def edge_image(self, folder):
        path = Path(folder) / "edge.png"
        image = Image.new("RGBA", (2, 1))
        image.putpixel((0, 0), (200, 30, 30, 255))
        image.putpixel((1, 0), (0, 0, 0, 0))  # invisible, but its colour is black
        image.save(path)
        return path

    def test_shrinking_keeps_the_colour_of_a_soft_edge(self):
        with tempfile.TemporaryDirectory() as folder:
            cell = open_resized_image(self.edge_image(folder), 1, 1).getpixel((0, 0))
        self.assertLessEqual(max(abs(a - b) for a, b in zip(cell[:3], (200, 30, 30))), 2)
        self.assertAlmostEqual(cell[3], 128, delta=1)

    def test_keep_color_does_not_wash_the_edge_out_towards_the_fill_color(self):
        with tempfile.TemporaryDirectory() as folder:
            path = self.edge_image(folder)
            kept = load_image_with_background(path, 1, 1, (255, 255, 255), keep_color=True)
            filled = load_image_with_background(path, 1, 1, (255, 255, 255))
        self.assertLessEqual(max(abs(a - b) for a, b in zip(kept.getpixel((0, 0)), (200, 30, 30))), 2)
        self.assertGreater(filled.getpixel((0, 0))[1], 130)  # blended with white


if __name__ == "__main__":
    unittest.main()
