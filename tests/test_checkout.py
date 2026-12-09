import json
import os
import sqlite3
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch
from uuid import UUID

from mostrador.cart import CartError
from mostrador.cash import CashStore
from mostrador.checkout import CheckoutStore, SaleContext
from mostrador.drafts import OPERATIONS_VERSION, DraftCart, DraftStore


CONTEXT = SaleContext(*(UUID(f"00000000-0000-4000-8000-00000000000{i}") for i in range(1, 5)), date(2026, 12, 7))


class CheckoutTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "operativa.sqlite3"
        self.drafts = DraftStore(self.path)
        self.cart = DraftCart(self.drafts)
        self.store = CheckoutStore(self.drafts)

    def add_order(self, amount="34800"):
        self.cart.add_open(1, "Prueba", amount, "Pedido de prueba")
        return self.cart.order

    def confirm(self, order, cash="40000", *, context=CONTEXT, attempts=None):
        if attempts is None:
            attempts = self.store.attempts(order.id)
        return self.store.confirm(order, context, Decimal(cash), "catalogo-prueba", displayed_attempts=attempts)

    def rows(self):
        with closing(self.drafts.connect()) as db:
            return tuple(db.execute(f"SELECT * FROM {table}").fetchall() for table in ("local_sale", "sale_outbox"))

    def test_cash_keeps_order_id_turn_sequence_and_immutable_snapshot(self):
        order = self.add_order()
        receipt = self.confirm(order)
        self.assertEqual(receipt.operation_id, str(UUID(order.id)))
        self.assertEqual((receipt.total, receipt.change), (Decimal("34800"), Decimal("5200")))
        self.assertEqual(self.confirm(order), receipt)
        with self.assertRaisesRegex(CartError, "ya tiene una venta"):
            self.confirm(order, "41000")
        self.assertIsNone(self.drafts.active())
        with closing(self.drafts.connect()) as db, db:
            row = db.execute("""
                SELECT station_id, operator_id, shift_id, cash_register_id, business_date, station_sale_seq, snapshot
                FROM local_sale
            """).fetchone()
            self.assertEqual(row[:-1], (str(CONTEXT.station_id), str(CONTEXT.operator_id), str(CONTEXT.shift_id),
                                        str(CONTEXT.cash_register_id), "2026-12-07", 1))
            snapshot = json.loads(row[-1])
            self.assertEqual(snapshot["lines"][0]["description"], "Pedido de prueba")
            self.assertEqual(snapshot["lines"][0]["amount"], "34800.00")
            self.assertEqual(snapshot["payments"], [dict(method="cash", amount="34800.00", tendered="40000.00",
                                                        change="5200.00")])
            self.assertEqual(db.execute("SELECT operation_id, state FROM sale_outbox").fetchall(),
                             [(receipt.operation_id, "pending")])
            for statement in ("UPDATE local_sale SET change = '0'", "DELETE FROM local_sale"):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "inmutable"):
                    db.execute(statement)

    def test_mixed_checkout_after_restart_and_local_reference_cannot_be_reused(self):
        order = self.add_order()
        self.store.start_attempt(order, CONTEXT, "transfer", Decimal("14800"))
        reopened = CheckoutStore(DraftStore(self.path))
        pending, = reopened.attempts(order.id)
        self.assertIsNone(pending.reference)
        self.assertEqual(self.rows(), ([], []))
        with self.assertRaisesRegex(CartError, "pendiente"):
            self.confirm(order, "34800")
        with self.assertRaisesRegex(CartError, "electrónico registrado"):
            self.cart.remove(0)
        with self.assertRaisesRegex(CartError, "electrónico registrado"):
            self.cart.cancel_active()
        with self.assertRaisesRegex(CartError, "otro turno"):
            self.confirm(order, "34800", context=replace(CONTEXT, shift_id=CONTEXT.station_id))
        reopened.resolve_attempt(order, CONTEXT, pending.id, " prueba-000001 ")
        with self.assertRaisesRegex(CartError, "Cambió el reparto"):
            self.confirm(order, "20000", attempts=[pending])
        with self.assertRaisesRegex(CartError, "no cubre"):
            self.confirm(order, "19999.99")
        self.assertEqual(self.confirm(order, "20000").change, 0)
        with closing(self.drafts.connect()) as db:
            snapshot = json.loads(db.execute("SELECT snapshot FROM local_sale").fetchone()[0])
            self.assertEqual(snapshot["payments"], [
                dict(method="transfer", amount="14800.00", status="confirmed", confirmation_reference="prueba-000001"),
                dict(method="cash", amount="20000.00", tendered="20000.00", change="0.00"),
            ])
        self.cart.reload()
        second = self.add_order()
        self.store.start_attempt(second, CONTEXT, "transfer", Decimal("14800"))
        second_attempt, = self.store.attempts(second.id)
        with self.assertRaisesRegex(CartError, "ya está asociada"):
            self.store.resolve_attempt(second, CONTEXT, second_attempt.id, "prueba-000001")
        self.store.resolve_attempt(second, CONTEXT, second_attempt.id, None)
        self.confirm(second)
        with closing(self.drafts.connect()) as db:
            self.assertEqual(db.execute("SELECT station_sale_seq FROM local_sale ORDER BY station_sale_seq").fetchall(),
                             [(1,), (2,)])

    def test_two_confirmations_at_once_and_stale_draft(self):
        order = self.add_order()
        self.cart.add_open(1, "Prueba", "1.50", "Extra")
        with self.assertRaisesRegex(CartError, "pedido en curso cambió"):
            self.confirm(order)
        latest = self.cart.order
        start = Barrier(2)

        def worker():
            start.wait(timeout=5)
            return self.confirm(latest)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = [pool.submit(worker) for _ in range(2)]
            self.assertEqual(first.result(timeout=10), second.result(timeout=10))
        self.assertEqual(tuple(map(len, self.rows())), (1, 1))

    def test_multiple_electronic_payments_without_cash(self):
        order = self.add_order("30.45")
        with self.assertRaisesRegex(CartError, "no superar el saldo"):
            self.store.start_attempt(order, CONTEXT, "debit", Decimal("30.46"))
        for method, amount in (("debit", "10.00"), ("credit_card", "10.00"), ("mercado_pago", "10.45")):
            self.store.start_attempt(order, CONTEXT, method, Decimal(amount))
            attempt = self.store.attempts(order.id)[-1]
            self.store.resolve_attempt(order, CONTEXT, attempt.id, f"referencia-prueba-{method}")
        with self.assertRaisesRegex(CartError, "saldo ya está cubierto"):
            self.confirm(order, "1.00")
        self.assertEqual(self.confirm(order, "0.00").change, 0)
        with closing(self.drafts.connect()) as db:
            snapshot = json.loads(db.execute("SELECT snapshot FROM local_sale").fetchone()[0])
        self.assertEqual([payment["method"] for payment in snapshot["payments"]],
                         ["debit", "credit_card", "mercado_pago"])

    def test_cash_pause_survives_restart_and_blocks_an_existing_checkout(self):
        order = self.add_order()
        self.store.start_attempt(order, CONTEXT, "debit", Decimal("100"))
        cash = CashStore(self.drafts)
        with self.assertRaisesRegex(CartError, "cobros electrónicos"):
            cash.freeze(CONTEXT.station_id, CONTEXT.shift_id)
        attempt, = self.store.attempts(order.id)
        self.store.resolve_attempt(order, CONTEXT, attempt.id, None)
        cash.freeze(CONTEXT.station_id, CONTEXT.shift_id)

        reopened = CheckoutStore(DraftStore(self.path))
        with self.assertRaisesRegex(CartError, "pausado"):
            reopened.confirm(order, CONTEXT, Decimal("40000"), "catalogo-prueba", displayed_attempts=[])
        with self.assertRaisesRegex(CartError, "pausado"):
            reopened.start_attempt(order, CONTEXT, "debit", Decimal("100"))
        self.assertEqual(self.rows(), ([], []))
        self.assertEqual(self.confirm(order, context=replace(CONTEXT, shift_id=CONTEXT.station_id)).change, 5200)

    def test_migrates_v1_with_active_and_paused_drafts(self):
        self.add_order("11")
        self.cart.pause()
        paused = self.drafts.paused()
        active = self.add_order("22")
        with closing(self.drafts.connect()) as db, db:
            for table in ("ticket_print", "catalog_report", "catalog_operation", "sale_correction_pending",
                          "sale_billing", "cash_pause",
                          "cash_operation", "credit_operation",
                          "sale_outbox", "local_sale",
                          "electronic_attempt"):
                db.execute(f"DROP TABLE {table}")
            db.execute("PRAGMA user_version = 1")
        migrated = DraftStore(self.path)
        self.assertEqual(migrated.active(), active)
        self.assertEqual(migrated.paused(), paused)
        with closing(migrated.connect()) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone(), (OPERATIONS_VERSION,))
            self.assertEqual(db.execute("PRAGMA integrity_check").fetchone(), ("ok",))
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    def test_database_full_rolls_back_and_preserves_order(self):
        for _ in range(80):
            self.cart.add_open(1, "Prueba", "435", "Artículo " * 20)
        order = self.cart.order
        connect = self.drafts.connect

        def full_disk():
            db = connect()
            pages, = db.execute("PRAGMA page_count").fetchone()
            db.execute(f"PRAGMA max_page_count = {pages}")
            return db

        with patch.object(self.drafts, "connect", full_disk), self.assertRaises(sqlite3.OperationalError) as failure:
            self.confirm(order)
        self.assertEqual(failure.exception.sqlite_errorcode, sqlite3.SQLITE_FULL)
        self.assertEqual(self.rows(), ([], []))
        self.assertEqual(self.drafts.active(), order)
        self.assertEqual(self.confirm(order).change, Decimal("5200"))

    def test_process_exit_at_each_transaction_boundary(self):
        for point in ("begin", "sale", "outbox", "delete", "before_commit", "after_commit"):
            with self.subTest(point=point):
                order = self.add_order()
                previous_sales, previous_outbox = map(len, self.rows())
                result = subprocess.run([
                    sys.executable, "-c",
                    "import sys; sys.path.insert(0, 'tests'); from test_checkout import crash_worker; "
                    "crash_worker(*sys.argv[1:])", str(self.path), point,
                ], cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 73, result.stderr)
                committed = point == "after_commit"
                freshly_opened = DraftStore(self.path)
                self.assertEqual(freshly_opened.active(), None if committed else order)
                self.assertEqual(tuple(map(len, self.rows())), (previous_sales + committed, previous_outbox + committed))
                self.assertEqual(self.confirm(order).operation_id, str(UUID(order.id)))
                self.assertEqual(tuple(map(len, self.rows())), (previous_sales + 1, previous_outbox + 1))
                self.cart.reload()


def crash_worker(path, point):
    prefixes = {
        "BEGIN IMMEDIATE": "begin", "INSERT INTO local_sale": "sale",
        "INSERT INTO sale_outbox": "outbox", "DELETE FROM draft_order": "delete",
    }

    class InterruptedConnection(sqlite3.Connection):
        def execute(self, sql, parameters=()):
            cursor = super().execute(sql, parameters)
            if any(point == boundary and sql.lstrip().startswith(prefix) for prefix, boundary in prefixes.items()):
                os._exit(73)
            return cursor

        def __exit__(self, *exc):
            if point == "before_commit":
                os._exit(73)
            super().__exit__(*exc)
            if point == "after_commit":
                os._exit(73)

    def connect():
        db = sqlite3.connect(path, factory=InterruptedConnection)
        db.execute("PRAGMA foreign_keys = ON")
        return db

    drafts = DraftStore(Path(path))
    order = drafts.active()
    with patch.object(drafts, "connect", connect):
        CheckoutStore(drafts).confirm(order, CONTEXT, Decimal("40000"), "catalogo-prueba", displayed_attempts=[])
