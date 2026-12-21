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
            self.state.update(items=[dict(payment_id=uid, shift_id=self.shift, supplier_id=9, description="", receipt_number=None,
                                              occurred_at=now, active=True, name="Kairos",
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
        dialog.session, dialog.shift, dialog.item = self.session, self.shift, None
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

    def item(self, **changes):
        return dict(payment_id=str(uuid4()), shift_id=str(uuid4()), business_date="2026-12-01", supplier_id=7,
                    occurred_at="2026-12-01T15:00:00+00:00", active=True, name="Archivado", amount="30000.00",
                    expense_type="black", payment_method="cash", receipt_number=None, description="") | changes

    def test_correct_and_void_after_close(self):
        old = self.item()
        data = fields(7, "13.000", "Factura (En Blanco)", "Transferencia")
        CashStore(self.store).freeze(self.info.station_id, self.shift)
        with self.assertRaises(CartError):
            self.queue.stage("correct_payment", shift_id=self.shift, payment_id=old["payment_id"], **data)
        self.queue.stage("correct_payment", shift_id=old["shift_id"], payment_id=old["payment_id"], **data)
        self.queue.stage("void_payment", shift_id=old["shift_id"], payment_id=old["payment_id"])
        # Lo de un turno cerrado no frena el cierre del turno abierto ni cambia su efectivo.
        self.assertEqual(CashStore(self.store).progress(self.info.station_id, self.shift).pending, 0)
        self.assertEqual(self.queue.expected(self.shift), 50000)
        calls = []

        def request(method, path, expected, body=None, **kwargs):
            if method == "GET":
                return self.request(method, path, expected)
            calls.append((path.rsplit("/", 1)[1], body))
            return dict(operation_id=body["operation_id"], resource_id=body["payment_id"],
                        operation_type={"correct": "correct_payment", "void": "void_payment"}[calls[-1][0]],
                        received_at=datetime.now(timezone.utc).isoformat())

        client = SimpleNamespace(station=self.station, request=request)
        self.queue.deliver(client, self.session)
        self.queue.deliver(client, self.session)
        self.assertEqual([name for name, _ in calls], ["correct", "void"])
        self.assertEqual(calls[0][1]["amount"], "13000.00")
        self.assertEqual(calls[0][1]["shift_id"], old["shift_id"])
        self.assertFalse(self.queue.pending())

    def test_history_page_is_validated(self):
        page = dict(items=[self.item()], next_cursor=4)
        paths = []
        client = SimpleNamespace(request=lambda method, path, expected, **kw: paths.append(path) or page)
        self.assertEqual(self.queue.history(client, self.session, 9), page)
        self.assertTrue(paths[0].endswith("supplier-payments/history?before=9"))
        page["items"][0]["amount"] = "NaN"
        with self.assertRaises(ArcaError):
            self.queue.history(client, self.session)

    def test_correction_form_is_prefilled(self):
        import tkinter as tk
        from datetime import timedelta
        from unittest.mock import patch
        from mostrador.payment_dialog import PaymentDialog, PaymentHistory

        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        root.withdraw()
        self.addCleanup(root.destroy)
        self.session.info.expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
        root.session = self.session

        def build(kind, **values):
            dialog = kind.__new__(kind)
            dialog.parent, dialog.queue, dialog.shift = root, self.queue, self.shift
            for name, value in values.items():
                setattr(dialog, name, value)
            tk.Toplevel.__init__(dialog, root)
            dialog.withdraw()
            dialog.body(tk.Frame(dialog))
            dialog.cancel = lambda: None
            return dialog

        local = self.item(supplier_id=None, name="Gasto del local", description="Gasto del local")
        listing = build(PaymentHistory, history=dict(items=[self.item(), local], next_cursor=None))
        listing.listing.selection_set(0)
        listing.correct()
        action, item = listing.result
        self.assertEqual((action, item["name"]), ("correct", "Archivado"))
        form = build(PaymentDialog, session=self.session, item=item)
        self.assertEqual([i.get() for i in form.inputs], ["30.000", "Remito (En Negro)", "Efectivo", "", ""])
        form.inputs[2].current(1)
        with patch("mostrador.payment_dialog.messagebox.showerror") as error:
            self.assertTrue(form.validate(), error.call_args)
        [(_, kind, command, *_)] = self.queue.pending()
        self.assertEqual(kind, "correct_payment")
        self.assertIn('"payment_method": "transfer"', command)
        self.assertIn('"supplier_id": 7', command)
        form = build(PaymentDialog, session=self.session, item=local)
        self.assertTrue(form.local.get())
        self.assertEqual(form.inputs[4].get(), "")

    def test_cash_window_pages_corrects_and_falls_back_offline(self):
        import tkinter as tk
        from datetime import timedelta
        from unittest.mock import patch
        from mostrador.cash_panel import CashWindow

        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        root.withdraw()
        self.addCleanup(root.destroy)
        self.session.info.expires_at = datetime.now(timezone.utc) + timedelta(hours=1)
        new, old = self.item(name="Nuevo"), self.item(name="Viejo")
        lost, online = [], True

        def request(method, path, expected, **kwargs):
            if "history" not in path:
                return self.request(method, path, expected)
            if not online:
                raise ArcaError(ArcaProblem.TIMEOUT)
            return dict(items=[old], next_cursor=None) if "before=4" in path else dict(items=[new], next_cursor=4)

        def start(operation, accept, *, reject, update_connection):
            self.assertFalse(update_connection)
            try:
                outcome = operation()
            except ArcaError as error:
                reject(error.problem)
            else:
                accept(outcome)

        root.session = root.online_session = self.session
        root.logout_pending, root.job, root.editing = False, None, False
        root.cash_store = CashStore(self.store)
        root.client = SimpleNamespace(station=self.station, request=request)
        root.start, root.connection_lost = start, lost.append
        seen = []

        def listing(parent, queue, shift, history):
            seen.append(history and [item["name"] for item in history["items"]])
            action = None
            if history:
                action = ("more", history["next_cursor"]) if history["next_cursor"] else ("correct", history["items"][-1])
            return SimpleNamespace(result=action)

        with patch.object(CashWindow, "render"), patch("mostrador.cash_panel.PaymentHistory", listing), \
                patch("mostrador.cash_panel.PaymentDialog", return_value=SimpleNamespace(result="id")) as form:
            window = CashWindow(root)
            window.payments()
            root.update()
            self.assertEqual(seen, [["Nuevo"], ["Nuevo", "Viejo"]])
            self.assertEqual(form.call_args.args[4], old)
            self.assertIn("guardada", window.message.get())
            online = False
            window.payments()
            root.update()
            self.assertIsNone(seen[-1])
            self.assertEqual(lost, [ArcaProblem.TIMEOUT])
            self.assertFalse(root.editing)
