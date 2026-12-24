"""Historial, correcciones y vista previa del detalle comercial."""

import sqlite3
import threading
import tkinter as tk
import webbrowser
from datetime import datetime, timezone
from decimal import Decimal
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from mostrador.connection_ui import CONNECTED
from mostrador.window_placement import CenteredDialog, center_window
from mostrador.arca import ArcaError, ArcaProblem, _timestamp
from mostrador.cart import CartError, money
from mostrador.correction_dialog import CorrectionDialog
from mostrador.sale_billing import sale_id
from mostrador.sale_history import (
    HISTORY_PAGE, VOID_SALE, CorrectionStore, HistoryClient, HistoryStore, business_date, sale_detail, whatsapp_url,
)
from mostrador.sale_sync import NETWORK_DOWN
from mostrador.thermal_ticket import CONFIG_NAME, TicketError, TicketPrinter, load_config, preview

SALE_LABELS = {"confirmed": "Confirmada", "pending": "Pendiente de envío", "review": "Para revisar"}


def write_text(widget, value):
    widget.configure(state="normal")
    widget.delete("1.0", "end")
    widget.insert("1.0", value)
    widget.configure(state="disabled")


class ShareDialog(CenteredDialog):
    def __init__(self, parent, detail):
        self.detail = detail
        self.phone = tk.StringVar(parent)
        self.notice = tk.StringVar(parent)
        super().__init__(parent, "Detalle comercial")

    def body(self, parent):
        preview = ScrolledText(parent, width=64, height=12, wrap="word")
        preview.pack(fill="both", expand=True)
        write_text(preview, self.detail)
        ttk.Label(parent, text="Teléfono internacional (opcional)").pack(anchor="w", pady=(8, 2))
        entry = ttk.Entry(parent, textvariable=self.phone, width=24)
        entry.pack(anchor="w")
        ttk.Label(parent, textvariable=self.notice, wraplength=530).pack(anchor="w", pady=(4, 0))
        return entry

    def buttonbox(self):
        row = ttk.Frame(self, padding=4)
        row.pack()
        ttk.Button(row, text="Copiar", command=self.copy).pack(side="left", padx=4)
        ttk.Button(row, text="Abrir WhatsApp", command=self.open_whatsapp).pack(side="left", padx=4)
        ttk.Button(row, text="Cerrar", command=self.cancel).pack(side="left", padx=4)
        self.bind("<Escape>", self.cancel)

    def copy(self):
        self.clipboard_clear()
        self.clipboard_append(self.detail)
        self.notice.set("Detalle copiado.")

    def open_whatsapp(self):
        try:
            url = whatsapp_url(self.detail, self.phone.get())
            if not webbrowser.open(url, new=2):
                raise CartError("No se pudo abrir WhatsApp. Podés copiar el detalle.")
        except (CartError, OSError, webbrowser.Error) as error:
            self.notice.set(str(error))
        else:
            self.notice.set("WhatsApp abierto. Revisá el destinatario y el mensaje antes de enviarlo.")


