import json
import tkinter as tk
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID, uuid4

from mostrador.arca import ArcaError, ArcaProblem, CashShift, LoginSession, OfflineCash, SessionInfo
from mostrador.arca_panel import ArcaPanel
from mostrador.cart import CartError
from mostrador.checkout import CheckoutStore, ZERO
from mostrador.checkout_dialog import CheckoutDialog
from mostrador.credit_accounts import CreditAccounts
from mostrador.credit_checkout import CreditCheckout
from mostrador.drafts import DraftCart, DraftStore
from mostrador.fiados import Account, FiadosClient, filter_accounts
from mostrador.fiados_panel import FiadosWindow
from mostrador.sale_sync import SaleOutbox
from mostrador.recovery import export_plan
from test_checkout import CONTEXT
from test_credit_checkout import ORIGIN, ACCOUNT, ACCOUNT_JSON

PEOPLE = [Account(1, "Zoe", "", None, 0), Account(2, "Marta Gómez", "Tía", "1192345678", 1500),
          Account(3, "Álvaro", "", None, 0), Account(4, "Laura", "", None, 100), ACCOUNT]


class OfflineTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "operativa.sqlite3"
        self.store = DraftStore(self.path)
        self.credit = CreditCheckout(self.store)
        self.transport = Mock(station=SimpleNamespace(origin=ORIGIN, label="Prueba"))
        now = datetime.now(timezone.utc)
        grant = OfflineCash(uuid4(), now - timedelta(minutes=1), now + timedelta(hours=1))
        self.context = replace(CONTEXT, offline=True, offline_cash=grant)
        shift = CashShift(CONTEXT.shift_id, now, CONTEXT.business_date)
        info = SessionInfo(CONTEXT.station_id, CONTEXT.operator_id,
                           frozenset({"read_credit", "sell", "sell_on_account", "collect_credit", "create_credit_customer"}),
                           grant.valid_until, CONTEXT.cash_register_id, shift, grant)
        self.session = LoginSession("Prueba", info, "prueba")
        self.accounts = CreditAccounts(self.store, ORIGIN, self.session)
        self.api = Mock()
        self.api.all_accounts.return_value = PEOPLE
        self.accounts.refresh(self.api)

    def sell(self, person=ACCOUNT):
        cart = DraftCart(self.store)
        cart.add_open(1, "Prueba", "8000", "")
        order = cart.order
        CheckoutStore(self.store).confirm(
            order, self.context, ZERO, "rev", displayed_attempts=[], credit=(person.customer_id, Decimal(8000)),
            stage=lambda db, row, key: self.credit.stage_sale(ORIGIN, db, row, key))
        self.assertIsNone(self.store.active())
        return self.credit.pending(order.id)

    def test_all_pages_or_nothing_and_station_isolation(self):
        api = FiadosClient(self.transport, self.session)
        first = dict(items=[ACCOUNT_JSON], next_cursor="siguiente")
        last = dict(items=[dict(ACCOUNT_JSON, customer_id=10)], next_cursor=None)
        self.transport.request.side_effect = [first, ArcaError(ArcaProblem.CONNECTION), first, last]
        with self.assertRaises(ArcaError):
            self.accounts.refresh(api)
        self.assertEqual(len(self.accounts.read()[0]), 5)
        self.accounts.refresh(api)
        self.assertEqual(set(self.accounts.read()[0]), {7, 10})
        other = replace(self.session, info=replace(self.session.info, station_id=uuid4()))
        self.assertEqual(CreditAccounts(self.store, ORIGIN, other).read()[0], {})
        self.assertEqual(CreditAccounts(self.store, ORIGIN + ":8000", self.session).read()[0], {})

    def test_new_account_remaps_sales_and_collection_after_restart(self):
        person = self.accounts.create(dict(name="Nueva", alias="", phone="1192345678"))
        self.assertEqual(UUID(person.customer_id).version, 4)
        first, second = self.sell(person), self.sell(person)
        self.assertEqual([first.command["station_sale_seq"], second.command["station_sale_seq"]], [1, 2])
        self.assertTrue(first.command["offline"])
        person = self.accounts.read()[0][person.customer_id]
        self.assertEqual(person.balance, 16000)
        self.credit.stage_collection(ORIGIN, self.session, CONTEXT.shift_id, person, Decimal(2000), offline=True)
        accounts = CreditAccounts(DraftStore(self.path), ORIGIN, self.session)
        self.assertEqual(accounts.read()[0][person.customer_id].balance, 14000)
        self.assertIsNone(self.credit.next_offline(ORIGIN, self.session))
        self.api.create_customer.side_effect = [ArcaError(ArcaProblem.TIMEOUT), 99]
        with self.assertRaises(ArcaError):
            accounts.register(self.api, accounts.next_creation())
        accounts.register(self.api, accounts.next_creation())
        self.assertEqual(*self.api.create_customer.call_args_list)
        self.assertIsNone(accounts.next_creation())
        for kind in ("sale", "sale", "credit_payment"):
            pending = self.credit.next_offline(ORIGIN, self.session)
            self.assertEqual((pending.kind, pending.customer_id), (kind, 99))
            self.transport.request.return_value = dict(operation_id=pending.id, operation_type=kind,
                resource_id=pending.id if kind == "sale" else 23, received_at="2026-12-07T23:10:00Z")
            self.assertEqual(self.credit.deliver(self.transport, self.session, pending).state, "confirmed")
            self.assertEqual(accounts.read()[0][99].balance, 14000)
        self.assertIsNone(self.credit.next_offline(ORIGIN, self.session))
        with closing(self.store.connect()) as db:
            self.assertEqual([json.loads(row[0])["customer_id"] for row in db.execute("SELECT snapshot FROM local_sale")],
                             [99, 99])

        plan = export_plan(self.store, "2026-12-01T00:00:00-03:00")
        self.assertCountEqual([item["kind"] for item in plan["operations"]],
                              ["sale", "sale", "credit_payment", "create_customer"])
        for item in plan["operations"]:
            if item["kind"] == "create_customer":
                self.assertEqual((item["command"]["operation_id"], item["customer_id"]), (person.customer_id, 99))
            else:
                self.assertEqual(item["customer"], dict(creation_id=person.customer_id, name="Nueva", phone="1192345678"))

    def test_fiado_snapshot_keeps_original_identity_after_refresh(self):
        original = replace(ACCOUNT, creation_id=str(uuid4()))
        self.api.all_accounts.return_value = [original]
        self.accounts.refresh(self.api)
        self.sell(original)
        self.api.all_accounts.return_value = [replace(original, name="Otra", creation_id=str(uuid4()))]
        self.accounts.refresh(self.api)
        item = export_plan(self.store, "2026-12-01T00:00:00-03:00")["operations"][0]
        self.assertEqual(item["customer"]["creation_id"], original.creation_id)
        self.assertEqual(item["customer"]["name"], original.name)

    def test_lost_receipt_does_not_double_balance(self):
        first = self.sell()
        self.transport.request.side_effect = [ArcaError(ArcaProblem.TIMEOUT),
            dict(operation_id=first.id, operation_type="sale", resource_id=first.id, received_at="2026-12-07T23:10:00Z"),
            {"sale": first.command}]
        self.credit.deliver(self.transport, self.session, first)
        self.api.all_accounts.return_value = [replace(ACCOUNT, balance=23000), Account(20, "Luz", "", None, 500)]
        self.assertFalse(self.accounts.refresh(self.api))
        self.assertEqual(self.accounts.read()[0][20].balance, 500)
        self.assertEqual(self.accounts.read()[0][7].balance, 23000)
        with patch("mostrador.credit_checkout.time", return_value=10**10):
            pending = self.credit.next_offline(ORIGIN, self.session)
            self.assertEqual(self.credit.deliver(self.transport, self.session, pending).state, "confirmed")
        self.assertEqual(self.accounts.read()[0][7].balance, 23000)
        self.assertEqual([c.args[0] for c in self.transport.request.call_args_list], ["POST", "GET", "GET"])

    def test_offline_cash_and_rejection_preserved_for_review(self):
        with self.assertRaises(CartError):
            self.credit.stage_collection(ORIGIN, self.session, CONTEXT.shift_id, ACCOUNT, Decimal(100),
                                         ("debit", Decimal(100), "ref"), offline=True)
        pending = self.credit.stage_collection(ORIGIN, self.session, CONTEXT.shift_id, ACCOUNT, Decimal(100), offline=True)
        self.transport.request.side_effect = ArcaError(ArcaProblem.RESPONSE, status=422, code="insufficient_balance")
        self.assertEqual(self.credit.deliver(self.transport, self.session, pending).state, "review")
        self.assertEqual(self.accounts.read()[2][0][0], pending.id)
        self.assertEqual(self.accounts.read()[0][7].balance, ACCOUNT.balance)
        self.assertIsNone(self.credit.next_offline(ORIGIN, self.session))

    def test_new_account_rejected_preserves_dependents_and_reason(self):
        person = self.accounts.create(dict(name="Nueva", alias="", phone=None))
        dependent = self.sell(person)
        other = self.sell()
        self.api.create_customer.side_effect = ArcaError(ArcaProblem.INVALID_REQUEST)
        self.accounts.register(self.api, self.accounts.next_creation())
        reopened = CreditAccounts(DraftStore(self.path), ORIGIN, self.session)
        self.assertIsNone(reopened.next_creation())
        self.assertIn("rechazada", dict(reopened.queue())[person.customer_id])
        self.assertIn(dependent.id, dict(reopened.queue()))
        self.assertIn("Espera el alta", dict(reopened.queue(details=True))[dependent.id])
        self.assertEqual(self.credit.next_offline(ORIGIN, self.session).id, other.id)

    def test_per_account_order_delay_and_conflict(self):
        first, second, other = self.sell(), self.sell(), self.sell(PEOPLE[0])
        self.transport.request.side_effect = ArcaError(ArcaProblem.TIMEOUT)
        self.credit.deliver(self.transport, self.session, first)
        self.assertEqual(self.credit.next_offline(ORIGIN, self.session).id, other.id)
        self.transport.request.side_effect = ArcaError(ArcaProblem.FORBIDDEN, status=403)
        self.credit.deliver(self.transport, self.session, other)
        with patch("mostrador.credit_checkout.time", return_value=10**10):
            pending = self.credit.next_offline(ORIGIN, self.session)
            self.assertEqual(pending.id, first.id)
            self.transport.request.side_effect = ArcaError(ArcaProblem.RESPONSE, status=409,
                                                           code="operation_id_conflict")
            self.credit.deliver(self.transport, self.session, pending)
            self.assertIsNone(self.credit.next_offline(ORIGIN, self.session))
        queue = dict(self.accounts.queue())
        self.assertIn("permiso", queue[other.id])
        self.assertIn("contenido", queue[first.id])
        self.assertIsNone(queue[second.id])

    def test_uncertain_online_sale_set_aside_reserves_sequence_and_recovers(self):
        cart = DraftCart(self.store)
        cart.add_open(1, "Prueba", "8000", "")
        CheckoutStore(self.store).confirm(
            cart.order, CONTEXT, ZERO, "rev", displayed_attempts=[], credit=(ACCOUNT.customer_id, Decimal(8000)),
            stage=lambda db, row, key: self.credit.stage_sale(ORIGIN, db, row, key))
        pending = self.credit.pending(cart.order.id)
        self.transport.request.side_effect = ArcaError(ArcaProblem.TIMEOUT)
        self.credit.deliver(self.transport, self.session, pending)
        new_cart = DraftCart(DraftStore(self.path))
        self.assertIsNone(new_cart.order)
        self.assertEqual(self.store.paused(), [])
        new_cart.add_open(1, "Prueba", "100", "")
        CheckoutStore(self.store).confirm(new_cart.order, CONTEXT, Decimal(100), "rev", displayed_attempts=[])
        new_cart.sale_completed()
        new_cart.add_open(1, "Prueba", "200", "")
        with patch("mostrador.credit_checkout.time", return_value=10**10):
            retry = self.credit.next_offline(ORIGIN, self.session)
            self.assertEqual(retry.id, pending.id)
            self.transport.request.side_effect = [
                dict(operation_id=pending.id, operation_type="sale", resource_id=pending.id,
                     received_at="2026-12-07T23:10:00Z"), {"sale": pending.command}, ACCOUNT_JSON]
            self.assertEqual(self.credit.deliver(self.transport, self.session, retry).state, "confirmed")
        self.assertEqual(self.store.active(), new_cart.order)
        with closing(self.store.connect()) as db:
            self.assertEqual(db.execute("SELECT station_sale_seq FROM local_sale ORDER BY 1").fetchall(), [(1,), (2,)])
        self.assertEqual([c.args[0] for c in self.transport.request.call_args_list], ["POST", "GET", "GET", "GET"])

    def test_reconciliation_waits_for_matching_sale_and_never_reposts(self):
        pending = self.sell()
        self.transport.request.side_effect = [
            ArcaError(ArcaProblem.RESPONSE, status=409, code="reconciliation_required"),
            ArcaError(ArcaProblem.ROUTE, status=404, code="not_found"),
            dict(operation_id=pending.id, operation_type="sale", resource_id=pending.id,
                 received_at="2026-12-07T23:10:00Z"), {"sale": pending.command}]
        self.assertEqual(self.credit.deliver(self.transport, self.session, pending).state, "review")
        for now, state in ((10**10, "pending"), (10**10 + 60, "confirmed")):
            with patch("mostrador.credit_checkout.time", return_value=now):
                retry = self.credit.next_offline(ORIGIN, self.session)
                self.assertTrue(retry.lookup_only)
                self.assertEqual(self.credit.deliver(self.transport, self.session, retry).state, state)
        self.assertEqual([c.args[0] for c in self.transport.request.call_args_list], ["POST", "GET", "GET", "GET"])
        self.assertFalse(self.accounts.queue())

    def test_collections_block_only_same_account(self):
        first, second = [self.credit.stage_collection(ORIGIN, self.session, CONTEXT.shift_id, p, Decimal(100))
                         for p in (ACCOUNT, PEOPLE[1])]
        self.assertEqual(self.credit.pending(customer_id=second.customer_id).id, second.id)
        self.assertEqual(self.credit.pending(customer_id=first.customer_id).id, first.id)

    def test_filter_five_people(self):
        self.assertEqual([p.name for p in filter_accounts(PEOPLE, "mar")], ["Marta Gómez"])
        for term in ("GOMEZ", "tia", "11923", "Gómez mAR"):
            self.assertEqual(filter_accounts(PEOPLE, term), [PEOPLE[1]])
        self.assertEqual(filter_accounts(PEOPLE, "")[0].name, "Álvaro")

    def panel(self):
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        self.addCleanup(root.destroy)
        root.withdraw()
        store = Mock()
        store.read.return_value = None
        panel = ArcaPanel(root, Path("."), store=store, outbox=SaleOutbox(self.store))
        panel.client = self.transport
        panel.accept_session(self.session)
        panel.connection_lost(ArcaProblem.CONNECTION)
        panel.check = Mock()
        return panel

    def test_checkout_and_automatic_reconnect(self):
        panel = self.panel()
        cart = DraftCart(self.store)
        cart.add_open(1, "Prueba", "8000", "")
        with patch.object(CheckoutDialog, "wait_window"), patch("mostrador.checkout_dialog.messagebox.askyesno", return_value=True):
            dialog = CheckoutDialog(panel.master, cart.order, CheckoutStore(self.store), panel.sale_context(),
                                    "rev", panel)
            self.assertFalse(dialog.choose_customer.instate(["disabled"]))
            dialog.set_account(ACCOUNT)
            self.assertFalse(dialog.confirm_button.instate(["disabled"]))
            dialog.confirm_button.invoke()
        self.assertTrue(dialog.result)
        self.assertIn("Pendiente", dialog.credit_status)
        self.transport.request.assert_not_called()
        self.assertEqual(self.accounts.read()[0][7].balance, 23000)
        operation = dialog.result.operation_id
        self.transport.request.side_effect = [
            dict(operation_id=operation, operation_type="sale", resource_id=operation, received_at="2026-12-07T23:10:00Z"),
            dict(items=[dict(ACCOUNT_JSON, balance="23000.00")], next_cursor=None),
        ]
        panel.accept_session(self.session)
        panel.start = lambda work, accept, **options: accept(work())
        panel.sync_credit()
        panel.sync_credit()
        panel.sync_credit()
        self.assertEqual([call.args[0] for call in self.transport.request.call_args_list], ["POST", "GET"])
        self.assertEqual(self.accounts.queue(), [])
        self.assertEqual(self.accounts.read()[0][7].balance, 23000)

    def test_cash_collection_updates_window_and_logout_clears_copy(self):
        panel = self.panel()
        win = FiadosWindow(panel)
        win.show()
        win.people.selection_set("7")
        win.open_selected()
        with patch("mostrador.fiados_panel.CollectionDialog") as dialog:
            dialog.return_value.result = Decimal(5000), None
            win.credit_button.invoke()
        self.assertEqual(win.account.balance, 10000)
        self.assertEqual(win.people.item("7", "values")[-1], "$10.000")
        self.assertTrue(panel.credit_checkout.next_offline(ORIGIN, self.session).command["offline"])
        panel.clear_session("Sesión cerrada.")
        panel.render()
        self.assertIsNone(win.account)
        self.assertFalse(win.people.get_children())
        self.assertTrue(win.entry.instate(["disabled"]))
        self.transport.request.assert_not_called()

    def test_both_windows_filter_while_typing_offline(self):
        panel = self.panel()
        choose = Mock()
        for callback in (None, choose):
            win = FiadosWindow(panel, choose=callback)
            win.show()
            self.assertEqual(len(win.people.get_children()), 5)
            self.assertIn("5 cuentas · actualizado", win.count.cget("text"))
            self.assertIn("sin conexión", win.access.cget("text"))
            win.entry.insert(0, "mar")
            self.assertEqual(win.people.get_children(), ("2",))
            self.assertEqual(win.people.item("2", "values")[0], "Marta Gómez")
            win.people.selection_set("2")
            win.open_selected()
            self.assertEqual(win.account, PEOPLE[1])
            if callback:
                win.credit_button.invoke()
                choose.assert_called_once_with(PEOPLE[1])
            else:
                win.close()
        self.transport.request.assert_not_called()
