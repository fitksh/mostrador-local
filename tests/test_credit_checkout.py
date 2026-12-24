import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mostrador.arca import ArcaError, ArcaProblem
from mostrador.cart import CartError
from mostrador.checkout import CheckoutStore, ZERO
from mostrador.credit_checkout import CreditCheckout
from mostrador.drafts import DraftCart, DraftStore
from mostrador.fiados import Account
from test_checkout import CONTEXT


ORIGIN = "https://127.0.0.1"
ACCOUNT = Account(7, "Cuenta ficticia", "Prueba", None, 15000)
ACCOUNT_JSON = dict(customer_id=7, name=ACCOUNT.name, alias=ACCOUNT.alias, phone=None, balance="18000.00")


class CreditCheckoutTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "operativa.sqlite3"
        self.store = DraftStore(self.path)
        self.credit = CreditCheckout(self.store)
        self.cart = DraftCart(self.store)
        self.transport = Mock(station=SimpleNamespace(origin=ORIGIN))
        self.session = SimpleNamespace(info=CONTEXT, token="ficticio")

    def stage_sale(self, order, *, context=CONTEXT):
        checkout = CheckoutStore(self.store)
        checkout.confirm(order, context, ZERO, "revision-prueba", displayed_attempts=[],
                         credit=(ACCOUNT.customer_id, Decimal("8000")),
                         stage=lambda db, row, order_id: self.credit.stage_sale(ORIGIN, db, row, order_id))
        return self.credit.pending(order.id)

    @staticmethod
    def receipt(pending, resource_id):
        return dict(operation_id=pending.id, operation_type=pending.kind, resource_id=resource_id,
                    received_at="2026-12-07T23:10:00Z")

    def test_staged_sale_locks_draft_and_recovers_by_lookup_after_restart(self):
        self.cart.add_open(1, "Prueba", "9", "")
        self.cart.pause()
        previous, = self.store.paused()
        self.cart.add_open(1, "Prueba", "8000", "")
        order = self.cart.order
        with self.assertRaisesRegex(CartError, "Sin conexión"):
            self.stage_sale(order, context=replace(CONTEXT, offline=True))
        self.assertIsNone(self.credit.pending(order.id))
        pending = self.stage_sale(order)
        for edit in (self.cart.pause, self.cart.cancel_active, lambda: self.cart.recover(previous)):
            with self.assertRaisesRegex(CartError, "espera confirmación"):
                edit()
        self.transport.request.side_effect = ArcaError(ArcaProblem.CONNECTION)
        self.assertEqual(self.credit.deliver(self.transport, self.session, pending).state, "pending")
        self.assertEqual(self.store.active(), order)

        reopened = CreditCheckout(DraftStore(self.path))
        persisted = reopened.pending(order.id)
        self.transport.reset_mock()
        self.transport.request.side_effect = [
            self.receipt(persisted, persisted.id), {"sale": pending.command}, ACCOUNT_JSON,
        ]
        result = reopened.deliver(self.transport, self.session, persisted)
        self.assertEqual((result.state, result.sale.operation_id, result.account.balance), ("confirmed", pending.id, 18000))
        self.assertEqual([call.args[0] for call in self.transport.request.call_args_list], ["GET", "GET", "GET"])
        self.assertIsNone(self.store.active())
        self.assertEqual(self.store.paused(), [previous])
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("SELECT state FROM sale_outbox").fetchall(), [("confirmed",)])

    def test_rejected_sale_can_be_charged_again_with_the_same_order(self):
        self.cart.add_open(1, "Prueba", "8000", "")
        for person in (ACCOUNT, replace(ACCOUNT, name="Otra persona")):
            CheckoutStore(self.store).confirm(
                self.cart.order, CONTEXT, ZERO, "revision-prueba", displayed_attempts=[],
                credit=(person.customer_id, Decimal("8000")),
                stage=lambda db, row, order_id: self.credit.stage_sale(ORIGIN, db, row, order_id, person))
            pending = self.credit.pending(self.cart.order.id)
            self.credit._finish(pending, 0, None)
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("SELECT name FROM recovery_person").fetchall(), [("Otra persona",)])

    def test_collection_preserves_command_and_never_creates_a_sale(self):
        pending = self.credit.stage_collection(ORIGIN, self.session, CONTEXT.shift_id, ACCOUNT, Decimal("5000"),
                                               ("debit", Decimal("500"), "ficticio"))
        with self.assertRaisesRegex(CartError, "abono sin confirmar"):
            self.credit.stage_collection(ORIGIN, self.session, CONTEXT.shift_id, ACCOUNT, Decimal("5000"))
        self.assertEqual(pending.command["payments"], [
            dict(method="debit", status="confirmed", amount="500.00", confirmation_reference="ficticio"),
            dict(method="cash", amount="4500.00", tendered="4500.00", change="0.00"),
        ])
        self.transport.request.side_effect = ArcaError(ArcaProblem.TIMEOUT)
        with patch("mostrador.credit_checkout.time", return_value=1000):
            self.assertEqual(self.credit.deliver(self.transport, self.session, pending).state, "pending")
        reopened = CreditCheckout(DraftStore(self.path))
        persisted = reopened.pending()
        self.transport.reset_mock()
        self.transport.request.side_effect = ArcaError(ArcaProblem.ROUTE, status=404, code="not_found")
        with patch("mostrador.credit_checkout.time", return_value=1001):
            self.assertEqual(reopened.deliver(self.transport, self.session, persisted).state, "pending")
        self.assertEqual(self.transport.request.call_args.args[0], "GET")

        self.transport.reset_mock()
        self.transport.request.side_effect = [
            ArcaError(ArcaProblem.ROUTE, status=404, code="not_found"), self.receipt(persisted, 23), ACCOUNT_JSON,
        ]
        with patch("mostrador.credit_checkout.time", return_value=1005):
            self.assertEqual(reopened.deliver(self.transport, self.session, persisted).state, "confirmed")
        self.assertEqual(self.transport.request.call_args_list[1].kwargs["body"], pending.command)
        self.assertIsNone(reopened.pending())
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM local_sale").fetchone(), (0,))

    def test_definitive_balance_rejection_releases_collection(self):
        pending = self.credit.stage_collection(ORIGIN, self.session, CONTEXT.shift_id, ACCOUNT, Decimal("5000"))
        self.transport.request.side_effect = [
            ArcaError(ArcaProblem.RESPONSE, status=422, code="insufficient_balance"),
            dict(ACCOUNT_JSON, balance="4000.00"),
        ]
        result = self.credit.deliver(self.transport, self.session, pending)
        self.assertEqual((result.state, result.account.balance), ("rejected", 4000))
        self.assertIsNone(self.credit.pending())
