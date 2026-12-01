import unittest

from babft_image_painter.audit import OK, UNPAINTED, WRONG, audit, classify


class ClassifyTests(unittest.TestCase):
    def test_cell_matching_its_measured_look_is_ok(self):
        # Typed 165,247,247 shows as 203,255,255 in the game.
        self.assertEqual(classify((205, 255, 253), (165, 247, 247), (203, 255, 255), 12), OK)

    def test_typed_rgb_alone_does_not_pass_when_the_look_differs(self):
        self.assertEqual(classify((165, 247, 247), (165, 247, 247), (203, 255, 255), 12,
                                  baseline_pixel=(255, 255, 255)), WRONG)

    def test_cell_still_like_its_prepaint_scan_is_unpainted(self):
        self.assertEqual(classify((255, 255, 255), (20, 60, 200), (40, 90, 230), 12,
                                  baseline_pixel=(254, 255, 255)), UNPAINTED)

    def test_without_a_look_a_changed_cell_is_accepted(self):
        self.assertEqual(classify((60, 100, 240), (20, 60, 200), None, 12,
                                  baseline_pixel=(255, 255, 255)), OK)
        self.assertEqual(classify((255, 255, 255), (20, 60, 200), None, 12,
                                  baseline_pixel=(255, 255, 255)), UNPAINTED)


class AuditTests(unittest.TestCase):
    def test_audit_flags_only_cells_off_their_look_once_each(self):
        looks = {(20, 60, 200): (40, 90, 230)}
        samples = [(0, (41, 91, 229), (20, 60, 200)),
                   (1, (255, 255, 255), (20, 60, 200)),
                   (1, (255, 255, 255), (20, 60, 200))]
        flagged = audit(samples, looks, 12, baseline={0: (255, 255, 255), 1: (255, 255, 255)})
        self.assertEqual([(item["index"], item["reason"]) for item in flagged],
                         [(1, UNPAINTED)])


if __name__ == "__main__":
    unittest.main()
