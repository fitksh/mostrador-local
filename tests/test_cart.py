import json
import tempfile
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path

from mostrador.cart import Cart, CartError, money, product_line
from mostrador.catalog import Catalog, make_snapshot
from test_catalog import product, sales_product


class MoneyTest(unittest.TestCase):
    def test_money_shows_whole_pesos_with_thousands_dots(self):
        for amount, expected in (("1234.50", "$1.235"), ("1234.49", "$1.234"), ("0", "$0"), ("1000", "$1.000"),
                                 ("1234567", "$1.234.567"), ("-2500.5", "-$2.501"), (200, "$200")):
            with self.subTest(amount=amount):
                self.assertEqual(money(Decimal(amount)), expected)


class CartTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.directory = Path(work.name)
        self.catalog = Catalog(self.directory / "catalogo.sqlite3")
        self.cart = Cart()

    def load(self, *rows, minute=0, profile=None):
        path = self.directory / "catalogo.json"
        snapshot = make_snapshot(profile, f"2026-12-07T10:{minute:02d}:00-03:00", list(rows))
        path.write_text(json.dumps(snapshot), encoding="utf-8")
        self.catalog.import_file(path)
        return snapshot["revision"]

    def test_scanner_ranks_exact_codes_and_ignores_scale_plu(self):
        self.load(
            sales_product(10, barcode="000042", legacy_plu_codes=[]),
            sales_product(11, barcode="555555", legacy_plu_codes=[42]),
            sales_product(12, barcode="555555", legacy_plu_codes=[42]),
            sales_product(13, barcode="0000427", legacy_plu_codes=[]),
        )
        def hits(query):
            return [(row["id"], row["match_rank"]) for row in self.catalog.search(query, include_internal=True)]

        self.assertEqual(hits("000042"), [(10, 3), (13, 0)])
        self.assertEqual(hits("555555"), [(11, 3), (12, 3)])
        self.assertEqual(hits("42"), [(10, 0), (13, 0)])
        self.assertEqual(hits("dys-000010"), [(10, 2)])
        self.assertEqual(hits("00004"), [(10, 0), (13, 0)])
        self.assertEqual(self.catalog.search("dys-000010"), [])

    def test_repeat_quantity_remove_and_undo_preserve_price_and_revision(self):
        row = sales_product(10, sale_unit="paquete", is_web_visible=False)
        revision = self.load(row)
        self.cart.add_product(self.catalog.sale_product(10))
        self.cart.add_product(self.catalog.sale_product(10))
        original, = self.cart.lines
        self.assertEqual(original.quantity, 2)
        self.assertEqual(original.product.catalog_revision, revision)
        self.assertEqual(original.price_base, "paquete")
        self.assertEqual(original.category_name, "Prueba")
        self.assertEqual(original.reference_price, Decimal("1250"))

        revision2 = self.load(
            {**row, "name": "Cambio", "price_ars": 1500, "category": {"id": 1, "name": "Nuevo rubro"}}, minute=1,
        )
        self.cart.add_product(self.catalog.sale_product(10))
        self.assertEqual(self.cart.lines[0], original)
        self.assertEqual(self.cart.lines[1].product.catalog_revision, revision2)
        self.assertEqual(self.cart.lines[1].category_name, "Nuevo rubro")
        self.cart.set_quantity(0, 3)
        self.assertEqual(self.cart.total, Decimal("5250.00"))
        self.cart.remove(0)
        self.assertEqual(self.cart.total, Decimal("1500.00"))
        self.cart.undo()
        self.assertEqual(self.cart.lines[0].quantity, 3)
        self.cart.undo()
        self.assertEqual(self.cart.lines[0], original)
        self.assertEqual(self.cart.total, Decimal("4000.00"))

    def test_only_positive_active_unit_products_from_sales_catalog(self):
        self.load(
            sales_product(1, active=False, legacy_plu_codes=[]),
            sales_product(2, price_ars=None),
            sales_product(3, sale_mode="weight", sale_unit="kg"),
            sales_product(4, sale_mode="unit", sale_unit="100 gr"),
            sales_product(5, category_active=False, legacy_plu_codes=[], category={"id": 2, "name": "Inactivo"}),
        )
        for product_id, message in ((99, "ya no está"), (1, "inactivo"), (2, "precio positivo"),
                                    (3, "pesada"), (5, "inactivo")):
            with self.subTest(product_id=product_id), self.assertRaisesRegex(CartError, message):
                self.cart.add_product(self.catalog.sale_product(product_id))
        self.assertEqual(self.cart.lines, ())
        self.assertEqual(self.catalog.sale_categories(), {1: "Prueba"})
        self.cart.add_product(self.catalog.sale_product(4))
        for quantity in (0, -1, 1.5, True):
            with self.subTest(quantity=quantity), self.assertRaises(CartError):
                self.cart.set_quantity(0, quantity)
        self.assertEqual(self.cart.lines[0].quantity, 1)

    def test_legacy_catalog_remains_searchable_but_cannot_supply_sale_terms(self):
        self.load(product(10), profile="aura-local")
        self.assertEqual(self.catalog.search("000123")[0]["id"], 10)
        with self.assertRaisesRegex(CartError, "catálogo de venta"):
            self.cart.add_product(self.catalog.sale_product(10))

    def test_each_weighing_keeps_net_grams_reference_and_revision(self):
        revision = self.load(
            sales_product(1, sale_mode="weight", sale_unit="100 gr", price_ars=1800),
            sales_product(2, sale_mode="weight", sale_unit="kg", price_ars=9000),
            sales_product(3, sale_mode="weight", sale_unit="kg", price_ars=15),
        )
        per_100g, per_kg, small = (product_line(self.catalog.sale_product(i)) for i in (1, 2, 3))
        self.cart.add_weight(per_100g, 300)
        self.cart.add_weight(per_kg, 2000)
        self.cart.add_weight(per_100g, 300)
        with self.assertRaisesRegex(CartError, "no llega a \$1"):
            self.cart.add_weight(small, 1)
        self.cart.add_weight(small, 100)
        self.assertEqual([line.net_grams for line in self.cart.lines], [300, 2000, 300, 100])
        self.assertEqual([line.amount for line in self.cart.lines], list(map(Decimal, [
            "5400", "18000", "5400", "2",
        ])))
        self.assertEqual(self.cart.lines[0].product.catalog_revision, revision)
        self.assertEqual(self.cart.lines[0].reference_price, Decimal("1800"))
        self.assertEqual(self.cart.lines[0].price_base, "100 gr")
        with self.assertRaisesRegex(CartError, "corregir el peso"):
            self.cart.set_quantity(0, 2)
        with self.assertRaisesRegex(CartError, "mayor que cero"):
            self.cart.add_weight(per_100g, 0)
        self.cart.remove(0)
        self.assertEqual(self.cart.total, Decimal("23402"))
        self.cart.undo()
        self.assertEqual(self.cart.total, Decimal("28802"))

    def test_open_amount_requires_active_category_and_positive_cents(self):
        self.load(sales_product(10))
        with self.assertRaisesRegex(CartError, "rubro"):
            self.cart.add_open(0, "", "400", "")
        for amount in ("0", "0,00", "-300", "NaN", "15e2", "1.00.0", "0,001"):
            with self.subTest(amount=amount), self.assertRaises(CartError):
                self.cart.add_open(1, "Prueba", amount, "")
        self.cart.add_open(1, "Prueba", "10,50", "")
        self.cart.add_open(1, "Prueba", "19.49", "  Bolsita  ")
        self.assertIsNone(self.cart.lines[0].product)
        self.assertEqual(self.cart.lines[0].description, "")
        self.assertEqual(self.cart.lines[1].description, "Bolsita")
        self.assertEqual(self.cart.total, Decimal("30"))
        self.assertEqual(len(self.catalog.search("")), 1)
        self.cart.add_open(1, "Prueba", "1.000", "Con puntos de miles")
        self.assertEqual(self.cart.lines[2].amount, Decimal("1000"))
        with self.assertRaisesRegex(CartError, "por importe"):
            self.cart.set_quantity(0, 2)

    def test_open_amount_rounds_to_the_nearest_whole_peso(self):
        self.load(sales_product(10))
        with self.assertRaisesRegex(CartError, "mayor que cero"):
            self.cart.add_open(1, "Prueba", "0,49", "")
        self.cart.add_open(1, "Prueba", "10,50", "")
        self.cart.add_open(1, "Prueba", "19,49", "")
        self.assertEqual([line.amount for line in self.cart.lines], [Decimal("11"), Decimal("19")])
        self.assertEqual(self.cart.total, Decimal("30"))

    def test_favorites_survive_v3_migration_and_catalog_restore_per_profile(self):
        self.load(sales_product(10), sales_product(11))
        self.catalog.set_label_copies(10, 4)
        with closing(self.catalog.connect()) as db, db:
            db.execute("DROP TABLE cart_favorite")
            db.execute("PRAGMA user_version = 3")
        backup = self.directory / "respaldo.sqlite3"
        self.catalog.backup(backup, verify=True)
        reopened = Catalog(self.catalog.path)
        self.assertEqual(reopened.cart_favorites(), {})
        self.assertEqual(reopened.labels()[0]["copies"], 4)
        reopened.set_cart_favorite(5, 11)
        reopened.restore_catalog(backup)
        self.assertEqual(Catalog(reopened.path).cart_favorites(), {5: 11})
        self.assertEqual(Catalog(self.directory / "perfil-b" / "catalogo.sqlite3").cart_favorites(), {})
        reopened.set_cart_favorite(5, None)
        self.assertEqual(reopened.cart_favorites(), {})
