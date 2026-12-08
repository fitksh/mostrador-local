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
        cart.add_open(1, "Panadería", "100.50", "")
        return CheckoutStore(drafts).confirm(cart.order, context, Decimal("120"), "catalogo-prueba",
                                             displayed_attempts=[])

    def row(self, drafts):
        with closing(drafts.connect()) as db:
            return db.execute("SELECT state, attempts, retry_at, command, problem FROM sale_outbox").fetchone()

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
            {"kind": "open", "category": "Panadería", "description": "Panadería", "amount": "100.50"},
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
