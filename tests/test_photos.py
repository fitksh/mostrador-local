import unittest

from mostrador.photos import photo_geometry


class PhotoGeometryTest(unittest.TestCase):
    def test_centers_when_columns_are_already_visible(self):
        self.assertEqual(
            photo_geometry((0, 0, 1920, 1032), (1513, 1743)),
            (960, 760, 480, 120),
        )

    def test_shifts_left_to_keep_columns_visible(self):
        self.assertEqual(
            photo_geometry((0, 0, 1280, 760), (850, 1080)),
            (822, 700, 14, 14),
        )

    def test_narrows_to_fit_on_a_smaller_screen(self):
        self.assertEqual(
            photo_geometry((0, 0, 1024, 728), (610, 840)),
            (582, 668, 14, 14),
        )

    def test_uses_right_side_when_the_left_is_too_narrow(self):
        self.assertEqual(
            photo_geometry((0, 0, 1280, 760), (180, 410)),
            (842, 700, 424, 14),
        )

    def test_uses_absolute_coordinates_on_a_monitor_to_the_left(self):
        self.assertEqual(
            photo_geometry((-1280, 0, 0, 760), (-430, -200)),
            (822, 700, -1266, 14),
        )

    def test_fits_the_height_of_a_netbook_screen(self):
        self.assertEqual(photo_geometry((0, 0, 1024, 600), None), (960, 540, 32, 14))