class TicketDialog(tk.Toplevel):
    """Vista previa e impresión por pedido. Un error de impresión no cambia la venta."""

    def __init__(self, parent, drafts, sale):
        super().__init__(parent)
        self.withdraw()
        self.title("Ticket")
        self.transient(parent)
        self.protocol("WM_DELETE_WINDOW", self.destroy)
        self.sale = sale
        self.notice = tk.StringVar(self)
        self._poll = None
        self.printer = None
        try:
            config = load_config(drafts.path.with_name(CONFIG_NAME))
        except TicketError as error:
            config, problem = None, str(error)
        else:
            problem = f"Este puesto no tiene impresora de tickets ({CONFIG_NAME}). La venta ya está guardada."
        if config is not None:
            self.printer = TicketPrinter(drafts, config)
            problem = ""
        self.notice.set(problem)
        body = ttk.Frame(self, padding=8)
        body.pack(fill="both", expand=True)
        self.preview = ScrolledText(body, width=50, height=22, wrap="none", font=("Consolas", 10))
        self.preview.pack(fill="both", expand=True)
        if self.printer is not None:
            write_text(self.preview, self.printer.preview(self.sale))
        ttk.Label(body, textvariable=self.notice, wraplength=420).pack(anchor="w", pady=(6, 0))
        row = ttk.Frame(self, padding=4)
        row.pack()
        self.print_button = ttk.Button(row, text="Imprimir", command=self.send)
        self.print_button.pack(side="left", padx=4)
        ttk.Button(row, text="Cerrar", command=self.destroy).pack(side="left", padx=4)
        self.print_button.state(["!disabled" if self.printer else "disabled"])
        self.bind("<Escape>", lambda _: self.destroy())
        center_window(self)
        self.deiconify()

    def destroy(self):
        if self._poll is not None:
            self.after_cancel(self._poll)
            self._poll = None
        super().destroy()

    def send(self):
        if self.printer is None or self.print_button.instate(["disabled"]):
            return
        self.print_button.state(["disabled"])
        self.notice.set("Imprimiendo…")
        outcome = {}

        def work():
            try:
                outcome["copy"] = self.printer.print(self.sale)
            except TicketError as error:
                outcome["error"] = str(error)
            except Exception:  # noqa: BLE001 - la venta ya está guardada; sólo se informa.
                outcome["error"] = "No se pudo imprimir el ticket. La venta ya está guardada."

        def check():
            self._poll = None
            if worker.is_alive():
                self._poll = self.after(150, check)
                return
            self.print_button.state(["!disabled"])
            if "error" in outcome:
                self.notice.set(outcome["error"] + " Podés reintentar o seguir cobrando.")
            else:
                copy = outcome["copy"]
                self.notice.set("Ticket enviado." if copy == 1 else f"Reimpresión {copy - 1} enviada.")
                write_text(self.preview, preview(self.sale, self.printer.config, copy_number=copy + 1))

        worker = threading.Thread(target=work, daemon=True)
        worker.start()
        self._poll = self.after(150, check)


