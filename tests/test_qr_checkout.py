import json
import tkinter as tk
import unittest
from contextlib import closing
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID, uuid4

from mostrador import theme
from mostrador.arca import ArcaClient, ArcaError, ArcaProblem, POS_PREFIX
from mostrador.cart import CartError
from mostrador.checkout import CheckoutStore
from mostrador.checkout_dialog import CheckoutDialog
from mostrador.drafts import DraftCart, DraftStore
from mostrador.operations_backup import snapshot
from mostrador.operations_restore import replace_operations
from test_checkout import CONTEXT


class QrTestCase(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "operativa.sqlite3"
        self.drafts = DraftStore(self.path)
        cart = DraftCart(self.drafts)
        cart.add_open(1, "Prueba", "12500", "Pedido de prueba")
        self.order = cart.order
        self.store = CheckoutStore(self.drafts)

    def attempt(self):
        attempt, = self.store.attempts(self.order.id)
        return attempt


class QrStoreTests(QrTestCase):
    def test_pending_survives_backup_and_protects_order(self):
        self.store.start_qr(self.order, CONTEXT, Decimal("12000"))
        attempt = self.attempt()
        self.assertEqual(str(UUID(attempt.id)), attempt.id)
        self.assertIsNotNone(attempt.qr_started_at)
        backup = self.path.with_suffix(".mostral")
        backup.write_bytes(snapshot(self.drafts, str(CONTEXT.station_id)))
        replace_operations(self.path, backup, str(CONTEXT.station_id))
        self.store = CheckoutStore(DraftStore(self.path))
        self.assertEqual(self.attempt(), attempt)
        with self.assertRaises(CartError):
            self.store.start_qr(self.order, CONTEXT, Decimal("500"))
        with self.assertRaises(CartError):
            self.drafts.cancel(self.order)
        with self.assertRaises(CartError):
            self.drafts.save_active(self.order, ())
        for reference in (None, "123"):
            with self.assertRaises(CartError):
                self.store.resolve_attempt(self.order, CONTEXT, attempt.id, reference)
        with self.assertRaises(CartError):
            self.store.confirm(self.order, CONTEXT, self.order.total, "r", displayed_attempts=[attempt])
        self.assertEqual(self.attempt(), attempt)

    def test_mismatched_or_incomplete_response_never_resolves(self):
        self.store.start_qr(self.order, CONTEXT, Decimal("12500"))
        attempt = self.attempt()
        order = dict(request_id=attempt.id, amount="12500.00", state="approved", reference="123")
        for change in (dict(amount="125.00"), dict(request_id=str(uuid4()), state="expired"),
                       dict(reference=None), dict(reference="  "), dict(state="unknown")):
            with self.assertRaises(CartError):
                self.store.apply_qr(self.order, CONTEXT, attempt, order | change)
            self.assertEqual(self.attempt(), attempt)


class FakeArca(ArcaClient):
    def __init__(self, store, order):
        self.store, self.order = store, order
        self.posts = []
        self.calls = []
        self.saved = None
        self.enabled = True
        self.state = "waiting"
        self.cut = None
        self.gate = Event()
        self.gate.set()

    def request(self, method, path, expected, *, operator_token, error_details, body=None):
        self.calls.append((method, path, expected, operator_token, error_details))
        self.gate.wait(3)
        if path.endswith("/status"):
            if self.enabled is None:
                raise ArcaError(ArcaProblem.ROUTE, status=404)
            return dict(enabled=self.enabled, reason=None)
        if body:
            self.posts.append((body, self.store.attempts(self.order.id)))
            if self.cut == "busy":
                raise ArcaError(ArcaProblem.SERVICE, status=409, code="qr_busy", detail="Hay otro QR pendiente.")
            if self.cut == "unavailable":
                raise ArcaError(ArcaProblem.SERVICE, status=503, code="qr_unavailable")
            if self.cut == "conflict":
                raise ArcaError(ArcaProblem.RESPONSE, status=409, code="idempotency_conflict")
            if self.cut != "before":
                self.saved = body
        if self.cut:
            raise ArcaError(ArcaProblem.TIMEOUT)
        if not self.saved:
            raise ArcaError(ArcaProblem.ROUTE, status=404)
        reference = "987654" if self.state in ("approved", "review") else None
        return dict(request_id=self.saved["request_id"], amount=self.saved["amount"], state=self.state,
                    reference=reference, message=None, expires_at=None)


class QrDialogTests(QrTestCase):
    def setUp(self):
        super().setUp()
        try:
            self.root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        self.addCleanup(self.root.destroy)
        self.root.tk.call("tk", "scaling", 120 / 72)
        theme.apply(self.root)
        self.root.update()
        self.client = FakeArca(self.store, self.order)
        self.addCleanup(self.client.gate.set)

    def open(self):
        panel = SimpleNamespace(client=self.client, sale_context=lambda: CONTEXT,
                                online_session=SimpleNamespace(token="operador", info=SimpleNamespace(permissions={"sell"})),
                                verify_electronic=lambda accept, reject: accept())
        with patch.object(CheckoutDialog, "wait_window"), \
                patch("mostrador.window_placement.monitor_work_area", return_value=(0, 0, 1366, 720)):
            dialog = CheckoutDialog(self.root, self.order, self.store, CONTEXT, "r", panel)
            self.dialog = dialog
            if not dialog.pending:
                dialog.electronic_section.header.invoke()
                dialog.method.current(3)
                dialog.select_method()
        self.root.update()
        return dialog

    def settle(self):
        limit = monotonic() + 4
        while self.dialog.qr.running and monotonic() < limit:
            self.root.update()
            sleep(.005)
        self.root.update()
        self.assertFalse(self.dialog.qr.running)

    def begin(self):
        dialog = self.open()
        self.settle()
        dialog.qr_button.invoke()
        self.settle()
        return dialog

    def test_mixed_approval_focus_and_explicit_save(self):
        dialog = self.open()
        self.settle()
        self.assertEqual(dialog.qr_button.cget("text"), "Cobrar con QR · $12.500")
        self.assertLessEqual(dialog.qr_button.winfo_rooty() + dialog.qr_button.winfo_height(),
                             dialog.confirm_button.winfo_rooty())
        dialog.received.set("2500")
        self.assertEqual(dialog.qr_button.cget("text"), "Cobrar con QR · $10.000")
        dialog.qr_button.invoke()
        self.settle()
        attempt = self.attempt()
        self.assertEqual(self.client.posts[0][0], dict(request_id=attempt.id, shift_id=str(CONTEXT.shift_id),
                                                       amount="10000.00"))
        before, = self.client.posts[0][1]
        self.assertEqual(before.id, attempt.id)
        self.assertIsNotNone(before.qr_started_at)
        self.assertIn("escanee", dialog.pending_text.get())
        self.assertFalse(dialog.discard_button.winfo_ismapped())
        self.assertFalse(dialog.new_payment.winfo_ismapped())
        self.assertTrue(dialog.confirm_button.instate(["disabled"]))
        self.assertLessEqual(dialog.confirm_button.winfo_rooty() + dialog.confirm_button.winfo_height(), 720)
        self.assertLessEqual(dialog.cancel_qr_button.winfo_rootx() + dialog.cancel_qr_button.winfo_width(),
                             dialog.winfo_rootx() + dialog.winfo_width())
        self.client.state = "approved"
        with patch.object(dialog.confirm_button, "focus_set") as focus:
            dialog.request_qr()
            self.settle()
            focus.assert_called_once()
        self.assertEqual(self.attempt().reference, "987654")
        self.assertIsNone(dialog.result)
        self.assertEqual(self.drafts.active(), self.order)
        dialog.confirm_button.invoke()
        with closing(self.drafts.connect()) as db:
            sale = json.loads(db.execute("SELECT snapshot FROM local_sale").fetchone()[0])
        self.assertEqual(sale["payments"][0], dict(method="mercado_pago", amount="10000.00", status="confirmed",
                                                   confirmation_reference="987654"))
        self.assertEqual(sale["payments"][1]["amount"], "2500.00")
        path = POS_PREFIX + "payments/qr"
        self.assertEqual(self.client.calls, [
            ("GET", path + "/status", 200, "operador", True),
            ("POST", path, (200, 201), "operador", True),
            ("GET", path + "/" + attempt.id, 200, "operador", True),
        ])

    def test_cuts_before_and_after_post_reopen_same_request(self):
        for cut, posts in (("before", 2), ("after", 1)):
            with self.subTest(cut=cut):
                dialog = self.open()
                self.settle()
                self.client.posts.clear()
                self.client.saved = None
                self.client.cut = cut
                self.client.state = "waiting"
                dialog.electronic_amount.set("1234")
                dialog.qr_button.invoke()
                self.settle()
                self.assertTrue(dialog.reference_entry.winfo_ismapped())
                attempt = self.attempt()
                dialog.cancel()
                self.assertIsNone(dialog.qr.timer)
                self.client.cut = None
                self.store = CheckoutStore(DraftStore(self.path))
                dialog = self.open()
                self.settle()
                self.assertEqual(len(self.client.posts), posts)
                self.assertEqual({body["request_id"] for body, _ in self.client.posts}, {attempt.id})
                self.assertEqual(self.attempt().qr_state, "waiting")
                self.client.state = "expired"
                dialog.request_qr()
                self.settle()
                self.assertEqual(self.store.attempts(self.order.id), [])
                self.assertTrue(dialog.new_payment.winfo_ismapped())
                dialog.cancel()

    def test_cancel_follows_returned_state_even_if_already_paid(self):
        dialog = self.begin()
        for state in ("creating", "verifying", "approved"):
            self.client.state = state
            dialog.cancel_qr_button.invoke()
            self.settle()
            self.assertEqual(self.attempt().qr_state, state)
            self.assertEqual(self.client.calls[-1][:2],
                             ("POST", POS_PREFIX + f"payments/qr/{self.attempt().id}/cancel"))
            if state != "approved":
                self.assertTrue(dialog.confirm_button.instate(["disabled"]))
                self.assertIn("No vuelvas a cobrar", dialog.pending_text.get())
        self.assertEqual(self.attempt().reference, "987654")
        self.assertEqual(len(self.client.posts), 1)

    def test_canceled_failed_and_busy_allow_another_method(self):
        dialog = self.open()
        self.settle()
        for state in ("canceled", "failed", "busy", "unavailable"):
            self.client.state = "waiting"
            self.client.cut = state if state in ("busy", "unavailable") else None
            dialog.qr_button.invoke()
            self.settle()
            if state == "busy":
                self.assertIn("otro QR", dialog.error.get())
            elif state == "unavailable":
                self.assertIn("no está disponible", dialog.error.get())
            else:
                self.client.state = state
                dialog.cancel_qr_button.invoke()
                self.settle()
            self.assertEqual(self.store.attempts(self.order.id), [])
            self.assertTrue(dialog.new_payment.winfo_ismapped())
        dialog.method.current(0)
        dialog.select_method()
        dialog.electronic_amount.set("12500")
        dialog.register_button.invoke()
        self.assertEqual(self.attempt().method, "transfer")

    def test_conflict_cannot_unlock_payment(self):
        self.client.cut = "conflict"
        dialog = self.begin()
        self.assertIn("no coinciden", dialog.pending_text.get())
        self.assertTrue(dialog.confirm_button.instate(["disabled"]))
        self.assertIsNone(self.attempt().reference)
        self.assertEqual(len(self.client.posts), 1)

    def test_review_manual_number_does_not_unlock_or_duplicate(self):
        dialog = self.begin()
        self.client.state = "review"
        dialog.request_qr()
        self.settle()
        self.assertIn("987654", dialog.pending_text.get())
        self.assertLessEqual(dialog.cancel_qr_button.winfo_rooty() + dialog.cancel_qr_button.winfo_height(),
                             dialog.confirm_button.winfo_rooty())
        dialog.reference.set("987654")
        dialog.credit_button.invoke()
        self.assertEqual(self.attempt().manual_reference, "987654")
        self.assertIsNone(self.attempt().reference)
        self.assertTrue(dialog.confirm_button.instate(["disabled"]))
        dialog.cancel()
        self.client.saved = None
        dialog = self.open()
        self.settle()
        self.assertEqual(dialog.reference.get(), "987654")
        self.assertEqual(len(self.client.posts), 1)
        self.assertIsNone(self.attempt().reference)

    def test_old_server_and_disabled_keep_manual_checkout(self):
        for enabled in (None, False):
            self.client.enabled = enabled
            dialog = self.open()
            self.settle()
            self.assertFalse(dialog.qr_button.winfo_ismapped())
            self.assertTrue(dialog.mp_help.winfo_ismapped())
            self.assertEqual(dialog.register_button.cget("text"), "Iniciar cobro")
            dialog.electronic_amount.set("12500")
            dialog.register_button.invoke()
            self.assertIsNone(self.attempt().qr_started_at)
            with patch("mostrador.checkout_dialog.messagebox.askyesno", return_value=True):
                dialog.discard_button.invoke()
            dialog.cancel()
        self.assertFalse(self.client.posts)

    def test_close_during_query_stops_polling_and_resumes_existing_order(self):
        self.client.gate.clear()
        dialog = self.open()
        self.assertTrue(dialog.qr.running)
        self.assertTrue(dialog.mp_help.winfo_ismapped())
        self.client.gate.set()
        self.settle()
        dialog.qr_button.invoke()
        self.settle()
        attempt = self.attempt()
        self.client.gate.clear()
        dialog.request_qr()
        self.assertTrue(dialog.qr.running)
        dialog.cancel()
        self.assertIsNone(dialog.qr.timer)
        self.assertIsNone(dialog.qr_clock)
        self.client.state = "approved"
        self.client.gate.set()
        self.open()
        self.settle()
        self.assertEqual(self.attempt().id, attempt.id)
        self.assertEqual(self.attempt().reference, "987654")
        self.assertEqual(len(self.client.posts), 1)

    def test_automatic_poll_and_persisted_attempt_before_first_post(self):
        self.store.start_qr(self.order, CONTEXT, self.order.total)
        attempt = self.attempt()
        with patch("mostrador.qr_checkout.POLL_MS", 100):
            dialog = self.open()
            self.settle()
            self.assertEqual(self.attempt().qr_state, "waiting")
            self.client.state = "approved"
            limit = monotonic() + 2
            while dialog.pending and monotonic() < limit:
                self.root.update()
                sleep(.01)
        self.assertIsNone(dialog.pending)
        self.assertIsNone(dialog.qr.timer)
        self.assertEqual(self.attempt().reference, "987654")
        self.assertEqual([post["request_id"] for post, _ in self.client.posts], [attempt.id])
