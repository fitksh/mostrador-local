import unittest

from mostrador.photos import photo_geometry


class PhotoGeometryTest(unittest.TestCase):
    def test_centers_when_columns_are_already_visible(self):
        self.assertEqual(
            photo_geometry((0, 0, 1920, 1032), (1513, 1743)),
            (700, 550, 610, 225),
        )

    def test_shifts_left_to_keep_columns_visible(self):
        self.assertEqual(
            photo_geometry((0, 0, 1280, 760), (850, 1080)),
            (700, 550, 136, 89),
        )

    def test_narrows_to_fit_on_a_smaller_screen(self):
        self.assertEqual(
            photo_geometry((0, 0, 1024, 728), (610, 840)),
            (582, 550, 14, 73),
        )

    def test_uses_right_side_when_the_left_is_too_narrow(self):
        self.assertEqual(
            photo_geometry((0, 0, 1280, 760), (180, 410)),
            (700, 550, 424, 89),
        )

    def test_uses_absolute_coordinates_on_a_monitor_to_the_left(self):
        self.assertEqual(
            photo_geometry((-1280, 0, 0, 760), (-430, -200)),
            (700, 550, -1144, 89),
        )
