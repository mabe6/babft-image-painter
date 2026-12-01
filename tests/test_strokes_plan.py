import unittest

from babft_image_painter.strokes import (
    count_new, plan_raster_strokes, trim_strokes)


class StrokePlanTests(unittest.TestCase):
    def test_trim_resumes_at_the_first_unpainted_cell(self):
        strokes = plan_raster_strokes(list(range(12)), 4)
        total = count_new(strokes)
        for done in range(total + 1):
            self.assertEqual(count_new(trim_strokes(strokes, done)), total - done)












    def test_raster_scan_skips_long_prepainted_run_with_a_gap(self):
        strokes = plan_raster_strokes(
            list(range(16)), 8, already_painted={3, 4, 5})
        points = [[step[:2] for step in stroke] for stroke in strokes]
        self.assertEqual(points, [
            [(0, 0), (1, 0), (2, 0), (3, 0)],
            # After a long skipped run the next drag starts on the first
            # new cell itself (teleport), not on the last correct cell.
            [(6, 0), (7, 0), (7, 1), (6, 1), (5, 1),
             (4, 1), (3, 1), (2, 1), (1, 1), (0, 1)],
        ])
        self.assertEqual([step[2] for step in strokes[0]],
                         [True, True, True, False])

    def test_raster_scan_keeps_short_prepainted_run_inside_drag(self):
        strokes = plan_raster_strokes(
            list(range(8)), 8, already_painted={3, 4})
        self.assertEqual(len(strokes), 1)
        self.assertEqual([step[:2] for step in strokes[0]],
                         [(x, 0) for x in range(8)])
        self.assertEqual([step[2] for step in strokes[0]],
                         [True] * 8)

    def test_blank_cell_between_correct_cells_stays_in_one_held_route(self):
        strokes = plan_raster_strokes([0, 1, 2], 3, already_painted={0, 2})
        self.assertEqual(strokes, [[(0, 0, True), (1, 0, True), (2, 0, True)]])

    def test_isolated_correct_one_or_two_cell_components_stay_skipped(self):
        strokes = plan_raster_strokes(
            [0, 1, 6, 7], 8, already_painted={0, 1})
        flattened = [step for stroke in strokes for step in stroke]
        self.assertEqual([step[:2] for step in flattened], [(6, 0), (7, 0)])
        self.assertTrue(all(step[2] for step in flattened))

    def test_raster_scan_alternates_full_rows(self):
        strokes = plan_raster_strokes(list(range(18)), 6)
        self.assertEqual(strokes, [[
            *((x, 0, True) for x in range(6)),
            *((x, 1, True) for x in range(5, -1, -1)),
            *((x, 2, True) for x in range(6)),
        ]])




class BridgeTests(unittest.TestCase):
    def test_short_gap_of_bridgeable_cells_joins_two_strokes(self):
        from babft_image_painter.strokes import plan_raster_strokes
        plain = plan_raster_strokes([0, 1, 4, 5], 10)
        self.assertEqual(len(plain), 2)
        joined = plan_raster_strokes([0, 1, 4, 5], 10, bridgeable={2, 3}, max_bridge=2)
        self.assertEqual(joined, [[(0, 0, True), (1, 0, True), (2, 0, False),
                                   (3, 0, False), (4, 0, True), (5, 0, True)]])

    def test_gap_longer_than_the_limit_or_not_bridgeable_stays_split(self):
        from babft_image_painter.strokes import plan_raster_strokes
        self.assertEqual(len(plan_raster_strokes(
            [0, 4], 10, bridgeable={1, 2, 3}, max_bridge=2)), 2)
        self.assertEqual(len(plan_raster_strokes(
            [0, 1, 4, 5], 10, bridgeable={2}, max_bridge=2)), 2)

    def test_diagonal_neighbours_join_through_one_edge_cell(self):
        from babft_image_painter.strokes import _bridge_path
        self.assertEqual(_bridge_path((0, 0), (1, 1), {(1, 0)}, 2), [(1, 0)])
        self.assertEqual(_bridge_path((0, 0), (1, 1), {(0, 1)}, 2), [(0, 1)])
        self.assertIsNone(_bridge_path((0, 0), (1, 1), set(), 2))


if __name__ == "__main__":
    unittest.main()
