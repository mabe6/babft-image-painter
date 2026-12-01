import tempfile
import unittest
from pathlib import Path

from PIL import Image

from babft_image_painter.image_data import image_pixels, load_image_with_background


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


if __name__ == "__main__":
    unittest.main()