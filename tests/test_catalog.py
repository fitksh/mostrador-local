import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from mostrador.catalog import Catalog, CatalogError, make_snapshot


def product(product_id, **fields):
    return {
        "id": product_id, "name": "Chía orgánica", "presentation": "Bolsa de 100 g",
        "sale_unit": "unidad", "price_ars": 1250, "barcode": "000123", "plu": product_id,
        "active": True, "category_active": True, **fields,
    }


class CatalogTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.file = self.root / "catalogo.json"
        self.db = Catalog(self.root / "catalogo.sqlite3")

    def write(self, rows, when="2026-11-30T20:00:00-03:00", profile="aura-piloto"):
        snapshot = make_snapshot(profile, when, rows)
        self.file.write_text(json.dumps(snapshot), encoding="utf-8")
        return snapshot

    def test_search_restart_and_duplicate_import(self):
        self.write([product(42), product(43, name="Anís", presentation="Frasco de 250 g", barcode="000555", plu=None, price_ars=None)])
        self.assertTrue(self.db.import_file(self.file))
        reopened = Catalog(self.db.path)
        self.assertFalse(reopened.import_file(self.file))
        for term in ("CHIA organica", "100 g", "000123", "000042"):
            self.assertEqual(reopened.search(term)[0]["id"], 42)
        self.assertIsNone(reopened.search("anis")[0]["price_ars"])
        self.assertIsNone(reopened.search("anis")[0]["plu"])
        self.assertEqual(reopened.search("000123")[0]["barcode"], "000123")

    def test_bad_snapshots_keep_last_good_revision(self):
        snapshot = self.write([product(42)])
        self.db.import_file(self.file)
        cases = (
            "{",
            json.dumps({**snapshot, "count": 2}),
            json.dumps({**snapshot, "products": [product(42, price_ars=3000)]}),
            json.dumps(make_snapshot("aura-piloto", "2026-11-30T21:00:00-03:00", [product(42), product(43, plu=42)])),
            json.dumps(make_snapshot("aura-otra", "2026-11-30T21:00:00-03:00", [product(42)])),
            json.dumps(make_snapshot("aura-piloto", "2026-11-29T21:00:00-03:00", [product(42, price_ars=3000)])),
        )
        for data in cases:
            with self.subTest(data=data[:80]):
                self.file.write_text(data, encoding="utf-8")
                with self.assertRaises(CatalogError):
                    self.db.import_file(self.file)
                self.assertEqual(self.db.revision().revision, snapshot["revision"])
                self.assertEqual(self.db.search("42")[0]["price_ars"], 1250)

    def test_rollback_after_deleting_previous_rows(self):
        self.write([product(42)])
        self.db.import_file(self.file)
        previous = self.db.revision()
        with closing(self.db.connect()) as conn, conn:
            conn.executescript("""
                CREATE TRIGGER simulated_error BEFORE INSERT ON product
                WHEN NEW.id = 44 BEGIN SELECT RAISE(ABORT, 'simulated error'); END;
            """)
        self.write([product(43), product(44)], when="2026-11-30T21:00:00-03:00")
        with self.assertRaises(sqlite3.IntegrityError):
            self.db.import_file(self.file)
        self.assertEqual(self.db.revision(), previous)
        self.assertEqual([p["id"] for p in self.db.search("")], [42])

    def test_backup_and_updated_revision(self):
        self.write([product(42), product(43)])
        self.db.import_file(self.file)
        backup = self.root / "respaldo.sqlite3"
        self.db.backup(backup)
        self.write([product(42, price_ars=1400), product(44, category_active=False)], when="2026-11-30T21:00:00-03:00")
        self.assertTrue(self.db.import_file(self.file))
        self.assertEqual([p["id"] for p in self.db.search("")], [42])
        self.assertFalse(self.db.search("44")[0]["active"])
        self.assertFalse(self.db.search("43"))
        self.assertEqual(Catalog(backup).search("42")[0]["price_ars"], 1250)
        self.assertEqual(self.db.search("42")[0]["price_ars"], 1400)


if __name__ == "__main__":
    unittest.main()
