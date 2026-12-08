"""Pantalla de cobro local del carrito."""

import sqlite3
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from mostrador.cart import CartError, money
from mostrador.checkout import ELECTRONIC_METHODS, ZERO, cash_summary, confirmed_electronic, read_amount


class CheckoutDialog(simpledialog.Dialog):
    def __init__(self, parent, order, store, context, get_context, catalog_revision, verify_electronic):
        self.order = order
        self.store = store
        self.context = context
        self.get_context = get_context
        self.catalog_revision = catalog_revision
        self.verify_electronic = verify_electronic
        self.verifying = False
        self.attempts = store.attempts(order.id)
        super().__init__(parent, title="Cobrar · Mostral")

    def body(self, parent):
        self.received = tk.StringVar(self)
        self.electronic_amount = tk.StringVar(self)
        self.reference = tk.StringVar(self)
        self.summary = tk.StringVar(self)
        self.error = tk.StringVar(self)
        self.pending_text = tk.StringVar(self)
        if self.context.offline:
            ttk.Label(parent, text="Sin conexión a ARCA · Sólo efectivo").pack(anchor="w")
        ttk.Label(parent, text=f"Total {money(self.order.total)}", font=("Segoe UI", 16, "bold")).pack(anchor="w")
        ttk.Label(parent, text=f"Pedido #{self.order.id[:8].upper()} · Turno {self.context.business_date:%d/%m/%Y}").pack(anchor="w")

        cash = ttk.Frame(parent)
        cash.pack(fill="x", pady=(10, 4))
        ttk.Label(cash, text="Efectivo recibido $").pack(side="left", padx=(0, 6))
        self.cash_entry = ttk.Entry(cash, textvariable=self.received, width=20)
        self.cash_entry.pack(side="left")
        ttk.Label(parent, textvariable=self.summary, justify="left").pack(anchor="w", pady=(0, 10))

        electronic = ttk.LabelFrame(parent, text="Pagos electrónicos", padding=8)
        electronic.pack(fill="x")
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
        self.method.current(0)
        self.method.pack(side="left")
        ttk.Label(self.new_payment, text="Importe $").pack(side="left", padx=(8, 4))
        ttk.Entry(self.new_payment, textvariable=self.electronic_amount, width=13).pack(side="left")
        self.register_button = ttk.Button(self.new_payment, text="Registrar intento", command=self.register)
        self.register_button.pack(side="left", padx=(6, 0))

        self.pending_payment = ttk.Frame(electronic)
        self.pending_payment.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        ttk.Label(self.pending_payment, textvariable=self.pending_text, wraplength=442).grid(
            row=0, column=0, columnspan=3, sticky="w", pady=(0, 4),
        )
        ttk.Label(self.pending_payment, text="Referencia").grid(row=1, column=0, sticky="w", padx=(0, 4))
        self.reference_entry = ttk.Entry(self.pending_payment, textvariable=self.reference, width=18)
        self.reference_entry.grid(row=1, column=1, sticky="ew")
        self.credit_button = ttk.Button(self.pending_payment, text="Confirmar acreditación", command=self.credit)
        self.credit_button.grid(row=1, column=2, sticky="w", padx=(6, 0))
        self.discard_button = ttk.Button(self.pending_payment, text="Descartar intento…", command=self.discard)
        self.discard_button.grid(row=2, column=0, columnspan=3, sticky="w", pady=(4, 0))
        ttk.Label(parent, textvariable=self.error, wraplength=445, foreground="#a22323").pack(anchor="w", pady=(6, 0))
        return self.cash_entry

    def buttonbox(self):
        buttons = ttk.Frame(self, padding=(5, 0, 5, 5))
        buttons.pack(fill="x")
        ttk.Button(buttons, text="Volver al carrito", command=self.cancel).pack(side="left")
        self.confirm_button = ttk.Button(buttons, text="Guardar venta", command=self.save)
        self.confirm_button.pack(side="right")
        self.bind("<Escape>", self.cancel)
        self.received.trace_add("write", self.render_summary)
        self.render_payments()

    def render_payments(self):
        self.payments.delete(*self.payments.get_children())
        self.pending = next((item for item in self.attempts if item.reference is None), None)
        for item in self.attempts:
            state = "Confirmado en el puesto" if item.reference else "Pendiente"
            self.payments.insert("", "end", values=(ELECTRONIC_METHODS[item.method], money(item.amount), state))
        if self.pending:
            self.new_payment.grid_remove()
            self.pending_payment.grid()
            self.pending_text.set("Verificá la acreditación en el medio de pago y copiá la referencia de la operación.")
        else:
            self.pending_payment.grid_remove()
            self.new_payment.grid()
        self.render_summary()

    def cash_received(self):
        value = self.received.get()
        return read_amount(value) if value.strip() else ZERO

    def render_summary(self, *_):
        self.error.set("")
        credited = confirmed_electronic(self.attempts)
        balance = self.order.total - credited
        online = not self.context.offline and not self.verifying
        self.register_button.state(["!disabled"] if online and balance > ZERO else ["disabled"])
        for button in (self.credit_button, self.discard_button):
            button.state(["!disabled"] if online else ["disabled"])
        summary = f"Electrónico confirmado {money(credited)}"
        try:
            due, change = cash_summary(balance, self.cash_received())
        except CartError as error:
            self.error.set(str(error))
            summary += f"\nSaldo {money(balance)}    Vuelto —"
            can_save = False
        else:
            change_text = "—" if self.pending else money(change)
            summary += f"\nSaldo {money(due)}    Vuelto {change_text}"
            can_save = (self.order.total > ZERO and self.pending is None and due == ZERO and not self.verifying
                        and (online or not self.attempts))
        self.summary.set(summary)
        self.confirm_button.state(["!disabled"] if can_save else ["disabled"])

    def check_context(self):
        current = self.get_context()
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

        self.verify_electronic(accept, reject)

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
        self.with_electronic_verification(self.register_verified)

    def register_verified(self):
        method = tuple(ELECTRONIC_METHODS)[self.method.current()]
        if self.change_payments(lambda context: self.store.start_attempt(
            self.order, context, method, read_amount(self.electronic_amount.get()),
        )):
            self.reference_entry.focus_set()

    def credit(self):
        self.with_electronic_verification(self.credit_verified)

    def credit_verified(self):
        if self.pending is not None and self.change_payments(lambda context: self.store.resolve_attempt(
            self.order, context, self.pending.id, self.reference.get(),
        )):
            self.cash_entry.focus_set()

    def discard(self):
        if self.pending is None or not messagebox.askyesno(
            "Descartar intento", "¿Verificaste que el pago no se acreditó?", default=messagebox.NO, parent=self,
        ):
            return
        self.with_electronic_verification(lambda: self.change_payments(
            lambda context: self.store.resolve_attempt(self.order, context, self.pending.id, None),
        ))

    def save(self):
        if self.attempts:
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
