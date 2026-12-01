import tempfile
import unittest
from pathlib import Path

from PIL import Image

from babft_image_painter.image_data import (image_pixels, load_image_with_background,
                                            transparent_cells)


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


if __name__ == "__main__":
    unittest.main()
