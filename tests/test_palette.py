import unittest

from PIL import Image

from babft_image_painter.image_data import image_pixels, simplify_palette


class SimplifyPaletteTests(unittest.TestCase):
    def make(self):
        image = Image.new("RGBA", (4, 1))
        for x, color in enumerate([(100, 100, 100, 255), (102, 101, 99, 255),
                                    (200, 40, 10, 255), (255, 255, 255, 255)]):
            image.putpixel((x, 0), color)
        return image

    def test_global_cluster_uses_frequency_weighted_source_medoid(self):
        image = Image.new("RGB", (4, 1))
        image.putdata([(20, 20, 20), (21, 21, 21), (21, 21, 21), (21, 21, 21)])
        merged, before, after = simplify_palette(image, (255, 255, 255), 4)
        self.assertEqual((before, after), (2, 1))
        self.assertEqual(set(image_pixels(merged)), {(21, 21, 21)})

    def test_fast_mode_preserves_sharp_boundaries(self):
        image = Image.new("RGB", (4, 1))
        expected = [(20, 20, 20), (20, 20, 20), (180, 20, 20), (180, 20, 20)]
        image.putdata(expected)
        merged, before, after = simplify_palette(image, (255, 255, 255), 4)
        self.assertEqual((before, after), (2, 2))
        self.assertEqual(list(image_pixels(merged)), expected)

    def test_transparent_pixels_are_baked_onto_the_background(self):
        image = Image.new("RGBA", (1, 1), (0, 0, 0, 0))
        merged, _before, _after = simplify_palette(image, (255, 255, 255), 2)
        self.assertEqual(merged.getpixel((0, 0)), (255, 255, 255))


if __name__ == "__main__":
    unittest.main()
