import csv
import io
import tempfile
import unittest
from pathlib import Path
from zipfile import ZipFile

from PIL import Image

from mostrador.catalog import CatalogError
from mostrador.label_art import export_label_bundle, render_label


def pending(**updates):
    row = {"id": 809, "name": "Rocklets grandes", "presentation": "", "sale_unit": "kg", "plu": 809,
           "price_ars": 20000, "copies": 3, "profile": "aura-local", "revision": "sha"}
    return {**row, **updates}


class LabelArtTest(unittest.TestCase):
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
