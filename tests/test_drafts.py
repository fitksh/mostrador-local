import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from mostrador.branding import LEGACY_NAME, OPERATIONS_FILENAME, profile_directory
from mostrador.cart import product_line
from mostrador.catalog import DATABASE_VERSION, Catalog, make_snapshot
from mostrador.drafts import OPERATIONS_VERSION, DraftCart, DraftError, DraftStore
from test_catalog import sales_product


class DraftTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / OPERATIONS_FILENAME
        self.store = DraftStore(self.path)
        self.cart = DraftCart(self.store)

    def catalog_fixture(self, catalog, minute, *products):
        path = self.root / "catalogo.json"
        snapshot = make_snapshot(None, f"2026-12-07T10:{minute:02d}:00-03:00", list(products))
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        catalog.import_file(path)
        return snapshot["revision"]

    def test_two_orders_survive_restart_and_catalog_replacement_with_same_prices(self):
        catalog_path = self.root / "catalogo.sqlite3"
        catalog = Catalog(catalog_path)
        unit = sales_product(1)
        weighed = sales_product(2, sale_mode="weight", sale_unit="100 gr", price_ars=1800)
        revision = self.catalog_fixture(catalog, 0, unit, weighed)
        self.cart.add_product(catalog.sale_product(1))
        self.cart.set_quantity(0, 2)
        self.cart.add_open(1, "Prueba", "0,25", "Acuerdo")
        first = self.cart.order
        self.cart.pause()
        self.cart.add_weight(product_line(catalog.sale_product(2)), 300)
        second = self.cart.order
        self.assertNotEqual(first.id, second.id)

        catalog_path.unlink()
        new_catalog = Catalog(catalog_path)
        self.catalog_fixture(new_catalog, 1, {**unit, "price_ars": 1500})
        reopened = DraftCart(DraftStore(self.path))
        self.assertEqual(reopened.order, second)
        self.assertEqual(reopened.total, Decimal("5400.00"))
        reopened.recover(reopened.store.paused()[0])
        self.assertEqual(reopened.order.id, first.id)
        self.assertEqual(reopened.lines, first.lines)
        self.assertEqual(reopened.lines[0].product.catalog_revision, revision)
        self.assertEqual(reopened.total, Decimal("2500.25"))

        reopened.remove(0)
        self.assertEqual(DraftCart(self.store).total, Decimal("0.25"))
        reopened.undo()
        self.assertEqual(DraftCart(self.store).lines, first.lines)
        reopened.recover(reopened.store.paused()[0])
        self.assertEqual(reopened.order.id, second.id)
        self.assertEqual(reopened.lines, second.lines)
        self.assertEqual(reopened.total, Decimal("5400.00"))
        reopened.cancel_active()
        self.assertIsNone(self.store.active())
        self.assertEqual([order.id for order in self.store.paused()], [first.id])

    def test_first_open_migrates_old_catalog_and_preserves_legacy_profile_when_cache_is_removed(self):
        legacy = self.root / LEGACY_NAME
        catalog = Catalog(legacy / "datos" / "catalogo.sqlite3")
        revision = self.catalog_fixture(catalog, 0, sales_product(1))
        catalog.set_label_copies(1, 2)
        with closing(catalog.connect()) as db, db:
            db.execute("DROP TABLE cart_favorite")
            db.execute("PRAGMA user_version = 3")
        self.assertEqual(profile_directory(self.root), legacy)
        catalog = Catalog(catalog.path)
        self.assertEqual(catalog.revision().revision, revision)
        self.assertEqual(catalog.labels()[0]["copies"], 2)
        ops = catalog.path.with_name(OPERATIONS_FILENAME)
        cart = DraftCart(DraftStore(ops))
        cart.add_product(catalog.sale_product(1))
        with closing(catalog.connect()) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], DATABASE_VERSION)
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
        with closing(cart.store.connect()) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (OPERATIONS_VERSION,))
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        catalog.path.unlink()
        self.assertEqual(profile_directory(self.root), legacy)
        second_profile = self.root / "segundo"
        second_profile.mkdir()
        other = DraftStore(second_profile / OPERATIONS_FILENAME)
        self.assertIsNone(other.active())
        self.assertEqual(other.paused(), [])
        self.assertEqual(DraftStore(ops).active(), cart.order)

    def test_removal_and_both_cancellations_touch_only_drafts(self):
        with closing(self.store.connect()) as db, db:
            db.executescript("""
                CREATE TABLE test_sale (id TEXT PRIMARY KEY, total INTEGER);
                CREATE TABLE test_cash_session (id TEXT PRIMARY KEY, status TEXT);
                CREATE TABLE test_cash_movement (id TEXT PRIMARY KEY, amount INTEGER);
                INSERT INTO test_sale VALUES ('venta previa', 3500);
                INSERT INTO test_cash_session VALUES ('turno previo', 'abierto');
                INSERT INTO test_cash_movement VALUES ('movimiento previo', 3500);
            """)
        self.cart.add_open(1, "Prueba", "10", "Primer pedido")
        self.cart.pause()
        paused, = self.store.paused()
        self.cart.add_open(1, "Prueba", "20", "Segundo pedido")
        order_id = self.cart.order.id
        self.cart.remove(0)
        self.assertEqual(self.store.active().id, order_id)
        self.assertEqual(self.store.active().lines, ())
        self.store.cancel(paused, paused=True)
        self.assertEqual(self.store.active().id, order_id)
        self.cart.cancel_active()
        self.assertEqual(self.cart.history, [])
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("SELECT * FROM draft_order").fetchall(), [])
            self.assertEqual(db.execute("SELECT * FROM draft_line").fetchall(), [])
            self.assertEqual(db.execute("SELECT * FROM test_sale").fetchall(), [("venta previa", 3500)])
            self.assertEqual(db.execute("SELECT * FROM test_cash_session").fetchall(), [("turno previo", "abierto")])
            self.assertEqual(db.execute("SELECT * FROM test_cash_movement").fetchall(), [("movimiento previo", 3500)])

    def test_stale_windows_do_not_overwrite_or_cancel_the_latest_order(self):
        other = DraftCart(self.store)
        self.cart.add_open(1, "Prueba", "10", "Primer pedido")
        with self.assertRaisesRegex(DraftError, "cambió"):
            other.add_open(1, "Prueba", "20", "")
        self.assertEqual(other.lines, ())
        self.assertTrue(other.reload())
        self.cart.pause()
        paused, = self.store.paused()
        with self.assertRaisesRegex(DraftError, "cambió"):
            other.cancel_active()
        self.cart.recover(paused)
        self.cart.pause()
        with self.assertRaisesRegex(DraftError, "pausado cambió"):
            self.store.cancel(paused, paused=True)
        self.assertEqual(self.store.paused()[0].id, paused.id)

    def test_failed_line_write_and_swap_roll_back_storage_and_cart(self):
        self.cart.add_open(1, "Prueba", "10", "Primer pedido")
        first = self.cart.order
        with closing(self.store.connect()) as db, db:
            db.execute("""
                CREATE TRIGGER fail_insert BEFORE INSERT ON draft_line
                WHEN NEW.description = 'fallo' BEGIN SELECT RAISE(ABORT, 'prueba'); END
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.cart.add_open(1, "Prueba", "20", "fallo")
        self.assertEqual(self.store.active(), first)
        self.assertEqual(self.cart.order, first)
        self.assertEqual(self.cart.history, [()])

        self.cart.pause()
        paused, = self.store.paused()
        self.cart.add_open(1, "Prueba", "30", "Segundo pedido")
        second = self.cart.order
        with closing(self.store.connect()) as db, db:
            db.execute("""
                CREATE TRIGGER fail_swap BEFORE UPDATE ON draft_order
                WHEN OLD.state = 'paused' BEGIN SELECT RAISE(ABORT, 'prueba'); END
            """)
        with self.assertRaises(sqlite3.IntegrityError):
            self.cart.recover(paused)
        self.assertEqual(self.cart.order, second)
        self.assertEqual(self.store.active(), second)
        self.assertEqual(self.store.paused(), [paused])

    def test_future_schema_is_not_modified(self):
        with closing(self.store.connect()) as db, db:
            db.execute(f"PRAGMA user_version = {OPERATIONS_VERSION + 1}")
        with self.assertRaisesRegex(DraftError, "versión más nueva"):
            DraftStore(self.path)
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (OPERATIONS_VERSION + 1,))
