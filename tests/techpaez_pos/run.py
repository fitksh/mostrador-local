"""Aceptación de Mostral POS con dos puestos y servicios descartables."""

import gc
import json
import platform
import shutil
import sqlite3
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from tkinter import ttk
from unittest.mock import patch
from uuid import UUID, uuid4

from support import (
    ARCA_PORT, CATEGORY, CUSTOMER, DYS_PORT, READ_TOKEN, ROOT, UNIT_CODE, WEIGHT_CODE, backend,
    fiscal_worker, make_tls, modal, proxy, run_app, seed, seed_mp, wait,
)

from mostrador import sync
from mostrador.arca import ARCA_CA_FILENAME, POS_PREFIX, QR_PATH, ArcaClient, ArcaError, Station
from mostrador.branding import profile_directory
from mostrador.cart import money
from mostrador.cart_window import PausedOrdersDialog
from mostrador.catalog import Catalog
from mostrador.checkout import ELECTRONIC_METHODS
from mostrador.checkout_dialog import CheckoutDialog
from mostrador.correction_dialog import CorrectionDialog
from mostrador.entry_dialog import EntryDialog
from mostrador.fiados import CUSTOMERS, FiadosClient
from mostrador.fiados_panel import CollectionDialog, FiadosWindow
from mostrador.sale_sync import SALES_PATH
from mostrador.drafts import DraftStore
from mostrador.supplier_payments import PaymentQueue, fields

OPEN_LINE = "Golosina ocasional de prueba"


def pending_job(root, panel):
    wait(root, lambda: panel.job is None)


def press(root, panel, button):
    pending_job(root, panel)
    assert button.instate(["!disabled"]), button.cget("text")
    button.invoke()
    pending_job(root, panel)


def cash_amount(root, window, key, value):
    button = window.buttons[key]
    assert button.instate(["!disabled"]), window.message.get()

    def fill(dialog):
        dialog.entries[0].insert(0, value)
        dialog.ok()

    modal(window, EntryDialog, button.invoke, fill)
    pending_job(root, window.panel)


def queue_record(panel, identifier):
    with closing(panel.outbox.drafts.connect()) as db:
        return db.execute("SELECT state, attempts FROM sale_outbox WHERE operation_id = ?", (identifier,)).fetchone()


def open_account(root, window, identifier):
    window.query.set(CUSTOMER)
    # Las cuentas se copian al puesto en segundo plano y se filtran al escribir.
    wait(root, lambda: str(identifier) in window.people.get_children(), "No llegó la cuenta de prueba")
    window.people.selection_set(str(identifier))
    root.update()
    press(root, window.panel, window.open_button)
    assert window.account and window.account.customer_id == identifier


def open_sale(root, history, identifier):
    history.query["identifier"].set(identifier)
    press(root, history.panel, history.remote_button)
    assert history.snapshot["operation_id"] == identifier, history.notice.get()