class HistoryWindow(tk.Toplevel):
    def __init__(self, panel):
        super().__init__(panel)
        self.withdraw()
        self.panel = panel
        self.title("Historial de ventas")
        self.transient(panel.winfo_toplevel())
        self.protocol("WM_DELETE_WINDOW", self.withdraw)
        self.bind("<Escape>", lambda _: self.withdraw())
        self.scope = None
        self.snapshot = self.options = self.pending = None
        self.ticket_window = None
        self.adjustments, self.cursor = [], None
        self.page, self.more_rows = 0, False
        self.rows = {}
        self.filters = ()
        self.query = {key: tk.StringVar(self) for key in ("identifier", "day", "station", "operator")}
        self.notice = tk.StringVar(self)
        self.pending_status = tk.StringVar(self)
        frame = ttk.Frame(self, padding=12)
        frame.pack(fill="both", expand=True)

        filters = ttk.Frame(frame)
        filters.pack(fill="x", pady=(0, 6))
        for index, (key, label, width) in enumerate((
            ("identifier", "ID de venta", 40), ("day", "Fecha", 13),
            ("station", "ID de puesto", 15), ("operator", "ID de operador", 15),
        )):
            ttk.Label(filters, text=label).grid(row=0, column=index, sticky="w", padx=(0, 4))
            entry = ttk.Entry(filters, textvariable=self.query[key], width=width)
            entry.grid(row=1, column=index, sticky="ew", padx=(0, 4))
            entry.bind("<Return>", lambda _: self.search())
        self.search_button = ttk.Button(filters, text="Buscar en este perfil", command=self.search)
        self.search_button.grid(row=1, column=4, sticky="ew")
        self.sales = ttk.Treeview(frame, columns=("id", "date", "station", "operator", "total", "state"),
                                  show="headings", height=5)
        for key, caption, width in (("id", "Venta", 255), ("date", "Fecha", 88), ("station", "Puesto", 75),
                                     ("operator", "Operador", 83), ("total", "Total", 95), ("state", "Envío", 110)):
            self.sales.heading(key, text=caption)
            self.sales.column(key, width=width, minwidth=50)
        self.sales.pack(fill="x", pady=(0, 6))
        self.sales.bind("<Double-1>", lambda _: self.open_selection())
        self.sales.bind("<<TreeviewSelect>>", lambda _: self.buttons())
        display = ttk.Frame(frame)
        display.pack(fill="x")
        self.previous_button = ttk.Button(display, text="Anterior", command=lambda: self.search(self.page - 1))
        self.more_button = ttk.Button(display, text="Siguiente", command=lambda: self.search(self.page + 1))
        self.detail_button = ttk.Button(display, text="Ver seleccionada", command=self.open_selection)
        self.remote_button = ttk.Button(display, text="Consultar ID en ARCA", command=self.open_identifier)
        self.resend_button = ttk.Button(display, text="Volver a enviar", command=self.resend)
        for button in (self.previous_button, self.more_button, self.detail_button, self.remote_button, self.resend_button):
            button.pack(side="left", padx=(0, 5))
        self.text = ScrolledText(frame, height=13, width=85, wrap="word", state="disabled")
        self.text.pack(fill="both", expand=True, pady=6)
        controls = ttk.Frame(frame)
        controls.pack(fill="x")
        self.share_button = ttk.Button(controls, text="Detalle para WhatsApp…", command=self.share)
        self.ticket_button = ttk.Button(controls, text="Ticket…", command=self.ticket)
        self.return_button = ttk.Button(controls, text="Devolver…", command=lambda: self.correct("return"))
        self.void_button = ttk.Button(controls, text="Anular…", command=lambda: self.correct("void"))
        self.more_corrections = ttk.Button(controls, text="Más ajustes", command=self.load_more)
        for button in (self.share_button, self.ticket_button, self.return_button, self.void_button,
                       self.more_corrections):
            button.pack(side="left", padx=(0, 5))
        saved = ttk.Frame(frame)
        saved.pack(fill="x", pady=(7, 0))
        self.recover_button = ttk.Button(saved, text="Recuperar ajuste…", command=self.recover)
        self.discard_button = ttk.Button(saved, text="Descartar rechazo…", command=self.discard)
        self.discard_button.pack(side="right")
        self.recover_button.pack(side="right", padx=(0, 5))
        ttk.Label(saved, textvariable=self.pending_status, wraplength=445).pack(side="left")
        ttk.Label(frame, textvariable=self.notice, wraplength=680).pack(anchor="w", pady=(5, 0))
        self.query["identifier"].trace_add("write", lambda *_: self.buttons())
        self.render()

    @property
    def session(self):
        session = self.panel.session
        if (session and session.info.permissions & {"sell", VOID_SALE} and not self.panel.logout_pending
                and session.info.expires_at > datetime.now(timezone.utc)):
            return session
        return None

    @property
    def store(self):
        return CorrectionStore(self.panel.outbox.drafts)

    def show(self):
        previous = self.scope
        center_window(self)
        self.deiconify()
        self.lift()
        self.render()
        if previous is not None and previous == self.scope:
            self.search(self.page)

    def render(self):
        panel, session = self.panel, self.session
        scope = (panel.client.station.origin, session.info.station_id, session.info.operator_id,
                 session.token, VOID_SALE in session.info.permissions) if (
            session and panel.client and panel.outbox) else None
        if scope != self.scope:
            if self.ticket_window is not None and self.ticket_window.winfo_exists():
                self.ticket_window.destroy()
            self.ticket_window = None
            self.scope = scope
            self.snapshot = self.options = None
            self.adjustments, self.cursor, self.page, self.more_rows = [], None, 0, False
            self.filters = ()
            self.notice.set("")
            for field in self.query.values():
                field.set("")
            self.clear_rows()
            self.show_detail()
            if scope:
                self.search()
        pending = None
        hint = ""
        if scope:
            try:
                pending = self.store.pending(session.info.station_id)
                if pending:
                    if pending.origin == scope[0] and pending.command["operator_id"] == str(scope[2]):
                        hint = f"Ajuste {pending.id} · {pending.rejection or 'Resultado pendiente'}"
                    else:
                        hint = "Hay un ajuste pendiente del operador y servidor originales."
            except sqlite3.Error:
                hint = "No se pudo consultar la cola de ajustes."
        else:
            hint = "Ingresá un operador de ARCA con permiso de venta o corrección."
        self.pending = pending
        self.pending_status.set(hint)
        self.buttons()

    def clear_rows(self):
        self.rows = {}
        self.sales.delete(*self.sales.get_children())

    def search(self, page=0):
        if self.scope is None:
            return
        values = {key: field.get().strip() for key, field in self.query.items()}
        try:
            values["day"] = business_date(values["day"])
            filters = tuple(values.values())
            if filters != self.filters:
                self.filters, page = filters, 0
            records = HistoryStore(self.panel.outbox.drafts).search(self.session.info, **values, page=page)
        except (sqlite3.Error, CartError) as error:
            self.notice.set(str(error) if isinstance(error, CartError) else "No se pudo consultar el historial local.")
            return
        self.notice.set("" if records else "Sin ventas locales para esos filtros. Para recuperar otra venta, consultá su ID en ARCA.")
        self.clear_rows()
        self.page, self.more_rows = page, len(records) > HISTORY_PAGE
        for row in records[:HISTORY_PAGE]:
            identifier, day, station, operator, total, state = row
            self.rows[identifier] = row
            self.sales.insert("", "end", iid=identifier, values=(identifier, day, station[:8], operator[:8],
                              money(Decimal(total)), SALE_LABELS.get(state, state)))
        self.buttons()

    def resend(self):
        selected = self.sales.selection()
        if not selected or not self.session:
            return
        try:
            queued = self.panel.outbox.resend(self.session.info, selected[0])
        except sqlite3.Error:
            self.notice.set("No se pudo actualizar la cola de ventas.")
            return
        self.search(self.page)
        self.panel.refresh_sales_status()
        self.notice.set("Venta pendiente de envío." if queued else
                        "Solo podés reenviar tus ventas de este puesto en revisión por conciliación o acreditación.")

    def buttons(self):
        current = self.session
        ready = self.scope is not None and current is not None and self.panel.job is None and not self.panel.editing
        online = self.panel.online_session if ready else None
        pending = self.pending
        owned = (ready and pending is not None and pending.origin == self.scope[0]
                 and pending.command["operator_id"] == str(current.info.operator_id))
        can_correct = (online and VOID_SALE in online.info.permissions and online.info.active_cash_shift
                       and self.options and self.options.lines and not pending)
        selected = self.sales.selection()
        states = (
            (self.resend_button, ready and "sell" in current.info.permissions and selected
             and self.rows.get(selected[0], (None,))[-1] == "review"),
            (self.search_button, ready), (self.previous_button, ready and self.page > 0),
            (self.more_button, ready and self.more_rows), (self.detail_button, ready and self.sales.selection()),
            (self.remote_button, ready and self.query["identifier"].get().strip()),
            (self.share_button, ready and self.snapshot), (self.ticket_button, ready and self.snapshot),
            (self.return_button, can_correct),
            (self.void_button, can_correct and self.options.can_void), (self.more_corrections, ready and self.cursor),
            (self.recover_button, owned and VOID_SALE in current.info.permissions),
            (self.discard_button, owned and pending.rejection),
        )
        for button, enabled in states:
            button.state(["!disabled" if enabled else "disabled"])

    def show_detail(self):
        text = sale_detail(self.snapshot) if self.snapshot else ""
        if self.adjustments:
            text += "\n\nAjustes confirmados"
            for item in self.adjustments:
                correction = item["correction"]
                label = "Anulación" if correction["kind"] == "void" else "Devolución"
                stamp = _timestamp(item["received_at"]).astimezone()
                text += (f"\n{stamp:%d/%m/%Y %H:%M} · {label} · {money(Decimal(item['total']))}"
                         f" · {correction['reason']}\nAjuste {correction['operation_id']}")
                if item.get("fiscal_review_required"):
                    text += " · Revisión fiscal pendiente"
        write_text(self.text, text)
        self.buttons()

    def open_selection(self):
        if not self.detail_button.instate(["disabled"]):
            self.lookup(self.sales.selection()[0])

    def open_identifier(self):
        if not self.remote_button.instate(["disabled"]):
            try:
                identifier = sale_id(self.query["identifier"].get())
            except CartError as error:
                self.notice.set(str(error))
                return
            self.lookup(identifier, force=True)

    def lookup(self, identifier, *, force=False, done=""):
        if self.scope is None or self.session is None:
            return
        self.snapshot = self.options = None
        self.adjustments, self.cursor = [], None
        try:
            self.snapshot = HistoryStore(self.panel.outbox.drafts).snapshot(self.session.info, identifier)
        except (KeyError, ValueError, TypeError, sqlite3.Error):
            self.notice.set("No se pudo leer el detalle de la copia local.")
        self.show_detail()
        if not force and self.snapshot and not self.panel.online_session:
            self.notice.set("Detalle local guardado. Consultá ARCA para ver correcciones y saldos.")
            return

        def read(api):
            return api.read(identifier), api.history(identifier)

        def display(result):
            self.options, (self.adjustments, self.cursor) = result
            self.snapshot = self.options.sale
            self.notice.set(done)
            self.show_detail()

        self.run(read, display, "Consultando venta en ARCA…")

    def load_more(self):
        cursor = self.cursor
        identifier = self.snapshot["operation_id"]

        def display(page):
            items, self.cursor = page
            self.adjustments.extend(items)
            self.notice.set("")
            self.show_detail()

        self.run(lambda api: api.history(identifier, cursor), display, "Consultando más ajustes…")

    def share(self):
        if self.snapshot is None:
            return
        self.panel.editing = True
        try:
            ShareDialog(self, sale_detail(self.snapshot))
        finally:
            self.panel.editing = False
            self.buttons()

    def ticket(self):
        if self.snapshot is None:
            return
        if self.ticket_window is not None and self.ticket_window.winfo_exists():
            if self.ticket_window.sale["operation_id"] == self.snapshot["operation_id"]:
                self.ticket_window.lift()
                return
            self.ticket_window.destroy()
        self.ticket_window = TicketDialog(self, self.panel.outbox.drafts, self.snapshot)

    def correct(self, kind):
        button = self.void_button if kind == "void" else self.return_button
        if button.instate(["disabled"]):
            return
        shift = str(self.session.info.active_cash_shift.shift_id)
        self.panel.editing = True
        try:
            fields = CorrectionDialog(self, self.options, shift, kind).result
        finally:
            self.panel.editing = False
        if fields is None:
            self.buttons()
            return
        identifier = self.options.sale["operation_id"]
        store = self.store

        def submit(api):
            if VOID_SALE not in api.session.info.permissions:
                raise CartError("Se requiere permiso para corregir ventas.")
            operation = store.stage(api.transport.station.origin, api.session.info, shift, identifier, fields)
            return api.deliver(store, operation)

        self.run(submit, lambda receipt: self.confirmed(identifier, receipt), "Registrando ajuste en ARCA…")

    def recover(self):
        if self.recover_button.instate(["disabled"]):
            return
        operation, store = self.pending, self.store
        self.panel.editing = True
        try:
            consent = messagebox.askyesno("Recuperar ajuste",
                                          "¿Consultar el recibo y reenviar este ajuste si ARCA aún no lo registró?",
                                          default=messagebox.NO, parent=self)
        finally:
            self.panel.editing = False
        if consent:
            self.run(lambda api: api.deliver(store, operation, recover=True),
                     lambda receipt: self.confirmed(operation.command["sale_id"], receipt),
                     "Recuperando el ajuste guardado…")

    def discard(self):
        if self.discard_button.instate(["disabled"]):
            return
        operation = self.pending
        self.panel.editing = True
        try:
            consent = messagebox.askyesno("Descartar ajuste rechazado", "¿Retirar el ajuste rechazado de la cola local?",
                                          default=messagebox.NO, parent=self)
        finally:
            self.panel.editing = False
        if consent:
            try:
                self.store.update(operation, remove=True)
                self.notice.set("Ajuste rechazado retirado de la cola local.")
            except (CartError, sqlite3.Error):
                self.notice.set("No se pudo retirar el ajuste. Actualizá la consulta.")
            self.render()

    def confirmed(self, identifier, receipt):
        self.lookup(identifier, force=True, done=f"Ajuste confirmado en ARCA · {receipt}")

    def run(self, task, accept, message):
        panel, session = self.panel, self.session
        if session is None or panel.client is None or panel.job is not None:
            return
        transport = panel.client
        self.notice.set(message)

        def operation():
            updated = None
            try:
                updated = transport.refresh(session)
                return updated, task(HistoryClient(transport, updated)), None
            except (ArcaError, CartError, sqlite3.Error) as error:
                return updated, None, error

        def finished(result):
            updated, value, error = result
            if updated is not None:
                panel.accept_session(updated)
                panel.connection = CONNECTED
            if error is None:
                accept(value)
            elif isinstance(error, ArcaError):
                if error.problem in NETWORK_DOWN or error.problem in (ArcaProblem.AUTH, ArcaProblem.CERTIFICATE):
                    panel.connection_lost(error.problem)
                self.notice.set(error.detail or error.problem.value)
            elif isinstance(error, CartError):
                self.notice.set(str(error))
            else:
                self.notice.set("No se pudo leer o actualizar la base operativa.")

        panel.start(operation, finished, update_connection=False)
