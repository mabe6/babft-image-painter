import unittest

from babft_image_painter.geometry import (
    cell_centers, map_pixel_center, normalize_rectangle, offset_quad, preview_layout,
)


class GeometryTests(unittest.TestCase):
    def test_five_by_five_centers_use_outer_rectangle_boundaries(self):
        centers = cell_centers((100, 200, 600, 700))

        self.assertEqual(len(centers), 25)
        self.assertEqual(centers[0], (0, 0, 150, 250))
        self.assertEqual(centers[4], (0, 4, 550, 250))
        self.assertEqual(centers[20], (4, 0, 150, 650))
        self.assertEqual(centers[-1], (4, 4, 550, 650))

    def test_preview_starts_half_a_cell_inside_the_outer_edges(self):
        layout = preview_layout((10, 20, 29, 39), 2, 2)
        self.assertEqual(layout["x_centers"], [15, 24])
        self.assertEqual(layout["y_centers"], [25, 34])
        self.assertEqual(layout["x_lines"], [10, 19.5, 29])
        self.assertEqual(layout["y_lines"], [20, 29.5, 39])

    def test_preview_of_twenty_columns_contains_both_calibrated_ends(self):
        layout = preview_layout((692, 149, 1162, 621), 20, 20)
        self.assertEqual(len(layout["x_centers"]), 20)
        self.assertEqual(layout["x_centers"][0], 704)
        self.assertEqual(layout["x_centers"][-1], 1150)
        self.assertEqual(len(layout["x_lines"]), 21)
        # Every dot uses the same integer coordinates as the painter.
        for column in range(20):
            self.assertEqual(
                layout["x_centers"][column],
                map_pixel_center((692, 149, 1162, 621), column, 0, 20, 20)[0],
            )

    def test_preview_dot_grid_is_exactly_the_painter_mapping(self):
        rectangle = (692, 149, 1162, 621)
        layout = preview_layout(rectangle, 20, 20)
        for row in range(20):
            for column in range(20):
                self.assertEqual(
                    layout["points"][row][column],
                    map_pixel_center(rectangle, column, row, 20, 20),
                )

    def test_quad_mapping_keeps_all_four_edges_perspective_correct(self):
        quad = ((0, 0), (100, 10), (90, 100), (-10, 90))
        layout = preview_layout(quad, 2, 2)
        self.assertEqual(layout["points"], [[(23, 25), (73, 30)], [(18, 70), (68, 75)]])
        self.assertEqual(layout["vertical_lines"][0], ((0, 0), (-10, 90)))
        self.assertEqual(layout["vertical_lines"][-1], ((100, 10), (90, 100)))

    def test_normalize_rectangle_accepts_reversed_corners(self):
        self.assertEqual(
            normalize_rectangle((600, 700), (100, 200)),
            (100, 200, 600, 700),
        )

    def test_normalize_quad_rejects_a_concave_canvas(self):
        with self.assertRaisesRegex(ValueError, "convex"):
            from babft_image_painter.geometry import normalize_quad
            normalize_quad(((0, 0), (100, 0), (20, 20), (0, 100)))

    def test_corner_pixel_offsets_move_each_calibration_corner_independently(self):
        quad = ((10, 20), (110, 20), (110, 120), (10, 120))
        offsets = {
            "top_left": [-2, 1], "top_right": [3, 0],
            "bottom_right": [0, -4], "bottom_left": [1, 2],
        }
        self.assertEqual(offset_quad(quad, offsets),
                         ((8, 21), (113, 20), (110, 116), (11, 122)))

    def test_calibrated_outer_edges_place_cell_centers_half_a_cell_inside(self):
        # F5 stores the outer canvas edge, so a 19-pixel span has its two
        # 9.5-pixel cells centered 4.75 and 14.25 pixels inside that edge.
        self.assertEqual(map_pixel_center((10, 20, 29, 39), 0, 0, 2, 2), (15, 25))
        self.assertEqual(map_pixel_center((10, 20, 29, 39), 1, 1, 2, 2), (24, 34))

    def test_normalize_rectangle_rejects_zero_width(self):
        with self.assertRaises(ValueError):
            normalize_rectangle((100, 200), (100, 700))

    def test_normalize_rectangle_rejects_zero_height(self):
        with self.assertRaises(ValueError):
            normalize_rectangle((100, 200), (600, 200))

    def test_cell_centers_validates_grid_dimensions(self):
        with self.assertRaises(ValueError):
            cell_centers((0, 0, 100, 100), columns=0, rows=5)


if __name__ == "__main__":
    unittest.main()
