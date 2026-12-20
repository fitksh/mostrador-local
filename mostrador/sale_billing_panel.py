"""Estado de pagos de una venta y seguimiento de su factura."""

import os
import sqlite3
import tkinter as tk
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from tempfile import NamedTemporaryFile
from tkinter import filedialog, messagebox, ttk

from mostrador.connection_ui import CONNECTED
from mostrador.window_placement import center_window
from mostrador.arca import ArcaError, ArcaProblem
from mostrador.cart import CartError, money
from mostrador.sale_billing import ACTIONS, BILL_SALE, INVOICE_STATES, PAYMENT_STATES, BillingClient, BillingStore, sale_id
from mostrador.sale_sync import NETWORK_DOWN

ACTIONS_TEXT = {
    "request": ("Solicitar factura…", "¿Solicitar una Factura C por el total de esta venta?"),
    "recover": ("Consultar resultado fiscal…", "¿Pedir a ARCA que consulte el resultado fiscal de esta solicitud?"),
    "retry": ("Reintentar solicitud…", "¿Reintentar esta misma solicitud de factura? Revisá el estado y el motivo antes de continuar."),
}


class BillingWindow(tk.Toplevel):
    def __init__(self, panel):
        super().__init__(panel)
        self.withdraw()
        self.panel = panel
        self.title("Pagos y facturas de ventas")
        self.transient(panel.winfo_toplevel())
        self.protocol("WM_DELETE_WINDOW", self.withdraw)
        self.bind("<Escape>", lambda _: self.withdraw())
        self.scope = None
        self.entries = {}
        self.current = None
        self.payments = None
        self.reference = tk.StringVar(self)
        self.status = tk.StringVar(self)
        self.payment_status = tk.StringVar(self)
        self.notice = tk.StringVar(self)

        frame = ttk.Frame(self, padding=14)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text="Ventas recientes y solicitudes de este operador").pack(anchor="w")
        rows = ttk.Frame(frame)
        rows.pack(fill="both", expand=True, pady=(4, 8))
        self.sales = ttk.Treeview(rows, columns=("reference", "total", "state"), show="headings", height=6)
        for name, label, width in (("reference", "Venta", 265), ("total", "Total", 90), ("state", "Facturación", 225)):
            self.sales.heading(name, text=label)
            self.sales.column(name, width=width)
        scroll = ttk.Scrollbar(rows, orient="vertical", command=self.sales.yview)
        self.sales.configure(yscrollcommand=scroll.set)
        self.sales.pack(side="left", fill="both", expand=True)
        scroll.pack(side="right", fill="y")
        self.sales.bind("<<TreeviewSelect>>", self.choose)

        fields = ttk.Frame(frame)
        fields.pack(fill="x", pady=(0, 8))
        ttk.Label(fields, text="ID de venta").pack(side="left")
        self.entry = ttk.Entry(fields, textvariable=self.reference, width=40)
        self.entry.pack(side="left", padx=6)
        self.consult_button = ttk.Button(fields, text="Consultar ARCA", command=self.consult)
        self.consult_button.pack(side="left")
        self.entry.bind("<Return>", lambda _: self.consult())

        for variable in (self.status, self.payment_status, self.notice):
            ttk.Label(frame, textvariable=variable, justify="left", wraplength=590).pack(anchor="w", pady=(0, 6))
        controls = ttk.Frame(frame)
        controls.pack(fill="x")
        self.buttons = {}
        for action, (label, _) in ACTIONS_TEXT.items():
            button = self.buttons[action] = ttk.Button(controls, text=label, command=lambda key=action: self.mutate(key))
            button.pack(side="left", padx=(0, 6))
        self.pdf_button = ttk.Button(controls, text="Guardar PDF…", command=self.download)
        self.pdf_button.pack(side="left")
        self.reference.trace_add("write", self.show_detail)
        self.render()

    @property
    def session(self):
        session = self.panel.session
        if (session and "sell" in session.info.permissions and not self.panel.logout_pending
                and session.info.expires_at > datetime.now(timezone.utc)):
            return session
        return None

    def show(self):
        center_window(self)
        self.deiconify()
        self.lift()
        self.render()

    def render(self):
        panel, session = self.panel, self.session
        scope = (panel.client.station.origin, session.info.station_id, session.info.operator_id, session.token) if (
            session and panel.client and panel.outbox) else None
        scope_changed = scope != self.scope
        if scope_changed:
            self.scope = scope
            self.current, self.payments = None, None
            self.reference.set("")
            self.notice.set("")
        entries = {}
        if scope:
            try:
                entries = BillingStore(panel.outbox.drafts, scope[0], session.info).entries()
            except sqlite3.Error:
                self.notice.set("No se pudo consultar la base operativa de Mostral.")
        if entries != self.entries:
            self.entries = entries
            removed = [identifier for identifier in self.sales.get_children() if identifier not in entries]
            self.sales.delete(*removed)
            for position, entry in enumerate(entries.values()):
                label = INVOICE_STATES[entry.state] if entry.state else "Consultar en ARCA"
                total = money(Decimal(entry.total)) if entry.total is not None else ""
                values = (entry.sale_id, total, label)
                if self.sales.exists(entry.sale_id):
                    self.sales.item(entry.sale_id, values=values)
                    self.sales.move(entry.sale_id, "", position)
                else:
                    self.sales.insert("", position, iid=entry.sale_id, values=values)
            if not self.reference.get() and entries:
                self.reference.set(next(iter(entries)))
        self.show_detail()

    def choose(self, _event):
        selection = self.sales.selection()
        if selection:
            self.reference.set(selection[0])

    def show_detail(self, *_):
        identifier = self.reference.get().strip().lower()
        invoice = self.current[1] if self.current and self.current[0] == identifier else None
        tracked = self.entries.get(identifier)
        if self.scope is None:
            detail = "Ingresá un operador con permiso de venta en ARCA."
        elif invoice is not None:
            detail = f"{INVOICE_STATES[invoice.state]} · Total {money(invoice.total)}"
            if invoice.request_id:
                detail += f"\nSolicitud {invoice.request_id}"
            if invoice.document_available:
                detail += "\nComprobante PDF disponible."
            if invoice.message:
                detail += f"\n{invoice.message}"
        elif tracked and tracked.state:
            detail = f"Último estado guardado · {INVOICE_STATES[tracked.state]}"
            if tracked.request_id:
                detail += f"\nSolicitud {tracked.request_id}"
            detail += "\nConsultá ARCA para actualizarlo."
        else:
            detail = "Elegí una venta reciente o ingresá su ID." if not identifier else "Consultá ARCA para ver su estado."
        self.status.set(detail)

        if self.payments is not None and self.payments[0] == identifier:
            rows = self.payments[1]
            text = "\n".join(f"MP {item.reference} · {money(item.amount)} · {PAYMENT_STATES[item.state]}"
                             for item in rows) or "La venta no tiene cobros de Mercado Pago."
            if self.panel.online_session is None:
                text = f"Última consulta de pagos\n{text}"
        else:
            text = ""
        self.payment_status.set(text)
        ready = self.scope is not None and self.panel.job is None and not self.panel.editing
        self.consult_button.state(["!disabled" if ready and identifier else "disabled"])
        self.entry.state(["!disabled" if ready else "disabled"])
        online = ready and self.panel.online_session is not None
        can_bill = online and BILL_SALE in self.session.info.permissions
        for key, button in self.buttons.items():
            button.state(["!disabled" if can_bill and invoice and invoice.state in ACTIONS[key] else "disabled"])
        self.pdf_button.state(["!disabled" if online and invoice and invoice.document_available else "disabled"])

    def consult(self):
        if self.consult_button.instate(["disabled"]):
            return
        self.payments = None

        def task(api, store):
            invoice = api.invoice()
            store.record(api.identifier, invoice.state, invoice.request_id)
            try:
                return invoice, api.payments(), ""
            except ArcaError as error:
                return invoice, None, f"No se pudieron consultar los pagos. {error.problem.value}"

        self.start(task, "Consultando venta en ARCA…")

    def mutate(self, action):
        if self.buttons[action].instate(["disabled"]):
            return
        label, caption = ACTIONS_TEXT[action]
        self.panel.editing = True
        try:
            confirmed = messagebox.askyesno(label.rstrip("…"), caption, parent=self, default=messagebox.NO)
        finally:
            self.panel.editing = False
        if not confirmed:
            self.show_detail()
            return

        def task(api, store):
            if BILL_SALE not in api.session.info.permissions:
                raise ArcaError(ArcaProblem.FORBIDDEN)
            current = api.invoice()
            store.record(api.identifier, current.state, current.request_id)
            if current.state not in ACTIONS[action]:
                return current, None, "ARCA actualizó la solicitud. Revisá su estado."
            store.record(api.identifier, "unconfirmed", current.request_id)
            updated = api.invoice(action)
            if current.request_id and current.request_id != updated.request_id:
                raise ArcaError(ArcaProblem.RESPONSE)
            store.record(api.identifier, updated.state, updated.request_id)
            return updated, None, ""

        self.start(task, "Consultando y actualizando la solicitud…")

    def download(self):
        if self.pdf_button.instate(["disabled"]):
            return
        self.panel.editing = True
        try:
            target = filedialog.asksaveasfilename(parent=self, title="Guardar comprobante de ARCA",
                                                  initialfile=f"Factura-{self.reference.get().strip()}.pdf",
                                                  defaultextension=".pdf", filetypes=[("PDF", "*.pdf")])
        finally:
            self.panel.editing = False
        if not target:
            self.show_detail()
            return

        def task(api, _store):
            saved = Path(target)
            data = api.pdf()
            with NamedTemporaryFile(dir=saved.parent, delete_on_close=False) as file:
                file.write(data)
                file.flush()
                file.close()
                os.replace(file.name, saved)
            return None, None, f"Comprobante guardado en {saved.name}."

        self.start(task, "Descargando el comprobante…", retain=True)

    def start(self, task, message, *, retain=False):
        panel, session = self.panel, self.session
        if session is None or self.scope is None or panel.job is not None:
            return
        try:
            identifier = sale_id(self.reference.get())
        except CartError as error:
            self.notice.set(str(error))
            return
        transport = panel.client
        store = BillingStore(panel.outbox.drafts, transport.station.origin, session.info)
        if not retain:
            self.current = None
        self.notice.set(message)

        def run():
            try:
                store.remember(identifier)
                verified = transport.refresh(session)
                return verified, *task(BillingClient(transport, verified, identifier), store), None
            except ArcaError as error:
                notice = {
                    (404, "not_found"): "ARCA no encontró esa venta o solicitud para este puesto y operador.",
                    (409, "billing_conflict"): "ARCA informó un conflicto de facturación. Revisá la solicitud antes de continuar.",
                }.get((error.status, error.code), error.problem.value)
                return None, None, None, notice, error.problem
            except sqlite3.Error:
                return None, None, None, "No se pudo guardar el seguimiento de esta venta.", None
            except OSError:
                return None, None, None, "No se pudo guardar el PDF en la ubicación elegida.", None

        def finished(result):
            verified, invoice, payments, notice, problem = result
            if verified is not None:
                panel.accept_session(verified)
                panel.connection = CONNECTED
            if problem in NETWORK_DOWN or problem in (ArcaProblem.AUTH, ArcaProblem.CERTIFICATE, ArcaProblem.SERVICE):
                panel.connection_lost(problem)
            if invoice is not None:
                self.current = (identifier, invoice)
            if payments is not None:
                self.payments = (identifier, payments)
            self.notice.set(notice)

        panel.start(run, finished, update_connection=False)
