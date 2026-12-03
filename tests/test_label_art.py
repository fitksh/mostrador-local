import csv
import io
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from PIL import Image, ImageOps

from mostrador.catalog import CatalogError
from mostrador.label_art import DEFAULT_HEIGHT_MM, DEFAULT_WIDTH_MM, export_label_bundle, render_label


def pending(**updates):
    row = {"id": 809, "name": "Rocklets grandes", "presentation": "", "sale_unit": "kg", "plu": 809,
           "price_ars": 20000, "copies": 3, "profile": "aura-local", "revision": "sha"}
    return {**row, **updates}


class LabelArtTest(unittest.TestCase):
    def test_shelf_label_uses_full_roll_and_exports_the_preview(self):
        row = pending(name="Aceite de coco neutro Entrenuts 1000 cc", price_ars=18000, plu=9000, copies=1)
        dimensions = DEFAULT_WIDTH_MM, DEFAULT_HEIGHT_MM
        self.assertEqual(dimensions, (70, 40))
        image, overflow = render_label(row, *dimensions)
        self.assertFalse(overflow)
        self.assertEqual(image.size, (559, 320))
        ink = ImageOps.invert(image.convert("L"))
        name = ink.crop((0, 0, 559, 150)).getbbox()
        price = ink.crop((0, 160, 355, 278)).getbbox()
        self.assertGreater(name[3] - name[1], 55)
        self.assertGreater(price[3] - price[1], 50)
        code = ink.crop((400, 185, 559, 278)).getbbox()
        self.assertIsNotNone(code)
        self.assertLess(code[2] - code[0], 90)
        self.assertGreaterEqual(code[3] - code[1], 21)
        without_plu, _ = render_label({**row, "plu": None}, *dimensions)
        self.assertIsNone(ImageOps.invert(without_plu.convert("L")).crop((400, 185, 559, 278)).getbbox())

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lote.zip"
            export_label_bundle(path, [row], *dimensions)
            with ZipFile(path) as bundle, Image.open(io.BytesIO(bundle.read("etiqueta-809.png"))) as exported:
                self.assertEqual(exported.mode, "1")
                self.assertAlmostEqual(exported.info["dpi"][0], 203, places=1)
                self.assertEqual(exported.tobytes(), image.tobytes())

    def test_shelf_label_fits_long_name_and_maximum_supported_price(self):
        row = pending(name="Mezcla de frutos secos " * 10, price_ars=999_999_999_999, plu=999999)
        image, overflow = render_label(row, 70, 40)
        self.assertFalse(overflow)
        left, top, right, bottom = ImageOps.invert(image.convert("L")).getbbox()
        self.assertGreaterEqual(left, 16)
        self.assertGreaterEqual(top, 16)
        self.assertLessEqual(right, 559 - 16)
        self.assertLessEqual(bottom, 320 - 16)

    def test_bundle_reuses_rendered_image_and_preserves_copies(self):
        row = pending()
        expected, overflow = render_label(row, 50, 30)
        self.assertFalse(overflow)
        self.assertEqual(expected.size, (400, 240))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lote.zip"
            export_label_bundle(path, [row, pending(id=42, copies=0)], 50, 30)
            with ZipFile(path) as bundle:
                manifest = list(csv.DictReader(io.StringIO(bundle.read("lote.csv").decode("utf-8-sig"))))
                self.assertEqual([(line["id_producto"], line["copias"]) for line in manifest], [("809", "3")])
                with Image.open(io.BytesIO(bundle.read("etiqueta-809.png"))) as exported:
                    self.assertEqual(exported.mode, "1")
                    self.assertEqual(exported.tobytes(), expected.tobytes())

    def test_invalid_batch_preserves_existing_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lote.zip"
            path.write_bytes(b"lote anterior")
            cases = (pending(id=1, price_ars=None), pending(id=1, name="Nombre demasiado largo " * 10))
            for row in cases:
                with self.subTest(row=row["price_ars"]), self.assertRaises(CatalogError):
                    export_label_bundle(path, [pending(), row], 50, 30)
                self.assertEqual(path.read_bytes(), b"lote anterior")
                self.assertEqual(list(Path(tmp).iterdir()), [path])

    def test_presentation_does_not_affect_preview_or_export(self):
        candle = pending(name="Vela floral lavanda")
        expected, _ = render_label(candle, 50, 30)
        row = {**candle, "presentation": "Detalle largo que no debe imprimirse " * 80}
        rendered, overflow = render_label(row, 50, 30)
        self.assertFalse(overflow)
        self.assertEqual(rendered.tobytes(), expected.tobytes())
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "lote.zip"
            export_label_bundle(path, [row], 50, 30)
            with ZipFile(path) as bundle:
                with Image.open(io.BytesIO(bundle.read("etiqueta-809.png"))) as exported:
                    self.assertEqual(exported.tobytes(), expected.tobytes())
