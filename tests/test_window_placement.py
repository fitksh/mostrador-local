import unittest

from mostrador.window_placement import centered_geometry


class PlacementTests(unittest.TestCase):
    def test_center_in_secondary_monitor_with_negative_origin(self):
        self.assertEqual(centered_geometry(600, 400, (-1600, 40, 0, 1040)),
                         (600, 400, -1108, 316))

    def test_clip_to_work_area_including_window_frame(self):
        width, height, x, y = centered_geometry(1800, 900, (0, 0, 1366, 720))
        self.assertGreaterEqual(min(x, y), 0)
        self.assertLessEqual(x + width + 16, 1366)
        self.assertLessEqual(y + height + 48, 720)

    def test_height_limit_before_centering(self):
        self.assertEqual(centered_geometry(420, 800, (20, 20, 1020, 920), 500),
                         (420, 500, 302, 196))
