import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4

from mostrador.arca import ArcaError, ArcaProblem
from mostrador.cart import CartError
from mostrador.cash import CashStore
from mostrador.drafts import DraftStore
from mostrador.supplier_payments import PaymentQueue, fields


class SupplierPayments(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.store = DraftStore(Path(folder.name) / "pos.sqlite")
        self.shift = str(uuid4())
        self.info = SimpleNamespace(station_id=uuid4(), operator_id=uuid4(),
                                    active_cash_shift=SimpleNamespace(shift_id=self.shift))
        self.session = SimpleNamespace(info=self.info, token="fake")
        self.station = SimpleNamespace(origin="test")
        self.queue = PaymentQueue(self.store, "test", self.info)
        self.state = dict(shift_id=self.shift, expected_cash="50000.00", items=[])
        self.sent = []
        self.queue.refresh(self, self.session)

    def request(self, method, path, expected, body=None, **kwargs):
        now = datetime.now(timezone.utc).isoformat()
        if method == "GET":
            if path.endswith("/suppliers"):
                return dict(items=[], generated_at=now, version="a" * 64)
            return self.state
        self.sent.append(body)
        uid = body["operation_id"]
        if path.endswith("/suppliers"):
            return dict(operation_id=uid, operation_type="create_supplier", resource_id=9, received_at=now)
        if not self.state["items"]:
            self.state.update(items=[dict(payment_id=uid, occurred_at=now, active=True, name="Kairos",
                                              amount="30000.00", expense_type="black", payment_method="cash")], expected_cash="20000.00")
            raise ArcaError(ArcaProblem.TIMEOUT)
        return dict(operation_id=uid, operation_type="supplier_payment", resource_id=uid, received_at=now)

    def test_offline_retry_lost_receipt_and_close(self):
        uid = self.queue.new_supplier("Kairos")
        self.assertEqual(self.queue.new_supplier("  KAIROS "), uid)
        self.queue.stage("supplier_payment", shift_id=self.shift,
                         **fields(uid, "30.000", "Remito (En Negro)", "Efectivo"))
        q = PaymentQueue(DraftStore(self.store.path), "test", self.info)
        cash = CashStore(self.store)
        self.assertEqual(cash.progress(self.info.station_id, self.shift).pending, 1)
        self.assertEqual(q.expected(self.shift), 20000)
        q.deliver(self, self.session)
        with self.assertRaises(ArcaError):
            q.deliver(self, self.session)
        q.refresh(self, self.session)
        self.assertEqual(q.expected(self.shift), 20000)
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE supplier_outbox SET retry_at=0")
        q.deliver(self, self.session)
        self.assertEqual(self.sent[1], self.sent[2])
        self.assertEqual(self.sent[1]["supplier_id"], uid)
        self.assertEqual(self.sent[1]["expense_type"], "black")
        self.assertEqual(cash.progress(self.info.station_id, self.shift).pending, 0)

    def test_non_cash_paused_and_required_fields(self):
        data = fields(None, "100", "Factura (En Blanco)", "Transferencia")
        self.queue.stage("supplier_payment", shift_id=self.shift, **data)
        self.assertEqual(self.queue.expected(self.shift), 50000)
        CashStore(self.store).freeze(self.info.station_id, self.shift)
        with self.assertRaises(CartError):
            self.queue.stage("supplier_payment", shift_id=self.shift, **data)
        for amount, doc in (("0", "Remito (En Negro)"), ("30,05", "Factura (En Blanco)"), ("5", "")):
            with self.assertRaises(CartError):
                fields(9, amount, doc, "Efectivo")

    def test_local_cancellation_and_origin_isolation(self):
        data = fields(None, "300", "Factura (En Blanco)", "Efectivo", detail="Limpieza")
        operation = self.queue.stage("supplier_payment", shift_id=self.shift, **data)
        self.assertFalse(PaymentQueue(self.store, "otro", self.info).due())
        self.assertEqual(self.queue.expected(self.shift), 49700)
        self.queue.cancel_unsent(operation, self.shift)
        self.assertFalse(self.queue.pending())
        self.assertEqual(self.queue.expected(self.shift), 50000)
        ambiguous = self.queue.stage("supplier_payment", shift_id=self.shift, **data)
        with self.assertRaises(ArcaError):
            self.queue.deliver(self, self.session)
        with self.assertRaises(CartError):
            self.queue.cancel_unsent(ambiguous, self.shift)

    def test_rejected_payment_requires_review(self):
        values = fields(7, "300", "Factura (En Blanco)", "Efectivo")
        op = self.queue.stage("supplier_payment", shift_id=self.shift, **values)

        def reject(*args, **kwargs):
            raise ArcaError(ArcaProblem.RESPONSE, status=409, code="reconciliation_required",
                            detail="Elegí un proveedor activo.")

        client = SimpleNamespace(station=self.station, request=reject)
        self.queue.deliver(client, self.session)
        self.assertFalse(self.queue.due())
        self.assertEqual(self.queue.pending()[0][3], "Elegí un proveedor activo.")
        cash = CashStore(self.store)
        self.assertEqual(cash.progress(self.info.station_id, self.shift).pending, 1)
        self.queue.discard(op)
        self.assertEqual(cash.progress(self.info.station_id, self.shift).pending, 0)

    def test_payment_form_offline(self):
        import tkinter as tk
        from datetime import timedelta
        from unittest.mock import patch
        from mostrador.payment_dialog import PaymentDialog

        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        root.withdraw()
        self.addCleanup(root.destroy)
        self.session.info.expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
        root.session = self.session
        widget = tk.Frame(root)
        dialog = PaymentDialog.__new__(PaymentDialog)
        dialog.parent, dialog.queue = root, self.queue
        dialog.session, dialog.shift = self.session, self.shift
        tk.Toplevel.__init__(dialog, root)
        dialog.withdraw()
        self.queue.new_supplier("Kairos")
        dialog.body(widget)
        dialog.search.set("kair")
        dialog.matches.selection_set(0)
        dialog.inputs[0].insert(0, "30000")
        root.update_idletasks()
        self.assertEqual(dialog.inputs[0].get(), "30.000")
        self.assertEqual(dialog.inputs[1].get(), "")
        self.assertEqual(dialog.inputs[2].get(), "")
        dialog.inputs[1].current(1)
        dialog.inputs[2].current(0)
        with patch("mostrador.payment_dialog.messagebox.showerror") as error:
            self.assertTrue(dialog.validate(), error.call_args)
        self.assertEqual(self.queue.expected(self.shift), 20000)
