import json
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from mostrador.arca import ArcaError, ArcaProblem, OfflineCash
from mostrador.cart import CartError
from mostrador.checkout import CheckoutStore, create_checkout_schema
from mostrador.drafts import DraftCart, DraftStore
from mostrador.sale_sync import SaleOutbox, sync_next
from test_checkout import CONTEXT


class SalesSyncTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "operativa.sqlite3"
        self.session = SimpleNamespace(token="fixture", info=SimpleNamespace(
            station_id=CONTEXT.station_id, operator_id=CONTEXT.operator_id, permissions={"sell"},
        ))
        self.now = 1000

    def saved(self, drafts, context=CONTEXT):
        cart = DraftCart(drafts)
        cart.add_open(1, "Panadería", "100", "")
        return CheckoutStore(drafts).confirm(cart.order, context, Decimal("120"), "catalogo-prueba",
                                             displayed_attempts=[])

    def row(self, drafts):
        with closing(drafts.connect()) as db:
            return db.execute("SELECT state, attempts, retry_at, command, problem FROM sale_outbox").fetchone()

    def test_mp_only_422_then_reconciliation_lookup(self):
        drafts = DraftStore(self.path)
        cart = DraftCart(drafts)
        cart.add_open(1, "Prueba", "100", "")
        checkout = CheckoutStore(drafts)
        checkout.start_attempt(cart.order, CONTEXT, "mercado_pago", Decimal(100))
        attempt, = checkout.attempts(cart.order.id)
        checkout.resolve_attempt(cart.order, CONTEXT, attempt.id, "12345")
        sale = checkout.confirm(cart.order, CONTEXT, Decimal(0), "revision",
                                displayed_attempts=checkout.attempts(cart.order.id))
        outbox = SaleOutbox(drafts, clock=lambda: self.now)
        transport = Mock()
        missing = ArcaError(ArcaProblem.ROUTE, status=404, code="not_found")
        review = ArcaError(ArcaProblem.RESPONSE, status=409, code="reconciliation_required")
        transport.request.side_effect = [ArcaError(ArcaProblem.RESPONSE, status=422, code="electronic_unverified"),
                                         missing, review, missing, review, missing]
        sync_next(outbox, transport, self.session)
        original = transport.request.call_args.kwargs["body"]
        for _ in range(2):
            self.assertTrue(outbox.resend(self.session.info, sale.operation_id))
            sync_next(outbox, transport, self.session)
            self.assertEqual(transport.request.call_args.kwargs["body"], original)
        self.now += 300
        sync_next(outbox, transport, self.session)
        self.assertEqual(self.row(drafts)[0], "review")
        self.now += 300
        transport.request.side_effect = [dict(operation_type="sale", operation_id=sale.operation_id,
                                              resource_id=sale.operation_id, received_at="2026-12-07T10:01:00Z"),
                                         {"sale": original}]
        sync_next(outbox, transport, self.session)
        self.assertEqual(self.row(drafts)[0], "confirmed")
        self.assertEqual([c.args[0] for c in transport.request.call_args_list],
                         ["POST", "GET", "POST", "GET", "POST", "GET", "GET", "GET"])

    def test_different_content_never_clears_review_or_posts(self):
        drafts = DraftStore(self.path)
        sale = self.saved(drafts)
        outbox = SaleOutbox(drafts, clock=lambda: self.now)
        first = outbox.claim(self.session.info)
        outbox.finish(first, problem="reconciliation_required", review=True)
        self.now += 300
        transport = Mock()
        transport.request.side_effect = [
            dict(operation_type="sale", operation_id=sale.operation_id, resource_id=sale.operation_id,
                 received_at="2026-12-07T10:01:00Z"), {"sale": dict(first.command, total="999.00")}]
        sync_next(outbox, transport, self.session)
        self.assertEqual(self.row(drafts)[0::4], ("review", "operation_id_conflict"))
        self.assertFalse(outbox.resend(self.session.info, sale.operation_id))
        self.assertEqual([c.args[0] for c in transport.request.call_args_list], ["GET", "GET"])

    def test_old_server_does_not_receive_grant(self):
        drafts = DraftStore(self.path)
        now = datetime.now(timezone.utc)
        grant = OfflineCash(uuid4(), now - timedelta(minutes=1), now + timedelta(hours=1))
        self.saved(drafts, replace(CONTEXT, offline_cash=grant))
        self.assertNotIn("offline_authorization_id", SaleOutbox(drafts).claim(self.session.info).command)

    def test_legacy_transfer_survives_v10_upgrade_and_resend(self):
        drafts = DraftStore(self.path)
        cart = DraftCart(drafts)
        cart.add_open(1, "Panadería", "100", "Pan")
        checkout = CheckoutStore(drafts)
        checkout.start_attempt(cart.order, CONTEXT, "transfer", Decimal("100"))
        attempt, = checkout.attempts(cart.order.id)
        checkout.resolve_attempt(cart.order, CONTEXT, attempt.id, "cupón 123")
        sale = checkout.confirm(cart.order, CONTEXT, Decimal("0"), "revision",
                                displayed_attempts=checkout.attempts(cart.order.id))
        outbox = SaleOutbox(drafts)
        first = outbox.claim(self.session.info)
        outbox.finish(first, problem="electronic_unverified", review=True)
        with closing(drafts.connect()) as db, db:
            db.execute("ALTER TABLE electronic_attempt DROP COLUMN declared_reference")
            db.execute("PRAGMA user_version = 10")

        upgraded = SaleOutbox(DraftStore(self.path))
        self.assertTrue(upgraded.resend(self.session.info, sale.operation_id))
        retry = upgraded.claim(self.session.info)
        self.assertEqual(retry.attempts, 2)
        self.assertEqual(retry.command, first.command)
        self.assertEqual(retry.command["payments"], [
            dict(method="transfer", status="confirmed", amount="100.00", confirmation_reference="cupón 123")])

    def test_resend_declared_payment_checks_id_and_keeps_original_command(self):
        drafts = DraftStore(self.path)
        cart = DraftCart(drafts)
        cart.add_open(1, "Panadería", "100", "Pan")
        checkout = CheckoutStore(drafts)
        for method, reference in [("transfer", ""), ("debit", "1234"), ("debit", "1234"), ("credit_card", "")]:
            checkout.declare_payment(cart.order, CONTEXT, method, Decimal("25"), reference)
        with self.assertRaises(CartError):
            checkout.declare_payment(cart.order, CONTEXT, "mercado_pago", Decimal("1"))
        checkout = CheckoutStore(DraftStore(self.path))
        sale = checkout.confirm(cart.order, CONTEXT, Decimal("0"), "revision",
                                displayed_attempts=checkout.attempts(cart.order.id))
        outbox = SaleOutbox(drafts, clock=lambda: self.now)
        transport = Mock()
        transport.request.side_effect = ArcaError(ArcaProblem.RESPONSE, status=422, code="electronic_unverified")
        sync_next(outbox, transport, self.session)
        original = transport.request.call_args.kwargs["body"]
        self.assertEqual([p["confirmation_reference"] for p in original["payments"]], ["", "1234", "1234", ""])
        self.assertTrue(all(p["status"] == "declared" for p in original["payments"]))
        self.assertEqual(self.row(drafts)[0], "review")
        other = SimpleNamespace(station_id=CONTEXT.station_id, operator_id=uuid4(), permissions={"sell"})
        self.assertFalse(outbox.resend(other, sale.operation_id))
        self.assertTrue(outbox.resend(self.session.info, sale.operation_id))
        self.assertFalse(outbox.resend(self.session.info, sale.operation_id))
        self.assertEqual(self.row(drafts)[0], "pending")
        transport.request.side_effect = [
            ArcaError(ArcaProblem.ROUTE, status=404, code="not_found"),
            dict(operation_id=sale.operation_id, operation_type="sale", resource_id=sale.operation_id,
                 received_at="2026-12-07T10:01:00Z"),
        ]
        sync_next(outbox, transport, self.session)
        self.assertEqual([c.args[0] for c in transport.request.call_args_list], ["POST", "GET", "POST"])
        self.assertEqual(transport.request.call_args.kwargs["body"], original)
        self.assertEqual(self.row(drafts)[:2], ("confirmed", 2))

    def test_v2_sale_survives_migration_and_a_crash_before_first_post(self):
        drafts = DraftStore.__new__(DraftStore)
        drafts.path = self.path
        with closing(drafts.connect()) as db, db:
            DraftStore._create_draft_schema(db)
            create_checkout_schema(db)
            db.execute("PRAGMA user_version = 2")
        # Reproduce a sale saved before the credit and cash close checks existed.
        with patch.object(CheckoutStore, "_check_not_submitted"), patch("mostrador.checkout.require_unpaused"):
            sale = self.saved(drafts)
        drafts = DraftStore(self.path)
        outbox = SaleOutbox(drafts, clock=lambda: self.now)
        delivery = outbox.claim(self.session.info)
        self.assertEqual(delivery.command["lines"], [
            {"kind": "open", "category": "Panadería", "description": "Panadería", "amount": "100.00"},
        ])
        self.now += 5
        outbox = SaleOutbox(DraftStore(self.path), clock=lambda: self.now)
        transport = Mock()
        transport.request.side_effect = [
            ArcaError(ArcaProblem.ROUTE, status=404, code="not_found"),
            dict(operation_id=sale.operation_id, operation_type="sale", resource_id=sale.operation_id,
                 received_at="2026-12-07T10:01:00Z"),
        ]
        sync_next(outbox, transport, self.session)
        self.assertEqual([call.args[0] for call in transport.request.call_args_list], ["GET", "POST"])
        self.assertEqual(transport.request.call_args.kwargs["body"], delivery.command)
        self.assertEqual(self.row(drafts)[:2], ("confirmed", 2))
        self.assertEqual(outbox.stations()[0].pending, 0)

    def test_recovery_checks_content_even_when_receipt_id_matches(self):
        drafts = DraftStore(self.path)
        sale = self.saved(drafts)
        outbox = SaleOutbox(drafts, clock=lambda: self.now)
        transport = Mock()
        transport.request.side_effect = ArcaError(ArcaProblem.CONNECTION)
        sync_next(outbox, transport, self.session)
        _, _, self.now, command, _ = self.row(drafts)
        different_sale = json.loads(command)
        different_sale["lines"][0]["description"] = "Otro producto"
        transport.reset_mock()
        transport.request.side_effect = [
            dict(operation_id=sale.operation_id, operation_type="sale", resource_id=sale.operation_id,
                 received_at="2026-12-07T10:01:00Z"),
            {"sale": different_sale},
        ]
        sync_next(outbox, transport, self.session)
        self.assertEqual([call.args[0] for call in transport.request.call_args_list], ["GET", "GET"])
        self.assertEqual(self.row(drafts)[::4], ("review", "operation_id_conflict"))
        self.assertFalse(outbox.has_due(self.session.info))

    def test_legacy_route_404_is_distinct_from_missing_operation(self):
        drafts = DraftStore(self.path)
        self.saved(drafts)
        outbox = SaleOutbox(drafts, clock=lambda: self.now)
        outbox.claim(self.session.info)
        self.now += 5
        transport = Mock()
        transport.request.side_effect = ArcaError(ArcaProblem.ROUTE, status=404)
        sync_next(outbox, transport, self.session)
        self.assertEqual(transport.request.call_count, 1)
        self.assertEqual(self.row(drafts)[0], "review")

    def test_offline_sale_requires_a_current_grant_and_disallows_electronic_attempts(self):
        drafts = DraftStore(self.path)
        now = datetime.now(timezone.utc)
        grant = OfflineCash(uuid4(), now - timedelta(minutes=1), now + timedelta(minutes=10), True)
        context = replace(CONTEXT, offline=True, offline_cash=grant)
        cart = DraftCart(drafts)
        checkout = CheckoutStore(drafts)
        cart.add_open(1, "Panadería", "100", "Pan")
        with self.assertRaises(CartError):
            checkout.start_attempt(cart.order, context, "transfer", Decimal("100"))
        with self.assertRaises(CartError):
            checkout.confirm(cart.order, context, Decimal("100"), None, displayed_attempts=[])
        with self.assertRaises(CartError):
            checkout.confirm(cart.order, replace(context, offline_cash=None), Decimal("100"), "r",
                             displayed_attempts=[])
        checkout.confirm(cart.order, context, Decimal("100"), "r", displayed_attempts=[])
        outbox = SaleOutbox(drafts, clock=lambda: self.now)
        other_operator = SimpleNamespace(station_id=CONTEXT.station_id, operator_id=uuid4())
        self.assertIsNone(outbox.claim(other_operator))
        self.assertEqual(outbox.claim(self.session.info).command["offline_authorization_id"],
                         str(grant.authorization_id))
