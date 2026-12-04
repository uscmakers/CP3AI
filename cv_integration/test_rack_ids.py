import unittest
from unittest.mock import patch

import cv2
import numpy as np

from rack_ids import IdleRackScanner, assign_rack_ids, rescan_rack_ids


class RackIdTests(unittest.TestCase):
    def setUp(self):
        self.slots = np.float32([(0, 0), (1, 0), (2, 0), (3, 0),
                                 (.5, 1), (1.5, 1), (2.5, 1),
                                 (1, 2), (2, 2), (1.5, 3)])

    def test_row_order_survives_rotation_perspective_and_shuffled_detections(self):
        transform = np.array([[4., -30., 170.], [32., 5., 45.], [.04, -.08, 1.]])
        centers = cv2.perspectiveTransform(self.slots[None], transform)[0]
        permutation = [9, 4, 6, 8, 5, 2, 7, 1, 0, 3]
        openings = [{"cup_id": 99, "center_px": centers[index].tolist()} for index in permutation]
        assigned = assign_rack_ids(openings, (centers[9] + 1, centers[0] - 1))
        self.assertEqual([opening["cup_id"] for opening in assigned], list(range(10)))
        np.testing.assert_array_equal([opening["center_px"] for opening in assigned], centers)
        self.assertTrue(all(opening["cup_id"] == 99 for opening in openings))

    def test_incomplete_or_invalid_rack_cannot_shift_ids(self):
        centers = self.slots * 30
        openings = [{"center_px": center.tolist()} for center in centers]
        anchors = (centers[9], centers[0])
        with self.assertRaisesRegex(ValueError, "needs 10 openings"):
            assign_rack_ids(openings[1:], anchors)
        with self.assertRaisesRegex(ValueError, "Select the tips"):
            assign_rack_ids(openings, (centers[5], centers[0]))
        openings[5]["center_px"] = openings[4]["center_px"]
        with self.assertRaisesRegex(ValueError, "do not fit"):
            assign_rack_ids(openings, anchors)

    def test_moved_rack_preserves_bottom_left_order(self):
        centers = self.slots * 30 + (90, 110)
        calibrated = [{"cup_id": i, "center_px": center.tolist()} for i, center in enumerate(centers)]
        transform = cv2.getRotationMatrix2D((130, 140), 20, 1.)
        transform[:, 2] += (40, 30)
        moved = cv2.transform(centers[None], transform)[0]
        unordered = [{"center_px": center.tolist()} for center in moved[::-1]]
        assigned = rescan_rack_ids(unordered, calibrated)
        np.testing.assert_array_equal([opening["center_px"] for opening in assigned], moved)

    def test_removed_cups_leave_gaps_and_unknown_partial_racks_are_rejected(self):
        centers = self.slots * 30
        calibrated = [{"cup_id": i, "center_px": center.tolist()} for i, center in enumerate(centers)]
        surviving_ids = [9, 7, 1, 5]
        survivors = [{"center_px": centers[i].tolist()} for i in surviving_ids]
        assigned = rescan_rack_ids(survivors, calibrated)
        self.assertEqual([opening["cup_id"] for opening in assigned], sorted(surviving_ids))
        for survivor in survivors:
            survivor["center_px"][0] += 120
        with self.assertRaisesRegex(ValueError, "does not match"):
            rescan_rack_ids(survivors, calibrated)

    def test_idle_scan_rejects_distorted_opening_before_publishing_a_real_move(self):
        centers = self.slots * 30 + (40, 40)
        original = [{"cup_id": i, "center_px": center.tolist(), "axes_px": [24., 24.]}
                    for i, center in enumerate(centers)]
        scanner = IdleRackScanner(original, (0, 0, 180, 180), 160)
        distorted = [dict(opening) for opening in original]
        distorted[5].update(center_px=(centers[5] + (5, 0)).tolist(), axes_px=[16., 16.])
        moved = [{**opening, "center_px": (center + (12, 8)).tolist()}
                 for opening, center in zip(original, centers)]
        with patch("rack_ids.locate_rack_openings", return_value=distorted):
            for clock in (0., .5, 1.):
                self.assertIsNone(scanner.observe(None, clock))
        with patch("rack_ids.locate_rack_openings", return_value=moved):
            self.assertIsNone(scanner.observe(None, 1.5))
            self.assertIsNone(scanner.observe(None, 2.))
            self.assertEqual(scanner.observe(None, 2.5), moved)


if __name__ == "__main__":
    unittest.main()
