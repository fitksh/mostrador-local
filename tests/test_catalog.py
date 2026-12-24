import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from mostrador.catalog import LEGACY_PROFILE, Catalog, CatalogError, CatalogReduction, make_snapshot


def product(product_id, **fields):
    return {
        "id": product_id, "name": "Chía orgánica", "presentation": "Bolsa de 100 g",
        "sale_unit": "unidad", "price_ars": 1250, "barcode": "000123", "plu": product_id,
        "active": True, "category_active": True, **fields,
    }


def sales_product(product_id, **fields):
    row = product(product_id)
    del row["plu"]
    return {
        **row, "internal_code": f"DYS-{product_id:06d}", "is_web_visible": True,
        "sale_mode": "unit", "category": {"id": 1, "name": "Prueba"},
        "legacy_plu_codes": [product_id], "thumbnail_png": None, **fields,
    }


def use_previous_schema(db, version):
    with closing(db.connect()) as conn, conn:
        conn.executescript(f"""
            DROP TABLE legacy_plu;
            DROP TABLE sales_product;
            DROP TABLE cart_favorite;
            DROP TABLE catalog_application;
            DROP TABLE label_dispatch;
            ALTER TABLE revision DROP COLUMN schema_version;
            PRAGMA user_version = {version};
        """)
        if version == 1:
            conn.execute("DROP TABLE label_queue")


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

    def test_sale_label_dispatch_survives_restart_and_only_finishes_claimed_rows(self):
        self.write([sales_product(1), sales_product(2)], profile=None)
        self.db.import_file(self.file)
        self.write([sales_product(1, price_ars=1500), sales_product(2, price_ars=1500)],
                   when="2026-11-30T20:01:00-03:00", profile=None)
        self.db.import_file(self.file)
        self.db.set_label_copies(1, 3)
        batch_id = self.db.claim_labels(tuple(self.db.labels()))
        reopened = Catalog(self.db.path)
        self.assertEqual(reopened.applied_status()[2], 4)
        self.assertTrue(all(row["batch_id"] == batch_id for row in reopened.labels()))
        with self.assertRaises(CatalogError):
            reopened.claim_labels(tuple(reopened.labels()))
        self.assertFalse(reopened.import_file(self.file))

        self.write([sales_product(1, price_ars=1800), sales_product(2, price_ars=1500)],
                   when="2026-11-30T20:02:00-03:00", profile=None)
        reopened.import_file(self.file)
        reopened.finish_labels(batch_id)
        self.assertEqual([(r["id"], r["price_ars"], r["copies"], r["batch_id"]) for r in reopened.labels()],
                         [(1, 1800, 3, None)])
        second_batch = reopened.claim_labels(tuple(reopened.labels()))
        reopened.resolve_label(1, second_batch, reprint=True)
        self.assertIsNone(reopened.labels()[0]["batch_id"])
        reopened.finish_labels(second_batch)
        self.assertEqual(reopened.applied_status()[2], 3)

    def test_interrupted_dispatch_keeps_only_unconfirmed_copies(self):
        self.write([sales_product(1), sales_product(2), sales_product(3)], profile=None)
        self.db.import_file(self.file)
        self.db.set_label_copies(1, 2)
        self.db.set_label_copies(2, 3)
        self.db.set_label_copies(3, 1)
        batch_id = self.db.claim_labels(tuple(self.db.labels()))
        # Se confirmaron las dos copias del primero y una del segundo antes del corte.
        for product_id in (1, 1, 2):
            self.db.record_label_printed(batch_id, product_id)
        self.db.release_labels(batch_id, [3])

        reopened = Catalog(self.db.path)
        self.assertEqual([(r["id"], r["copies"], r["batch_id"]) for r in reopened.labels()],
                         [(2, 2, batch_id), (3, 1, None)])
        self.assertEqual(reopened.applied_status()[2], 3)
        reopened.record_label_printed("otro-envio", 2)
        self.assertEqual(reopened.labels()[0]["copies"], 2)
        reopened.resolve_label(2, batch_id, reprint=True)
        self.assertEqual([(r["id"], r["copies"], r["batch_id"]) for r in reopened.labels()],
                         [(2, 2, None), (3, 1, None)])

    def test_sales_cache_without_label_role_preserves_hidden_prior_selection(self):
        self.write([sales_product(1)], profile=None)
        self.db.import_file(self.file)
        self.db.add_label(1)
        secondary = Catalog(self.db.path, label_station=False)
        self.write([sales_product(1), sales_product(2)], when="2026-11-30T20:01:00-03:00", profile=None)
        secondary.import_file(self.file)
        self.assertFalse(secondary.labels())
        self.assertFalse(secondary.selected_label_ids())
        self.assertEqual(secondary.applied_status()[2], 0)
        with self.assertRaises(CatalogError):
            secondary.set_label_copies(1, 1)
        self.assertEqual(self.db.selected_label_ids(), {1})

    def test_setting_copies_adds_a_product_directly_from_catalog(self):
        self.write([product(1), product(2, price_ars=None), product(3, active=False)])
        self.db.import_file(self.file)
        self.db.set_label_copies(1, 0)
        self.assertEqual(self.db.labels(), [])

        self.db.set_label_copies(1, 3)
        self.assertEqual([(row["id"], row["copies"], row["reason"]) for row in self.db.labels()], [(1, 3, "Manual")])
        self.db.set_label_copies(1, 0)
        self.assertEqual(self.db.selected_label_ids(), set())
        for product_id in (2, 3):
            with self.assertRaisesRegex(CatalogError, "activo y tener precio"):
                self.db.set_label_copies(product_id, 1)
        self.assertEqual([row["id"] for row in self.db.labels()], [1])

    def test_search_restart_and_duplicate_import(self):
        self.write([product(42), product(43, name="Anís", presentation="Frasco de 250 g", barcode="000555", plu=None, price_ars=None)])
        self.assertTrue(self.db.import_file(self.file))
        reopened = Catalog(self.db.path)
        self.assertFalse(reopened.import_file(self.file))
        for term in ("CHIA organica", "100 g", "000123"):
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
                self.assertEqual(self.db.sale_product(42)["price_ars"], 1250)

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

    def test_manual_import_reviews_reduction_and_rejects_zero_active(self):
        original = self.write([product(1), product(2), product(3)])
        self.db.import_file(self.file)
        self.write([product(1, active=False)], when="2026-11-30T21:00:00-03:00")
        with self.assertRaisesRegex(CatalogError, "no tiene productos activos"):
            self.db.import_file(self.file)
        self.write([product(1)], when="2026-11-30T21:00:00-03:00")
        with self.assertRaises(CatalogReduction) as error:
            self.db.import_file(self.file)
        self.assertEqual(self.db.revision().revision, original["revision"])
        self.assertTrue(self.db.import_file(self.file, approval=error.exception.approval))

    def test_backup_and_updated_revision(self):
        self.write([product(42), product(43)])
        self.db.import_file(self.file)
        backup = self.root / "respaldo.sqlite3"
        self.db.backup(backup)
        self.write([product(42, price_ars=1400), product(44, category_active=False)], when="2026-11-30T21:00:00-03:00")
        self.assertTrue(self.db.import_file(self.file))
        self.assertEqual([p["id"] for p in self.db.search("")], [42])
        self.assertFalse(self.db.sale_product(44)["active"])
        self.assertIsNone(self.db.sale_product(43))
        self.assertEqual(Catalog(backup).sale_product(42)["price_ars"], 1250)
        self.assertEqual(self.db.sale_product(42)["price_ars"], 1400)

    def test_label_queue_compares_catalog_and_keeps_quantities(self):
        self.write([product(42), product(43), product(44, active=False)])
        self.db.import_file(self.file)
        self.assertFalse(self.db.labels())

        updated = [product(42, price_ars=1600), product(43, barcode="000555"), product(44), product(45)]
        self.write(updated, when="2026-11-30T21:00:00-03:00")
        self.db.import_file(self.file)
        labels = {row["id"]: row for row in self.db.labels()}
        self.assertEqual(labels.keys(), {42, 44, 45})
        self.assertEqual(labels[42]["previous_price_ars"], 1250)
        self.assertEqual(labels[42]["price_ars"], 1600)
        self.db.set_label_copies(42, 3)
        self.assertFalse(self.db.import_file(self.file))

        self.write([product(42, price_ars=1700), product(43, barcode="000555"), product(44, category_active=False)],
                   when="2026-11-30T22:00:00-03:00")
        self.db.import_file(self.file)
        reopened = Catalog(self.db.path)
        self.assertEqual([(r["id"], r["copies"], r["previous_price_ars"], r["price_ars"]) for r in reopened.labels()],
                         [(42, 3, 1250, 1700)])
        reopened.add_label(43)
        reopened.add_label(43)
        reopened.add_label(44)
        self.assertEqual({r["id"]: r["reason"] for r in reopened.labels()}, {42: "Cambio", 43: "Manual"})

    def test_selecting_labels_in_bulk_persists_and_keeps_existing_quantities(self):
        self.write([product(42), product(43), product(44, active=False), product(45, price_ars=None)])
        self.db.import_file(self.file)
        self.db.add_label(42)
        self.db.set_label_copies(42, 4)
        self.db.set_labels_selected([42, 43, 44, 45, 404], True)
        self.assertEqual(self.db.selected_label_ids(), {42, 43})
        self.assertEqual({row["id"]: row["copies"] for row in self.db.labels()}, {42: 4, 43: 1})

        self.db.set_labels_selected([42, 44], False)
        reopened = Catalog(self.db.path)
        self.assertEqual(reopened.selected_label_ids(), {43})
        reopened.set_labels_selected([42], True)
        self.assertEqual({row["id"]: row["copies"] for row in reopened.labels()}, {42: 1, 43: 1})

    def test_presentation_changes_are_searchable_without_adding_labels(self):
        self.write([product(42, presentation="Bolsa chica")])
        self.db.import_file(self.file)
        self.write([product(42, presentation="Presentación nueva")], when="2026-11-30T21:00:00-03:00")
        self.db.import_file(self.file)
        self.assertEqual(self.db.search("presentacion nueva")[0]["id"], 42)
        self.assertFalse(self.db.labels())

    def test_v1_catalog_is_backed_up_and_migrated(self):
        self.write([product(42)])
        self.db.import_file(self.file)
        previous = self.db.revision()
        use_previous_schema(self.db, 1)
        restored = Catalog(self.db.path)
        self.assertEqual(restored.revision(), previous)
        self.assertFalse(restored.labels())
        with closing(sqlite3.connect(self.root / "catalogo-antes-etiquetas.sqlite3")) as backup:
            self.assertEqual(backup.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(backup.execute("SELECT revision FROM revision").fetchone()[0], previous.revision)

    def test_sales_fields_ignore_plu_codes_and_block_unpriced_or_inactive_rows(self):
        self.write([
            sales_product(42, legacy_plu_codes=[7, 42], is_web_visible=False, price_ars=1250),
            sales_product(43, legacy_plu_codes=[7], barcode="000007", price_ars=None),
            sales_product(44, legacy_plu_codes=[], category_active=False, barcode="000044"),
            sales_product(45, legacy_plu_codes=[], sale_mode="weight", sale_unit="100 gr",
                          barcode="000045", name="Sésamo"),
        ], profile=None)
        self.db.import_file(self.file)
        rows = self.db.search("000007")
        self.assertEqual([row["id"] for row in rows], [43])
        self.assertIsNone(rows[0]["price_ars"])
        self.assertFalse(rows[0]["sale_eligible"])
        shared = self.db.sale_product(42)
        self.assertTrue(shared["sale_eligible"])
        self.assertFalse(shared["is_web_visible"])
        self.assertEqual(shared["legacy_plu_codes"], "7, 42")
        self.assertEqual(shared["internal_code"], "DYS-000042")
        self.assertNotIn(42, [row["id"] for row in self.db.search("7")])
        self.assertFalse(self.db.search("000044")[0]["sale_eligible"])
        self.assertNotIn(44, [row["id"] for row in self.db.search("")])
        self.assertEqual(self.db.search("sesamo")[0]["sale_mode"], "weight")

    def test_restore_recovers_catalog_without_rolling_back_local_data_or_labels(self):
        self.write([product(42)], profile=LEGACY_PROFILE)
        self.db.import_file(self.file)
        self.db.add_label(42)
        use_previous_schema(self.db, 2)
        self.db = Catalog(self.db.path)
        backup = self.root / "catalogo-antes-catalogo-venta.sqlite3"
        original = backup.read_bytes()
        self.assertEqual(self.db.revision().profile, LEGACY_PROFILE)
        self.assertEqual(self.db.labels()[0]["copies"], 1)
        self.write([sales_product(42, price_ars=1600)], profile=None)
        self.db.import_file(self.file)
        self.db.set_label_copies(42, 4)
        with closing(self.db.connect()) as conn, conn:
            conn.execute("CREATE TABLE orders (id INTEGER PRIMARY KEY)")
            conn.execute("CREATE TABLE sales (id INTEGER PRIMARY KEY)")
            conn.execute("INSERT INTO orders VALUES (17)")
            conn.execute("INSERT INTO sales VALUES (18)")
        self.db.restore_catalog(backup)
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(self.db.revision().profile, LEGACY_PROFILE)
        self.assertEqual(self.db.search("000123")[0]["price_ars"], 1250)
        self.assertEqual(self.db.labels()[0]["copies"], 4)
        with closing(self.db.connect()) as conn:
            self.assertEqual(conn.execute("SELECT id FROM orders").fetchone()[0], 17)
            self.assertEqual(conn.execute("SELECT id FROM sales").fetchone()[0], 18)
            self.assertEqual(conn.execute("SELECT count(*) FROM legacy_plu").fetchone()[0], 0)


if __name__ == "__main__":
    unittest.main()