class Circuit:
    def __init__(self, directory, cert, links, catalog_ids, identities):
        self.directory, self.links, self.catalog_ids, self.identities = directory, links, catalog_ids, identities
        self.account = identities["account"]
        self.profiles = {name: directory / name for name in links}
        self.stations = {
            name: Station.parse(name, f"https://127.0.0.1:{link.server_port}", identities[name][0])
            for name, link in links.items()
        }
        self.clients = {name: ArcaClient(station, cert) for name, station in self.stations.items()}
        self.ids = {}
        for name, profile in self.profiles.items():
            folder = profile_directory(profile)
            data = folder / "datos"
            data.mkdir(parents=True)
            shutil.copy2(cert, data / sync.CA_FILENAME)
            shutil.copy2(cert, folder / ARCA_CA_FILENAME)
            if name == "Cristi":
                (data / "balanza.json").write_text('{"modo":"simulador"}', encoding="utf-8")
            result = sync.sync_catalog(Catalog(data / "catalogo.sqlite3"), data / sync.CA_FILENAME)
            assert result is sync.SyncResult.UPDATED

    def run(self, name, scenario, *, select=True):
        def login(root, app):
            panel = app.arca
            pending_job(root, panel)
            panel.login(*self.identities[name][1:])
            pending_job(root, panel)
            assert panel.online_session, panel.summary.get()
            if select:
                assert panel.selected_shift is not None, panel.summary.get()
            database = panel.outbox.drafts.path.resolve()
            assert database.is_relative_to(self.profiles[name].resolve())
            scenario(root, app)
        run_app(self.profiles[name], self.stations[name], login)
        gc.collect()

    def client_session(self, name):
        client = self.clients[name]
        return client, client.login(*self.identities[name][1:])

    @staticmethod
    def cart(app):
        app.open_cart()
        return app.cart_window

    def quick(self, cart, amount):
        cart.query.set(OPEN_LINE)
        assert not cart.results
        cart.open_quick_search()
        assert cart.description.get() == OPEN_LINE
        cart.category.current(cart.category_ids.index(self.catalog_ids["category"]))
        cart.amount.set(amount)
        cart.add_open()

    def open_and_pause(self, root, app):
        print(f"Tk {root.tk.call('info', 'patchlevel')}", flush=True)
        summary = app.expiry_summary
        wait(root, lambda: summary.data is not None, "No llegó el resumen de vencimientos")
        groups, more = summary.data
        assert [len(items) for items in groups] == [0, 0, 1, 0] and not more
        item = groups[2][0]
        assert item["name"] == "Paquete de prueba" and item["days"] == 5
        assert app.expiry_pill.winfo_manager() and summary.window is not None
        summary.close()
        print("RESUMEN AL INGRESAR: un producto por vencer, con aviso fijo en la barra.", flush=True)
        app.arca.open_cash()
        cash = app.arca.cash_window
        pending_job(root, app.arca)
        cash_amount(root, cash, "open", "1000")
        current = cash.session.info.active_cash_shift
        assert current, cash.message.get()
        self.ids["shift"] = str(current.shift_id)
        assert app.arca.selected_shift == current, "La sesión no tomó sola el turno recién abierto"
        cash.withdraw()

        cart = self.cart(app)
        cart.query.set(WEIGHT_CODE)
        cart.submit_search()
        assert cart.scale.product and cart.scale.product.product.id == self.catalog_ids["weight"]
        scale = next(child for child in cart.scale.winfo_children() if isinstance(child, ttk.Combobox))
        scale.set("300 g")
        scale.event_generate("<<ComboboxSelected>>")
        wait(root, lambda: "0,300 kg netos · Peso estable" in cart.scale.reading.get(), "La pesada no se estabilizó")
        cart.submit_search()
        assert cart.cart.lines, (cart.scale.reading.get(), cart.status.get())
        assert cart.cart.lines[0].net_grams == 300 and cart.cart.lines[0].amount == 300
        cart.query.set(UNIT_CODE)
        cart.submit_search()
        assert cart.cart.lines[1].product.id == self.catalog_ids["unit"]
        unit, warning = self.catalog_ids["unit"], f"Revisá la fecha: un lote vence el {self.identities['expires']}"
        wait(root, lambda: cart.expiries.messages.get(unit) == warning, "No apareció el aviso de vencimiento")
        assert any(label.cget("text") == warning and label.winfo_manager() for label in cart.expiry_labels[unit])
        assert not cart.expiries.messages[self.catalog_ids["weight"]]
        print(f"VENCIMIENTO: {warning}.", flush=True)
        self.quick(cart, "100")
        assert cart.cart.total == 1100 and cart.cart.lines[2].description == OPEN_LINE

        self.links["Cristi"].offline = True
        app.arca.check()
        pending_job(root, app.arca)
        assert app.arca.sale_context().offline
        other, session = self.client_session("Kirchner")
        assert str(other.refresh(session).info.active_cash_shift.shift_id) == self.ids["shift"]
        self.ids["draft"] = cart.cart.order.id
        cart.pause_button.invoke()
        assert cart.cart.order is None and cart.cart.store.paused()[0].id == self.ids["draft"]
        self.links["Cristi"].offline = False
        print("CRISTI: 300 g Aura simulada, artículo por código y renglón libre; pedido pausado durante su corte.", flush=True)

    def submit_mixed(self, root, app):
        cart = self.cart(app)
        assert not cart.cart.lines
        assert cart.cart.store.paused()[0].id == self.ids["draft"]
        modal(cart, PausedOrdersDialog, cart.paused_button.invoke, lambda dialog: dialog.recover_button.invoke())
        assert cart.cart.total == 1100 and cart.cart.order.id == self.ids["draft"]

        def pay(dialog):
            dialog.method.current(tuple(ELECTRONIC_METHODS).index("mercado_pago"))
            dialog.method.event_generate("<<ComboboxSelected>>")
            dialog.electronic_amount.set("300")
            dialog.register_button.invoke()
            wait(root, lambda: not dialog.verifying)
            dialog.reference.set("SIM-most26")
            dialog.credit_button.invoke()
            wait(root, lambda: not dialog.verifying)
            assert dialog.attempts[0].reference == "SIM-most26", dialog.error.get()

            def choose(window):
                open_account(root, window, self.account)
                assert window.account.balance == 0
                window.credit_button.invoke()

            modal(dialog, FiadosWindow, dialog.choose_customer.invoke, choose)
            dialog.credit_amount.set("500")
            dialog.received.set("500")
            assert money(200) in dialog.change_label.cget("text")
            self.links["Cristi"].lose = SALES_PATH
            dialog.confirm_button.invoke()
            wait(root, lambda: not dialog.winfo_exists() or not dialog.verifying)

        order = cart.cart.order.id
        with patch("tkinter.messagebox.showwarning") as warning:
            modal(cart, CheckoutDialog, cart.checkout_button.invoke, pay)
        assert "No vuelvas a cobrarlo" in warning.call_args.args[1]
        assert cart.cart.order is None or cart.cart.order.id != order, "El fiado sin confirmar sigue en el carrito"
        pending = app.arca.credit_checkout.pending(order)
        assert pending and self.links["Cristi"].lose is None
        self.ids["mixed"] = pending.id

    def recover_mixed(self, root, app):
        cart = self.cart(app)

        # El pedido quedó apartado: la cola lo consulta por ID sin intervención.
        wait(root, lambda: (queue_record(app.arca, self.ids["mixed"]) or [""])[0] == "confirmed", seconds=30)
        pending_job(root, app.arca)
        assert not cart.cart.store.paused()
        assert cart.cart.order is None
        assert queue_record(app.arca, self.ids["mixed"])[0] == "confirmed"
        assert [status for method, route, status, _ in self.links["Cristi"].events
                if method == "POST" and route == SALES_PATH] == [201]
        print("REPARTO: $300 efectivo, $300 MP y $500 fiado; recuperó la venta por ID tras reiniciar.", flush=True)

    def cash_offline(self, root, app):
        cart = self.cart(app)
        assert not cart.cart.store.paused()
        self.links["Kirchner"].offline = True
        app.arca.check()
        pending_job(root, app.arca)
        assert app.arca.sale_context().offline
        other, session = self.client_session("Cristi")
        assert str(other.refresh(session).info.active_cash_shift.shift_id) == self.ids["shift"]
        cart.query.set(UNIT_CODE)
        cart.submit_search()
        self.quick(cart, "500")
        assert cart.cart.total == 1200
        identifier = str(UUID(cart.cart.order.id))

        def pay(dialog):
            assert dialog.register_button.instate(["disabled"])
            dialog.received.set("1200")
            dialog.confirm_button.invoke()
            assert dialog.result.operation_id == identifier

        modal(cart, CheckoutDialog, cart.checkout_button.invoke, pay)
        self.ids["cash"] = identifier
        assert queue_record(app.arca, identifier) == ("pending", 0)
        link = self.links["Kirchner"]
        link.offline = False
        link.lose = SALES_PATH
        app.arca.check()
        pending_job(root, app.arca)
        wait(root, lambda: link.lose is None and app.arca.job is None)
        assert queue_record(app.arca, identifier)[0] == "pending"
        print("KIRCHNER: guardó $1.200 sin red propia; Cristi siguió conectado y ARCA recibió el cobro una vez.", flush=True)

    def recover_cash(self, root, app):
        wait(root, lambda: queue_record(app.arca, self.ids["cash"])[0] == "confirmed", seconds=14)
        pending_job(root, app.arca)
        events = self.links["Kirchner"].events
        assert any(m == "GET" and path.endswith(self.ids["cash"]) and status == 200 for m, path, status, _ in events)
        assert len([1 for m, path, status, _ in events if m == "POST" and path == SALES_PATH and status == 201]) == 1

    def race_credit(self):
        barrier = Barrier(2, timeout=6)
        sessions = {name: self.client_session(name) for name in self.stations}
        identifiers = {name: str(uuid4()) for name in sessions}

        def collect(name):
            client, session = sessions[name]
            command = dict(operation_id=identifiers[name], station_id=str(session.info.station_id),
                           operator_id=str(session.info.operator_id), occurred_at=datetime.now(timezone.utc).isoformat(),
                           shift_id=self.ids["shift"], customer_id=self.account, amount="400.00",
                           payments=[dict(method="cash", amount="400.00", tendered="400.00", change="0.00")])
            barrier.wait()
            try:
                receipt = client.request("POST", f"{CUSTOMERS}/{self.account}/payments", 201,
                                         operator_token=session.token, error_details=True, body=command)
                assert receipt["operation_id"] == command["operation_id"]
                return 201, receipt["operation_id"]
            except ArcaError as error:
                assert error.code == "insufficient_balance", (error.status, error.code, error.detail)
                return error.status, None

        with ThreadPoolExecutor(max_workers=2) as rooms:
            results = list(rooms.map(collect, sessions))
        assert sorted(status for status, _ in results) == [201, 422], results
        self.ids["race_credit"] = next(identifier for status, identifier in results if status == 201)
        for client, session in sessions.values():
            assert FiadosClient(client, session).account(self.account).balance == 100
        print("FIADOS: dos cobros concurrentes de $400 sobre deuda de $500 dieron 201 y 422; ambos vieron $100.", flush=True)

    def collect_small(self, root, app):
        app.arca.open_fiados()
        window = app.arca.fiados
        open_account(root, window, self.account)
        assert window.account.balance == 100
        link = self.links["Kirchner"]
        link.lose = f"{CUSTOMERS}/{self.account}/payments"

        def fill(dialog):
            dialog.amount.delete(0, "end")
            dialog.amount.insert(0, "50")
            dialog.ok()

        modal(window, CollectionDialog, window.credit_button.invoke, fill)
        pending_job(root, app.arca)
        assert window.pending_collection and link.lose is None
        self.ids["collection"] = window.pending_collection.id

    def recover_small(self, root, app):
        app.arca.open_fiados()
        window = app.arca.fiados
        assert window.pending_collection.id == self.ids["collection"]
        press(root, app.arca, window.credit_button)
        assert window.pending_collection is None and window.account.balance == 50
        result = subprocess.run(["node", str(ROOT / "tests/techpaez_pos/mobile.mjs"),
                                 str(self.directory / "chrome-mobile"), str(self.account), "50", window.account.name],
                                cwd=ROOT, encoding="utf-8", capture_output=True, timeout=18)
        if result.returncode:
            raise RuntimeError(result.stderr)
        print(result.stdout.strip(), flush=True)

    def invoice_and_return(self, root, app):
        panel = app.arca
        panel.open_billing()
        fiscal = panel.billing_window
        fiscal.reference.set(self.ids["mixed"])
        press(root, panel, fiscal.consult_button)
        assert "Aprobado" in fiscal.payment_status.get()
        press(root, panel, fiscal.buttons["request"])
        assert fiscal_worker(True) == ["emit"]
        press(root, panel, fiscal.consult_button)
        assert "incierto" in fiscal.status.get()
        press(root, panel, fiscal.buttons["recover"])
        assert fiscal_worker(False) == ["lookup"]
        press(root, panel, fiscal.consult_button)
        assert "PDF disponible" in fiscal.status.get()
        self.ids["invoice"] = fiscal.current[1].request_id
        with patch("tkinter.filedialog.asksaveasfilename", return_value=str(self.directory / "factura-prueba.pdf")):
            press(root, panel, fiscal.pdf_button)
        assert (self.directory / "factura-prueba.pdf").read_bytes().startswith(b"%PDF-")
        fiscal.withdraw()

        panel.open_history()
        history = panel.history_window
        open_sale(root, history, self.ids["mixed"])
        assert history.options.sale["lines"][0]["net_grams"] == 300

        def fill(dialog):
            dialog.reason.set("Devolución ficticia de 50 g")
            dialog.quantities[1].set("50")
            cash_slot = next(row for row in dialog.allocations
                             if dialog.options.sale["payments"][row[0] - 1]["method"] == "cash")
            cash_slot[1].set("50")
            dialog.ok()

        modal(history, CorrectionDialog, history.return_button.invoke, fill)
        pending_job(root, panel)
        assert history.adjustments[0]["cash_refund"] == "50.00"
        assert history.adjustments[0]["fiscal_review_required"] and history.options.lines[1] == 250
        self.ids["return"] = history.adjustments[0]["correction"]["operation_id"]
        print("FISCAL Y DEVOLUCIÓN: un comprobante recuperado, devolución de 50 g por $50 y revisión fiscal visible.", flush=True)

    def prepare_cristi(self, root, app):
        app.arca.open_cash()
        cash = app.arca.cash_window
        pending_job(root, app.arca)
        press(root, app.arca, cash.buttons["prepare"])
        assert cash.buttons["close"].instate(["disabled"])
        assert "Resumen provisional" in cash.totals.get()

    def prepare_kirchner(self, root, app):
        app.arca.open_cash()
        cash = app.arca.cash_window
        pending_job(root, app.arca)
        press(root, app.arca, cash.buttons["prepare"])
        assert cash.context()[2].pending == 0

    def close(self, root, app):
        app.arca.open_cash()
        cash = app.arca.cash_window
        pending_job(root, app.arca)
        assert cash.report["shift"]["expected_cash"] == "2900.00", cash.report["shift"]
        totals = cash.report["totals"]
        assert [totals[field] for field in ("cash_sales", "electronic_sales", "new_debt", "cash_collections", "cash_refunds")] == [
            "1500.00", "300.00", "500.00", "450.00", "50.00",
        ], totals
        summary = cash.summary.get("1.0", "end")
        assert "Efectivo esperado $2.900" in summary and "Fiado nuevo $500" in summary, summary
        self.links["Cristi"].lose = POS_PREFIX + f"cash-shifts/{self.ids['shift']}/close"
        cash_amount(root, cash, "close", "2895")
        assert cash.context()[1] and self.links["Cristi"].lose is None
        self.ids["close"] = cash.context()[1].id

    def recover_and_open(self, root, app):
        app.arca.open_cash()
        cash = app.arca.cash_window
        pending_job(root, app.arca)
        assert cash.context()[1].id == self.ids["close"]
        press(root, app.arca, cash.buttons["recover"])
        assert cash.report["shift"]["difference"] == "-5.00"
        assert self.ids["close"] in cash.totals.get()
        cash_amount(root, cash, "open", "700")
        assert cash.report["shift"]["expected_cash"] == "700.00" and cash.report["totals"]["cash_sales"] == "0.00"
        self.ids["new_shift"] = cash.report["shift"]["shift_id"]
        assert self.ids["new_shift"] != self.ids["shift"]
        assert str(app.arca.selected_shift.shift_id) == self.ids["new_shift"], "La sesión no tomó el turno nuevo"
        print("ARQUEO: $2.900 esperados, $2.895 contados, diferencia −$5; turno nuevo con $700 y ventas en cero.", flush=True)

    def supplier_payment(self):
        """Un puesto paga y el otro corrige y anula, con la cola local y el historial reales."""
        queues = {}
        for name in self.stations:
            client, session = self.client_session(name)
            store = DraftStore(self.directory / f"pagos-{name}.sqlite3")
            queues[name] = PaymentQueue(store, client.station.origin, session.info), client, session
            queues[name][0].refresh(client, session)
        queue, client, session = queues["Cristi"]
        data = fields(None, "100", "Remito (En Negro)", "Efectivo")
        payment = queue.stage("supplier_payment", shift_id=self.ids["new_shift"], **data)
        queue.deliver(client, session)
        assert not queue.pending() and queue.expected(self.ids["new_shift"]) == 600
        queue, client, session = queues["Kirchner"]
        [item] = queue.history(client, session)["items"]
        assert (item["payment_id"], item["amount"], item["active"]) == (payment, "100.00", True), item
        queue.stage("correct_payment", shift_id=item["shift_id"], payment_id=payment,
                    **fields(None, "40", "Factura (En Blanco)", "Efectivo"))
        queue.deliver(client, session)
        assert not queue.pending() and queue.expected(self.ids["new_shift"]) == 660, queue.pending()
        queue.stage("void_payment", shift_id=item["shift_id"], payment_id=payment)
        queue.deliver(client, session)
        [item] = queue.history(client, session)["items"]
        assert not queue.pending() and queue.expected(self.ids["new_shift"]) == 700 and not item["active"], item
        print("PROVEEDORES: Cristi pagó $100; Kirchner lo corrigió a $40 y lo anuló; la caja siguió cada cambio.", flush=True)

    def start_qr(self, root, dialog, received):
        dialog.received.set(received)
        dialog.method.current(tuple(ELECTRONIC_METHODS).index("mercado_pago"))
        dialog.method.event_generate("<<ComboboxSelected>>")
        wait(root, dialog.qr_button.winfo_manager, "No se ofreció el QR")
        assert dialog.qr_button.instate(["!disabled"]), dialog.error.get()
        caption = dialog.qr_button.cget("text")
        dialog.qr_button.invoke()
        assert dialog.pending_qr(), dialog.error.get()
        return caption

    def qr_cut(self, root, app):
        """Se pierde la respuesta del alta y se cierra Mostral con el QR en curso."""
        cart = self.cart(app)
        self.quick(cart, "500")
        link = self.links["Kirchner"]

        def pay(dialog):
            link.lose = QR_PATH
            assert self.start_qr(root, dialog, "200") == "Cobrar con QR · $300"
            self.ids["qr"] = dialog.pending.id
            wait(root, lambda: link.lose is None and not dialog.qr.running)
            assert dialog.pending_qr() and dialog.confirm_button.instate(["disabled"])

        self.ids["qr_sale"] = str(UUID(cart.cart.order.id))
        modal(cart, CheckoutDialog, cart.checkout_button.invoke, pay)

    def qr_recover(self, root, app):
        cart = self.cart(app)
        if not cart.cart.lines:
            modal(cart, PausedOrdersDialog, cart.paused_button.invoke, lambda dialog: dialog.recover_button.invoke())
        assert str(UUID(cart.cart.order.id)) == self.ids["qr_sale"]

        def pay(dialog):
            assert dialog.pending_qr() and dialog.pending.id == self.ids["qr"]
            wait(root, lambda: dialog.pending is None, "El QR no se aprobó")
            assert dialog.attempts[0].reference == "SIM-QR-" + UUID(self.ids["qr"]).hex, dialog.error.get()
            dialog.received.set("200")
            dialog.confirm_button.invoke()
            wait(root, lambda: not dialog.winfo_exists() or not dialog.verifying)
            assert dialog.result and dialog.result.operation_id == self.ids["qr_sale"]

        modal(cart, CheckoutDialog, cart.checkout_button.invoke, pay)
        wait(root, lambda: queue_record(app.arca, self.ids["qr_sale"])[0] == "confirmed", seconds=30)
        created = {body["request_id"] for method, path, _, body in self.links["Kirchner"].events
                   if method == "POST" and path == QR_PATH}
        assert created == {self.ids["qr"]}, created
        print("QR: $200 efectivo y $300 QR; respuesta perdida, cierre y reapertura con la misma orden.", flush=True)

    def qr_cancel(self, root, app):
        cart = self.cart(app)
        self.quick(cart, "400")
        self.ids["qr_canceled_sale"] = str(UUID(cart.cart.order.id))

        def pay(dialog):
            self.start_qr(root, dialog, "")
            wait(root, lambda: dialog.pending.qr_state == "waiting" and not dialog.qr.running, "No llegó el QR")
            dialog.cancel_qr_button.invoke()
            wait(root, lambda: dialog.pending is None, "El QR no se canceló")
            assert not dialog.attempts and "QR cancelado" in dialog.error.get()
            dialog.received.set("400")
            dialog.confirm_button.invoke()
            wait(root, lambda: not dialog.winfo_exists() or not dialog.verifying)
            assert dialog.result and dialog.result.operation_id == self.ids["qr_canceled_sale"]

        modal(cart, CheckoutDialog, cart.checkout_button.invoke, pay)
        wait(root, lambda: queue_record(app.arca, self.ids["qr_canceled_sale"])[0] == "confirmed", seconds=30)
        print("QR: cancelado en Mercado Pago y cobrado en efectivo.", flush=True)

    def check_server(self):
        counts = backend("arca", """
import json
from sqlalchemy import func, select
from app.core.database import SessionLocal
from app.models.billing import BillingRequest, SimulatedVoucher
from app.models.invoice import Invoice
from app.models.mostral_pos import PosCashClosure, PosCashShift, PosCreditPayment, PosSale, PosSaleCorrection
from app.models.payment import Payment
with SessionLocal() as db:
    tables = [PosSale, PosCreditPayment, PosSaleCorrection, PosCashClosure, PosCashShift,
              Payment, BillingRequest, SimulatedVoucher, Invoice]
    print(json.dumps([db.scalar(select(func.count()).select_from(table)) for table in tables]))
""")
        assert counts == [4, 2, 1, 1, 2, 2, 1, 1, 1], counts
        for name in self.stations:
            client, session = self.client_session(name)
            assert str(session.info.active_cash_shift.shift_id) == self.ids["new_shift"]
            assert FiadosClient(client, session).account(self.account).balance == 50
        print("BASE: venta, abono, ajuste, cierre, turnos, MP, solicitud, CAE y factura = " + str(counts), flush=True)
        print(json.dumps(self.ids, sort_keys=True), flush=True)

    def run_all(self):
        self.run("Cristi", self.open_and_pause, select=False)
        seed_mp()
        self.run("Cristi", self.submit_mixed)
        self.run("Cristi", self.recover_mixed)
        self.run("Kirchner", self.cash_offline)
        self.run("Kirchner", self.recover_cash)
        self.race_credit()
        self.run("Kirchner", self.collect_small)
        self.run("Kirchner", self.recover_small)
        self.run("Cristi", self.invoice_and_return)
        self.run("Cristi", self.prepare_cristi)
        self.run("Kirchner", self.prepare_kirchner)
        self.run("Cristi", self.close)
        self.run("Cristi", self.recover_and_open, select=False)
        self.supplier_payment()
        self.run("Kirchner", self.qr_cut)
        self.run("Kirchner", self.qr_recover)
        self.run("Cristi", self.qr_cancel)
        self.check_server()


def main():
    assert platform.node().lower() == "techpaez"
    catalog_ids, identities = seed()
    with TemporaryDirectory(prefix="most-26-") as work:
        directory = Path(work)
        cert, tls, fingerprint = make_tls(directory)
        with (
            proxy(tls, ARCA_PORT) as left,
            proxy(tls, ARCA_PORT) as right,
            proxy(tls, DYS_PORT, dys=True) as dys,
            patch.multiple(sync, HOST="127.0.0.1", PORT=dys.server_port, CA_SHA256=fingerprint,
                           read_bearer=lambda: READ_TOKEN),
            patch("tkinter.messagebox.askyesno", return_value=True),
        ):
            print(f"{platform.node()} · Windows {platform.release()} · Python {platform.python_version()} · SQLite {sqlite3.sqlite_version}")
            Circuit(directory, cert, {"Cristi": left, "Kirchner": right}, catalog_ids, identities).run_all()


if __name__ == "__main__":
    main()
