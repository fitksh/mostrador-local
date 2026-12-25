"""Pantalla de cobro local del carrito."""

import sqlite3
import tkinter as tk
from time import time
from tkinter import messagebox, ttk

from mostrador import theme
from mostrador.connection_ui import reconnect_button, show_connection
from mostrador.window_placement import CenteredDialog, center_window
from mostrador.amount_input import amount_entry, format_amount
from mostrador.cart import CartError, money
from mostrador.arca import ArcaError
from mostrador.checkout import (
    ELECTRONIC_METHODS, QR_PENDING, ZERO, cash_summary, confirmed_electronic, read_amount, whole_pesos,
)
from mostrador.credit_checkout import SELL_ON_ACCOUNT
from mostrador.fiados import READ_CREDIT
from mostrador.fiados_panel import FiadosWindow, account_caption
from mostrador.qr_checkout import QrRequests


class CheckoutDialog(CenteredDialog):
    def __init__(self, parent, order, store, context, catalog_revision, arca, *, pending=None):
        self.order = order
        self.store = store
        self.context = context
        self.catalog_revision = catalog_revision
        self.arca = arca
        self.credit_pending = pending
        self.account = None
        self.credit_status = None
        self.verifying = False
        self.qr_enabled = False
        self.qr = QrRequests(self, self.receive_qr)
        self.qr_clock = None
        self.qr_message = "Consultando el QR. No vuelvas a cobrar."
        self.attempts = store.attempts(order.id)
        super().__init__(parent, title="Cobrar · Mostral")

    def body(self, parent):
        self.viewport = parent
        self.canvas = tk.Canvas(parent, highlightthickness=0, width=1, height=1)
        self.scrollbar = ttk.Scrollbar(parent, command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.scrollbar.set)
        self.canvas.pack(fill="both", expand=True)
        self.content = parent = ttk.Frame(self.canvas)
        self.slot = self.canvas.create_window(0, 0, anchor="nw", window=parent)
        parent.bind("<Configure>", self.sync_scroll)
        self.canvas.bind("<Configure>", self.sync_scroll)
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.bind(sequence, self.scroll_body)

        self.received = tk.StringVar(self)
        self.electronic_amount = tk.StringVar(self)
        self.reference = tk.StringVar(self)
        self.summary = tk.StringVar(self)
        self.error = tk.StringVar(self)
        self.pending_text = tk.StringVar(self)
        self.credit_amount = tk.StringVar(self)
        self.credit_identity = tk.StringVar(self)
        if self.context and self.context.offline:
            tk.Label(parent, text="Sin conexión a ARCA · Sin pagos electrónicos", background=theme.AMBER_SOFT,
                     foreground=theme.AMBER, font=(theme.FAMILY, 10, "bold"), padx=10, pady=6).pack(
                fill="x", pady=(0, 8))
        header = ttk.Frame(parent)
        header.pack(fill="x")
        ttk.Label(header, text=f"Pedido #{self.order.id[:8].upper()}", style="Muted.TLabel").pack(anchor="w")
        ttk.Label(header, text=money(self.order.total), font=(theme.FAMILY, 30, "bold"),
                  foreground=theme.NAVY).pack(anchor="w")

        ttk.Label(header, wraplength=580, text=(
            "Para efectivo, completá lo que entrega el cliente y Guardar venta. Podés combinar formas de pago."
        )).pack(anchor="w")
        cash = ttk.LabelFrame(parent, text="Paga en efectivo", padding=10)
        cash.pack(fill="x", pady=(10, 6))
        row = ttk.Frame(cash)
        row.pack(fill="x")
        ttk.Label(row, text="El cliente entrega $", font=(theme.FAMILY, 12)).pack(side="left", padx=(0, 6))
        self.cash_entry = ttk.Entry(row, textvariable=self.received, width=14, font=(theme.FAMILY, 16, "bold"))
        self.cash_entry.pack(side="left")
        amount_entry(self.cash_entry, self.received)
        quick = ttk.Frame(cash)
        quick.pack(fill="x", pady=(8, 0))
        for label, amount in self.quick_amounts():
            ttk.Button(quick, text=label, command=lambda value=amount: self.received.set(value)).pack(
                side="left", padx=(0, 6))
        ttk.Label(parent, textvariable=self.summary, justify="left", font=(theme.FAMILY, 12, "bold")).pack(
            anchor="w", pady=(0, 10))

        self.change_label = ttk.Label(parent, font=(theme.FAMILY, 18, "bold"), foreground=theme.GREEN)
        self.change_label.pack(anchor="w")
        self.credit_section = credit = self.section("Anotar en la cuenta (fiado)")
        controls = ttk.Frame(credit)
        controls.pack(fill="x")
        self.choose_customer = ttk.Button(controls, text="Elegir cuenta…", command=self.choose_account)
        self.choose_customer.pack(side="left")
        self.clear_customer = ttk.Button(controls, text="Quitar", command=lambda: self.set_account(None))
        self.clear_customer.pack(side="left", padx=4)
        ttk.Label(controls, text="Monto a cuenta $").pack(side="left", padx=(8, 4))
        self.credit_entry = ttk.Entry(controls, textvariable=self.credit_amount, width=14)
        self.credit_entry.pack(side="left")
        amount_entry(self.credit_entry, self.credit_amount)
        self.recheck = reconnect_button(controls, self.recheck_connection)
        self.recheck.pack(side="right", padx=(6, 0))
        self.connection_status = ttk.Label(credit, wraplength=530)
        self.connection_status.pack(anchor="w")
        ttk.Label(credit, textvariable=self.credit_identity, wraplength=430, justify="left").pack(anchor="w")

        self.electronic_section = electronic = self.section(
            "Paga con transferencia, débito, crédito o Mercado Pago")
        electronic.columnconfigure(0, weight=1)
        self.payments = ttk.Treeview(electronic, columns=("method", "amount", "state"), show="headings", height=4)
        for key, label, width, anchor in (("method", "Medio", 120, "w"), ("amount", "Importe", 150, "e"),
                                          ("state", "Estado", 170, "w")):
            self.payments.heading(key, text=label, anchor=anchor)
            self.payments.column(key, width=width, anchor=anchor)
        self.payments.grid(row=0, column=0, sticky="ew")
        scroll = ttk.Scrollbar(electronic, orient="vertical", command=self.payments.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.payments.configure(yscrollcommand=scroll.set)

        self.new_payment = ttk.Frame(electronic)
        self.new_payment.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.method = ttk.Combobox(self.new_payment, values=list(ELECTRONIC_METHODS.values()), state="readonly", width=16)
        self.method.set("Elegí el medio")
        # Evitá cambiar el medio al desplazar el cuerpo sobre el combo.
        for sequence in ("<MouseWheel>", "<Button-4>", "<Button-5>"):
            self.method.bind(sequence, lambda event: self.scroll_body(event) or "break")
        self.method.bind("<<ComboboxSelected>>", self.select_method)
        self.method.pack(side="left")
        ttk.Label(self.new_payment, text="Monto a cobrar $").pack(side="left", padx=(8, 4))
        electronic_entry = ttk.Entry(self.new_payment, textvariable=self.electronic_amount, width=13)
        electronic_entry.pack(side="left")
        amount_entry(electronic_entry, self.electronic_amount)
        ttk.Button(self.new_payment, text="Monto exacto", command=self.exact_electronic).pack(side="left", padx=4)
        self.register_button = ttk.Button(self.new_payment, text="Iniciar cobro", command=self.register)
        self.register_button.pack(side="left", padx=(6, 0))

        self.optional = ttk.Frame(electronic)
        self.optional.grid(row=2, column=0, sticky="w", pady=(4, 0))
        ttk.Label(self.optional, wraplength=510,
                  text="Referencia (opcional): últimos 4 de la tarjeta, cupón o quien transfiere").pack(anchor="w")
        ttk.Entry(self.optional, textvariable=self.reference, width=35).pack(anchor="w")
        self.mp_help = ttk.Label(electronic, text="Cuando veas el pago acreditado, cargá el número de operación")
        self.mp_help.grid(row=2, column=0, sticky="w", pady=(4, 0))
        self.qr_button = ttk.Button(electronic, style="Success.TButton", command=self.start_qr)
        self.qr_button.grid(row=2, column=0, sticky="w", pady=(4, 0))
        self.qr_button.grid_remove()
        self.pending_payment = ttk.Frame(electronic)
        self.pending_payment.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Label(self.pending_payment, textvariable=self.pending_text, wraplength=442).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 4),
        )
        self.reference_label = ttk.Label(self.pending_payment, text="Referencia")
        self.reference_label.grid(row=1, column=0, sticky="w", padx=(0, 4))
        self.reference_entry = ttk.Entry(self.pending_payment, textvariable=self.reference, width=18)
        self.reference_entry.grid(row=1, column=1, sticky="ew")
        self.credit_button = ttk.Button(self.pending_payment, text="Confirmar acreditación", command=self.credit)
        self.credit_button.grid(row=1, column=2, sticky="w", padx=(6, 0))
        self.discard_button = ttk.Button(self.pending_payment, text="Descartar intento…", command=self.discard)
        self.discard_button.grid(row=2, column=0, columnspan=3, sticky="w", pady=(4, 0))
        self.cancel_qr_button = ttk.Button(self.pending_payment, text="Cancelar QR", command=self.cancel_qr)
        self.cancel_qr_button.grid(row=2, column=0, columnspan=3, sticky="w", pady=(4, 0))
        self.cancel_qr_button.grid_remove()
        ttk.Label(parent, textvariable=self.error, wraplength=445, foreground="#a22323").pack(anchor="w", pady=(6, 0))
        return self.cash_entry

    def buttonbox(self):
        buttons = ttk.Frame(self, padding=(5, 0, 5, 5))
        # Dialog ya empaquetó el contenedor de body. Reservar primero la barra.
        self.viewport.pack_forget()
        buttons.pack(side="bottom", fill="x")
        self.viewport.pack(fill="both", expand=True, padx=5, pady=5)
        ttk.Button(buttons, text="Volver al pedido · Esc", command=self.cancel).pack(side="left")
        self.confirm_button = ttk.Button(buttons, text="Guardar venta", command=self.save,
                                         style="Big.Success.TButton")
        self.confirm_button.pack(side="right")
        self.bind("<Escape>", self.cancel)
        self.bind("<Return>", self.confirm_with_enter)
        self.bind("<KP_Enter>", self.confirm_with_enter)
        self.received.trace_add("write", self.render_summary)
        self.credit_amount.trace_add("write", self.render_summary)
        self.electronic_amount.trace_add("write", self.render_qr_amount)
        # Medir con ambas secciones abiertas antes de ocultar las que están vacías.
        self.update_idletasks()
        self.canvas.configure(width=self.content.winfo_reqwidth() + self.scrollbar.winfo_reqwidth())
        self.render_payments()
        if not (self.account or self.credit_pending):
            self.toggle_section(self.credit_section, initial=True)
        if not self.attempts:
            self.toggle_section(self.electronic_section, initial=True)
        self.update_idletasks()
        self.canvas.configure(height=self.content.winfo_reqheight())
        if self.pending_qr():
            self.reference.set(self.pending.manual_reference or "")
            self.watch_qr()
        elif self.context and not self.context.offline and self.arca.online_session:
            self.qr.start(self.arca.client, self.arca.online_session, "status")

    def section(self, title):
        container = ttk.Frame(self.content)
        container.pack(fill="x", pady=3)
        frame = ttk.Frame(container, padding=8)
        frame.header = ttk.Button(container, text="▾ " + title, command=lambda: self.toggle_section(frame))
        frame.header.pack(fill="x")
        frame.pack(fill="x")
        return frame

    def toggle_section(self, frame, initial=False):
        if frame.winfo_manager():
            frame.pack_forget()
            arrow = "▸"
        else:
            frame.pack(fill="x")
            arrow = "▾"
        frame.header.configure(text=arrow + frame.header.cget("text")[1:])
        if not initial:
            self.update_idletasks()
            self.canvas.configure(height=self.content.winfo_reqheight())
            center_window(self, self.parent)

    def sync_scroll(self, _event):
        height = self.content.winfo_reqheight()
        width = self.canvas.winfo_width()
        self.canvas.itemconfigure(self.slot, width=width)
        self.canvas.configure(scrollregion=(0, 0, width, height))
        if height > self.canvas.winfo_height():
            if not self.scrollbar.winfo_manager():
                self.scrollbar.pack(side="right", fill="y", before=self.canvas)
        else:
            self.scrollbar.pack_forget()
            self.canvas.yview_moveto(0)

    def scroll_body(self, event):
        x, y = self.viewport.winfo_pointerxy()
        x -= self.viewport.winfo_rootx()
        y -= self.viewport.winfo_rooty()
        if (0 <= x < self.viewport.winfo_width() and 0 <= y < self.viewport.winfo_height()
                and self.scrollbar.winfo_manager()):
            self.canvas.yview_scroll(-1 if event.num == 4 or event.delta > 0 else 1, "units")
            return "break"

    def exact_electronic(self):
        try:
            balance = self.order.total - confirmed_electronic(self.attempts) - self.fiado_amount()
            due, _ = cash_summary(balance, self.cash_received())
        except CartError as error:
            self.show_error(error)
            return
        value = str(int(due)) if due == int(due) else f"{due:.2f}".replace(".", ",")
        self.electronic_amount.set(format_amount(value)[0])

    def quick_amounts(self):
        """Exacto y los billetes siguientes que alcanzan el total, para cobrar con un clic."""
        total = self.order.total
        exact = str(int(total)) if total == int(total) else f"{total:.2f}".replace(".", ",")
        options = [("Exacto", exact)]
        for bill in (1000, 2000, 5000, 10000, 20000, 50000):
            value = (total // bill + (1 if total % bill else 0)) * bill
            label = money(value)
            if value > total and all(text != label for text, _ in options):
                options.append((label, str(int(value))))
            if len(options) == 5:
                break
        return options

    def confirm_with_enter(self, _event=None):
        if isinstance(self.focus_get(), (tk.Button, ttk.Button)):
            return
        if "disabled" not in self.confirm_button.state():
            self.save()
        return "break"

    def select_method(self, _event=None):
        self.reference.set("")
        self.render_payments()
        if self.qr_button.winfo_manager():
            self.reveal_qr()

    def reveal_qr(self):
        self.update_idletasks()
        self.canvas.yview_moveto(1)

    def render_payments(self):
        self.payments.delete(*self.payments.get_children())
        self.pending = next((item for item in self.attempts if item.reference is None), None)
        for item in self.attempts:
            state = "Pendiente" if item.reference is None else (
                "Confirmado en el puesto" if item.method == "mercado_pago" else "Cobrado")
            self.payments.insert("", "end", values=(ELECTRONIC_METHODS[item.method], money(item.amount), state))
        index = self.method.current()
        mp = index >= 0 and tuple(ELECTRONIC_METHODS)[index] == "mercado_pago"
        mp_label = "Carga manual" if self.qr_enabled else "Iniciar cobro"
        self.register_button.configure(text=mp_label if mp else "Agregar pago")
        self.optional.grid_remove()
        self.mp_help.grid_remove()
        self.qr_button.grid_remove()
        self.cancel_qr_button.grid_remove()
        if self.pending:
            self.new_payment.grid_remove()
            self.pending_payment.grid()
            if self.pending_qr():
                self.discard_button.grid_remove()
                self.cancel_qr_button.grid()
                self.qr_notice(self.qr_message)
            else:
                self.discard_button.grid()
                self.manual_controls(True)
                self.pending_text.set(self.mp_help.cget("text") if self.pending.method == "mercado_pago"
                                      else "Resolvé el intento anterior o descartalo si no se cobró.")
        else:
            self.pending_payment.grid_remove()
            self.new_payment.grid()
            if mp and self.qr_enabled:
                self.qr_button.grid()
            elif mp:
                self.mp_help.grid()
            elif index >= 0:
                self.optional.grid()
        self.render_summary()

    def pending_qr(self):
        return self.pending is not None and getattr(self.pending, "qr_started_at", None) is not None

    def qr_amount(self):
        balance = self.order.total - confirmed_electronic(self.attempts) - self.fiado_amount()
        due, _ = cash_summary(balance, self.cash_received())
        value = self.electronic_amount.get().strip()
        amount = read_amount(value) if value else due
        if not ZERO < amount <= due:
            raise CartError("El importe del QR debe ser mayor que cero y no superar lo que falta.")
        return amount

    def render_qr_amount(self, *_):
        if not self.qr_enabled or self.pending:
            return
        try:
            amount = self.qr_amount()
        except CartError:
            self.qr_button.configure(text="Cobrar con QR")
            self.qr_button.state(["disabled"])
            return
        text = money(amount)
        if amount != int(amount):
            text = "$" + format_amount(f"{amount:.2f}".replace(".", ","))[0]
        self.qr_button.configure(text=f"Cobrar con QR · {text}")
        self.qr_button.state(["disabled"] if self.verifying or self.credit_pending else ["!disabled"])

    def start_qr(self):
        if not self.qr_enabled or self.pending or self.verifying:
            return
        if self.change_payments(lambda context: self.store.start_qr(self.order, context, self.qr_amount())):
            self.watch_qr("create")

    def watch_qr(self, action="get"):
        self.qr_notice("Confirmando el QR. No vuelvas a cobrar.")
        self.tick_qr()
        self.request_qr(action)
        self.reveal_qr()

    def tick_qr(self):
        self.qr_clock = None
        if self.pending_qr():
            elapsed = max(0, int(time()) - self.pending.qr_started_at)
            self.pending_text.set(f"QR · {elapsed // 60:02d}:{elapsed % 60:02d} · {self.qr_message}")
            self.qr_clock = self.after(1000, self.tick_qr)

    def manual_controls(self, visible):
        for control in (self.reference_label, self.reference_entry, self.credit_button):
            if visible:
                control.grid()
            else:
                control.grid_remove()
        self.credit_button.configure(text="Anotar operación" if self.pending_qr() else "Confirmar acreditación")

    def qr_notice(self, message, *, manual=False):
        changed = message != self.qr_message
        self.qr_message = message
        self.manual_controls(manual)
        if self.qr_clock is not None:
            self.after_cancel(self.qr_clock)
            self.tick_qr()
            if changed:
                self.reveal_qr()

    def cancel_qr(self):
        self.qr_notice("Consultando la cancelación. No vuelvas a cobrar.")
        self.request_qr("cancel")

    def request_qr(self, action="get"):
        if not self.pending_qr() or self.qr.running:
            return
        try:
            context = self.check_context()
            self.store.check_turn([self.pending], context)
            session = self.arca.online_session
            if not session or context.offline:
                raise CartError("Sin conexión con ArcaDyS.")
        except (CartError, sqlite3.Error) as error:
            message = "No se pudo verificar el turno." if isinstance(error, sqlite3.Error) else str(error)
            self.qr_notice(f"{message} QR pendiente. No vuelvas a cobrar.", manual=True)
            self.qr.later(self.request_qr)
            return
        self.cancel_qr_button.state(["disabled"])
        self.qr.start(self.arca.client, session, action, self.pending)

    def reload_qr(self):
        self.attempts = self.store.attempts(self.order.id)
        self.pending = next((item for item in self.attempts if item.reference is None), None)

    def receive_qr(self, action, attempt, result):
        if action == "status":
            if not isinstance(result, ArcaError) and result["enabled"]:
                self.qr_enabled = True
                if not self.pending and self.mp_help.winfo_manager():
                    self.mp_help.grid_remove()
                    self.register_button.configure(text="Carga manual")
                    self.qr_button.grid()
                    self.render_qr_amount()
                    self.reveal_qr()
            return
        if not self.pending_qr() or self.pending.id != attempt.id:
            return
        self.cancel_qr_button.state(["!disabled"])
        try:
            if isinstance(result, ArcaError):
                if (action == "get" and result.status == 404 and self.pending.qr_state is None
                        and not self.pending.manual_reference):
                    # Se pudo cortar antes del POST. Reenviar sólo el intento guardado.
                    self.request_qr("create")
                    return
                if action == "create" and (result.status, result.code) in (
                    (409, "qr_busy"), (503, "qr_unavailable")
                ):
                    self.store.reject_qr_creation(self.order, self.check_context(), attempt.id)
                    message = ("Hay otro QR pendiente en este puesto. Revisá los pedidos pausados."
                               if result.code == "qr_busy" else "El cobro con QR no está disponible.")
                    self.finish_qr(result.detail or message)
                    return
                message = str(result)
                if result.code == "idempotency_conflict":
                    message = "Los datos del QR no coinciden. Pedí ayuda."
                self.qr_notice(f"{message} QR pendiente. No vuelvas a cobrar.", manual=True)
            else:
                self.context = self.check_context()
                state = self.store.apply_qr(self.order, self.context, self.pending, result)
                if state not in QR_PENDING:
                    message = {"canceled": "QR cancelado.", "expired": "El QR venció.",
                               "failed": "No se pudo crear el QR."}.get(state)
                    if state == "failed" and result.get("message"):
                        message = str(result["message"])[:200]
                    self.finish_qr(message)
                    return
                if state != self.pending.qr_state:
                    self.reload_qr()
                message = {
                    "creating": "Confirmando el QR. No vuelvas a cobrar.",
                    "waiting": "Pedile al cliente que escanee el QR del mostrador.",
                    "verifying": "Confirmando el pago. No vuelvas a cobrar.",
                    "review": "El pago requiere revisión. Pedí ayuda y no vuelvas a cobrar.",
                }[state]
                if state == "review" and result.get("reference"):
                    message += f" Operación {result['reference']}."
                if state == "review" and result.get("message"):
                    message += " " + str(result["message"])[:200]
                if state == "waiting" and action == "cancel":
                    message = "El QR sigue activo. Esperá la confirmación antes de cobrar de otra forma."
                self.qr_notice(message, manual=state == "review")
        except (CartError, sqlite3.Error) as error:
            self.show_error(error)
            self.qr_notice("No se pudo confirmar el QR. No vuelvas a cobrar.", manual=True)
        self.qr.later(self.request_qr)

    def finish_qr(self, message):
        self.reload_qr()
        self.after_cancel(self.qr_clock)
        self.qr_clock = None
        self.reference.set("")
        self.error.set("")
        self.render_payments()
        if message:
            self.error.set(message + " Podés reintentar o elegir otro medio.")
        elif self.confirm_button.instate(["!disabled"]):
            self.confirm_button.focus_set()
        if not self.qr_enabled and confirmed_electronic(self.attempts) < self.order.total:
            self.qr.start(self.arca.client, self.arca.online_session, "status")

    def cash_received(self):
        value = self.received.get()
        return read_amount(value) if value.strip() else ZERO

    def render_summary(self, *_):
        self.change_label.configure(text="")
        credited = confirmed_electronic(self.attempts)
        balance = self.order.total - credited
        if self.credit_pending:
            self.summary.set(f"Cuenta {self.credit_pending.customer_id} · Confirmación pendiente\n{self.credit_pending.id}")
        online = bool(self.context and not self.context.offline and not self.verifying and not self.credit_pending)
        session = self.arca.online_session
        if self.context and getattr(self.arca, "offline", False):
            session = self.arca.credit_session
            online = False
        credit_enabled = bool(self.context and not self.verifying and not self.credit_pending and session
                              and {READ_CREDIT, SELL_ON_ACCOUNT} <= session.info.permissions
                              and (online or not self.attempts))
        for button, enabled in ((self.choose_customer, credit_enabled), (self.credit_entry, credit_enabled and self.account),
                                (self.clear_customer, self.account and not self.verifying and not self.credit_pending),
                                (self.cash_entry, not self.verifying and not self.credit_pending)):
            button.state(["!disabled"] if enabled else ["disabled"])
        self.method.state(["disabled"] if self.verifying else ["!disabled", "readonly"])
        self.register_button.state(["!disabled"] if online and balance > ZERO and self.method.current() >= 0 else ["disabled"])
        for button in (self.credit_button, self.discard_button):
            button.state(["!disabled"] if online else ["disabled"])
        if self.pending_qr():
            self.credit_button.state(["!disabled"])
        self.render_qr_amount()
        self.recheck.state(["disabled"] if self.verifying else ["!disabled"])
        summary = f"Electrónico confirmado {money(credited)}"
        self.credit_identity.set(account_caption(self.account) if self.account else "")
        if self.credit_pending:
            self.confirm_button.configure(text="Consultar resultado")
            self.confirm_button.state(["disabled"] if self.verifying else ["!disabled"])
            return
        self.confirm_button.configure(text="Guardar venta")
        try:
            credit = self.fiado_amount()
            balance -= credit
            if self.account:
                self.credit_identity.set(f"{account_caption(self.account)}\nSaldo provisorio {money(self.account.balance)}"
                                         f" · Proyectado {money(self.account.balance + credit)}")
            due, change = cash_summary(balance, self.cash_received())
        except CartError as error:
            self.error.set(str(error))
            summary += f"\nFalta cobrar {money(balance)}"
            can_save = False
        else:
            self.error.set("")
            summary += f"\nFalta cobrar {money(due)}"
            if change > ZERO and not self.pending:
                self.change_label.configure(text=f"Vuelto {money(change)}")
            can_save = (self.order.total > ZERO and self.pending is None and due == ZERO and not self.verifying
                        and (credit_enabled if self.account else online or not self.attempts))
        self.summary.set(summary)
        self.confirm_button.state(["!disabled"] if can_save else ["disabled"])

    def check_context(self):
        current = self.arca.sale_context()
        if current != self.context:
            raise CartError("Cambió el puesto, el operador o el turno. Volvé a abrir Cobrar.")
        return current

    def with_electronic_verification(self, action):
        if self.verifying:
            return
        self.verifying = True
        self.render_summary()
        self.error.set("Verificando conexión con ARCA…")

        def accept():
            if self.winfo_exists():
                self.verifying = False
                self.render_summary()
                action()

        def reject(message):
            if self.winfo_exists():
                self.verifying = False
                self.render_summary()
                self.error.set(message)

        self.arca.verify_electronic(accept, reject)

    def fiado_amount(self):
        if self.account is None:
            return ZERO
        return whole_pesos(read_amount(self.credit_amount.get()), self.order.total - confirmed_electronic(self.attempts))

    def set_account(self, person):
        self.account = person
        if person is None:
            self.credit_amount.set("")
        else:
            due = self.order.total - confirmed_electronic(self.attempts)
            self.credit_amount.set(str(int(due)) if due > ZERO and due == int(due) else "")

    def choose_account(self):
        chooser = FiadosWindow(self.arca, parent=self, choose=self.set_account)
        chooser.show()
        chooser.grab_set()
        self.wait_window(chooser)
        if self.winfo_exists():
            self.grab_set()
            self.credit_entry.focus_set()

    def recheck_connection(self):
        if self.arca.job is not None:
            return
        show_connection(self.connection_status, "Conectando…")
        self.arca.check()
        self.after(100, self.show_recheck)

    def show_recheck(self):
        if self.arca.job is not None:
            self.after(100, self.show_recheck)
        else:
            self.render_summary()
            show_connection(self.connection_status, self.arca.connection)

    def save_credit(self):
        if self.verifying:
            return
        options = {}
        if self.credit_pending:
            options["pending"] = self.credit_pending
        else:
            try:
                context, amount, received = self.check_context(), self.fiado_amount(), self.cash_received()
            except CartError as error:
                self.show_error(error)
                return
            person = self.account
            if not messagebox.askyesno("Confirmar compra fiada",
                f"{account_caption(person)}\nSaldo provisorio {money(person.balance)}\n"
                f"Compra fiada {money(amount)}\nSaldo proyectado {money(person.balance + amount)}",
                default=messagebox.NO, parent=self,
            ):
                return
            try:
                current = self.check_context()
                if current.offline != context.offline:
                    raise CartError("Cambió la conexión. Revisá la cuenta y confirmá de nuevo.")
            except CartError as error:
                self.show_error(error)
                return
            attempts = list(self.attempts)
            store, order, catalog_revision = self.store, self.order, self.catalog_revision

            def stage(checkout, origin, _session, shift, fresh):
                if context.shift_id != shift.shift_id:
                    raise CartError("Cambió el turno de la venta. Volvé a abrir Cobrar.")
                receipt = store.confirm(
                    order, context, received, catalog_revision, displayed_attempts=attempts,
                    credit=(fresh.customer_id, amount),
                    stage=lambda db, row, order_id: checkout.stage_sale(origin, db, row, order_id, fresh),
                )
                return receipt if context.offline else checkout.pending(order.id)

            options.update(account=person, stage=stage)
        self.verifying = True
        self.render_summary()
        self.error.set("Verificando con ARCA…")
        self.arca.run_credit(SELL_ON_ACCOUNT, accept=self.credit_finished, reject=self.credit_failed, **options)

    def credit_failed(self, message):
        self.credit_pending = self.arca.credit_checkout.pending(self.order.id)
        self.verifying = False
        self.render_summary()
        self.error.set(message + (" El ID sigue guardado." if self.credit_pending else " No se inició la compra fiada."))

    def credit_finished(self, result):
        self.verifying = False
        if result.sale is not None:
            self.result = result.sale
            self.credit_status = (f"Confirmada en ARCA · Cuenta {result.account.customer_id} · "
                                  f"Saldo vigente {money(result.account.balance)}." if result.account
                                  else "Confirmada en ARCA · Saldo sin verificar.")
            if result.state == "queued":
                self.credit_status = result.message
            self.arca.refresh_fiados(result.account)
            self.cancel()
            return
        self.credit_pending = self.arca.credit_checkout.pending(self.order.id)
        if self.credit_pending and result.state in ("pending", "review"):
            messagebox.showwarning("Fiado sin confirmar",
                                   f"{result.message}\nVamos a apartar el pedido. No vuelvas a cobrarlo.", parent=self)
            self.cancel()
            return
        if result.account:
            self.account = result.account
        if self.credit_pending is None and self.context is None:
            messagebox.showwarning("Compra fiada", result.message, parent=self)
            self.cancel()
            return
        self.render_summary()
        self.error.set(result.message)

    def show_error(self, error):
        if isinstance(error, sqlite3.Error):
            self.error.set("No se pudo guardar o leer el cobro. Revisá el estado antes de volver a intentar.")
        else:
            self.error.set(str(error))

    def change_payments(self, operation):
        try:
            operation(self.check_context())
            self.attempts = self.store.attempts(self.order.id)
        except (CartError, sqlite3.Error) as error:
            self.show_error(error)
            return False
        self.reference.set("")
        self.electronic_amount.set("")
        self.render_payments()
        return True

    def register(self):
        if self.method.current() < 0:
            self.error.set("Elegí el medio de pago.")
            return
        method = tuple(ELECTRONIC_METHODS)[self.method.current()]
        if method == "mercado_pago":
            self.with_electronic_verification(self.register_verified)
        else:
            self.change_payments(lambda context: self.store.declare_payment(
                self.order, context, method, read_amount(self.electronic_amount.get()), self.reference.get(),
            ))

    def register_verified(self):
        if self.method.current() < 0:
            self.error.set("Elegí el medio de pago.")
            return
        method = tuple(ELECTRONIC_METHODS)[self.method.current()]
        if self.change_payments(lambda context: self.store.start_attempt(
            self.order, context, method, read_amount(self.electronic_amount.get()),
        )):
            self.reference_entry.focus_set()

    def credit(self):
        if self.pending_qr():
            try:
                self.store.save_qr_reference(self.order, self.context, self.pending.id, self.reference.get())
                self.reload_qr()
                self.error.set("Número anotado. Esperá la confirmación de ArcaDyS antes de cerrar la venta.")
            except (CartError, sqlite3.Error) as error:
                self.show_error(error)
            return
        self.with_electronic_verification(self.credit_verified)

    def credit_verified(self):
        if self.pending is not None and self.change_payments(lambda context: self.store.resolve_attempt(
            self.order, context, self.pending.id, self.reference.get(),
        )):
            self.cash_entry.focus_set()

    def discard(self):
        if self.pending is None or self.pending_qr() or not messagebox.askyesno(
            "Descartar intento", "¿Verificaste que el pago no se acreditó?", default=messagebox.NO, parent=self,
        ):
            return
        self.with_electronic_verification(lambda: self.change_payments(
            lambda context: self.store.resolve_attempt(self.order, context, self.pending.id, None),
        ))

    def save(self):
        if self.account or self.credit_pending:
            self.save_credit()
        elif any(item.method == "mercado_pago" for item in self.attempts):
            self.with_electronic_verification(self.save_verified)
        else:
            self.save_verified()

    def save_verified(self):
        try:
            self.result = self.store.confirm(
                self.order, self.check_context(), self.cash_received(), self.catalog_revision,
                displayed_attempts=self.attempts,
            )
        except (CartError, sqlite3.Error) as error:
            self.show_error(error)
            return
        self.cancel()

    def cancel(self, event=None):
        if not self.verifying:
            super().cancel(event)

    def destroy(self):
        self.qr.stop()
        if self.qr_clock is not None:
            self.after_cancel(self.qr_clock)
            self.qr_clock = None
        super().destroy()
