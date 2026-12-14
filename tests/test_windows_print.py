import unittest
from unittest.mock import Mock, patch

from PIL import Image

from mostrador.catalog import CatalogError
from mostrador.windows_print import LabelPrintError, PrintReceipt, _WindowsPrinter, print_label_batch


def product(name, copies, price=2600):
    return {"name": name, "copies": copies, "price_ars": price, "sale_unit": "kg", "plu": 759}


class WindowsPrintTest(unittest.TestCase):
    def test_validates_the_whole_batch_before_opening_windows(self):
        rows = [product("Crema", 1), product("Rocklets", 2, price=None)]
        with patch("mostrador.windows_print._WindowsPrinter") as backend:
            with self.assertRaisesRegex(CatalogError, "Rocklets tiene el precio pendiente"):
                print_label_batch(rows, 70, 40)
        backend.assert_not_called()

    def test_print_batch_retains_copies_and_excludes_zero(self):
        rows = [product("Crema", 1), product("Rocklets", 2), product("Excluido", 0)]
        with patch("mostrador.windows_print._WindowsPrinter") as backend:
            printer = backend.return_value
            printer.find_printer.return_value = ("NIIMBOT B3S_P", "USB001")
            print_label_batch(rows, 70, 40)
        name, port, dimensions, images, _progress = printer.send.call_args.args
        self.assertEqual((name, port, dimensions), ("NIIMBOT B3S_P", "USB001", (70, 40)))
        self.assertEqual([(image.size, copies) for image, copies in images], [((559, 320), 1), ((559, 320), 2)])

    def test_each_copy_is_one_job_and_waits_before_the_next(self):
        driver = self.fake_driver()
        pages = [(Image.new("1", (559, 320), 0), 1), (Image.new("1", (559, 320), 1), 2)]
        self.assertEqual(driver.send_pages(1, 2, "NIIMBOT B3S_P", pages, 559, 320), PrintReceipt("NIIMBOT B3S_P", (42, 43, 44)))
        self.assertEqual(driver.start_doc.call_count, 3)
        self.assertEqual(driver.start_page.call_count, 3)
        self.assertEqual(driver.end_page.call_count, 3)
        buffers = [call.args[9] for call in driver.draw.call_args_list]
        self.assertNotEqual(buffers[0], buffers[1])
        self.assertEqual(buffers[1], buffers[2])
        self.assertEqual(driver.end_doc.call_count, 3)
        self.assertEqual([call.args for call in driver.wait_for_job.call_args_list], [(2, 42), (2, 43), (2, 44)])
        driver.abort_doc.assert_not_called()

    def test_error_after_the_job_starts_aborts_without_retry(self):
        driver = self.fake_driver()
        driver.draw.side_effect = [320, 0]
        pages = [(Image.new("1", (559, 320), 0), 3)]
        with patch("mostrador.windows_print._windows_error", side_effect=LabelPrintError):
            with self.assertRaisesRegex(LabelPrintError, "1 de 3 etiquetas.*Trabajo 43.*Revisá el papel"):
                driver.send_pages(1, 2, "NIIMBOT B3S_P", pages, 559, 320)
        driver.abort_doc.assert_called_once_with(1)
        driver.end_doc.assert_called_once_with(1)
        self.assertEqual(driver.start_page.call_count, 2)

    def test_progress_confirms_a_copy_only_after_windows_dispatches_it(self):
        driver = self.fake_driver()
        driver.wait_for_job.side_effect = [None, LabelPrintError("El trabajo 43 sigue pendiente en Windows.")]
        events = []
        pages = [(Image.new("1", (559, 320)), 1), (Image.new("1", (559, 320)), 2)]
        with self.assertRaises(LabelPrintError):
            driver.send_pages(1, 2, "NIIMBOT B3S_P", pages, 559, 320, lambda *event: events.append(event))
        self.assertEqual(events, [(0, False), (0, True), (1, False)])

    def test_stalled_job_stops_before_spooling_remaining_copies(self):
        driver = self.fake_driver()
        driver.wait_for_job.side_effect = LabelPrintError("El trabajo 42 sigue pendiente en Windows.")
        with self.assertRaisesRegex(LabelPrintError, "1 de 3 etiquetas.*trabajo 42"):
            driver.send_pages(1, 2, "NIIMBOT B3S_P", [(Image.new("1", (559, 320)), 3)], 559, 320)
        driver.start_doc.assert_called_once()
        driver.abort_doc.assert_not_called()

    def test_wrong_physical_size_refuses_to_start_a_job(self):
        driver = self.fake_driver()
        driver.paper_mode = Mock(return_value=object())
        driver.create_dc = Mock(return_value=1)
        driver.delete_dc = Mock()
        driver.device_caps = Mock(side_effect=(559, 320, 203, 203, 600, 320, 0, 0))
        with self.assertRaisesRegex(LabelPrintError, "70 × 40 mm"):
            driver.send("NIIMBOT B3S_P", "USB001", (70, 40), [(Image.new("1", (559, 320)), 1)])
        driver.delete_dc.assert_called_once_with(1)
        driver.start_doc.assert_not_called()

    @staticmethod
    def fake_driver():
        driver = _WindowsPrinter.__new__(_WindowsPrinter)
        driver.start_doc = Mock(side_effect=(42, 43, 44))
        driver.start_page = Mock(return_value=1)
        driver.draw = Mock(return_value=320)
        driver.end_page = Mock(return_value=1)
        driver.end_doc = Mock(return_value=1)
        driver.abort_doc = Mock(return_value=1)
        driver.wait_for_job = Mock()
        return driver
