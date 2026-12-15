"""Pantalla de cobro local del carrito."""

import sqlite3
import tkinter as tk
from tkinter import messagebox, simpledialog, ttk

from mostrador import theme
from mostrador.amount_input import amount_entry
from mostrador.cart import CartError, money
from mostrador.checkout import ELECTRONIC_METHODS, ZERO, cash_summary, confirmed_electronic, read_amount, whole_pesos
from mostrador.credit_checkout import SELL_ON_ACCOUNT
from mostrador.fiados import READ_CREDIT
from mostrador.fiados_panel import FiadosWindow, account_caption


class CheckoutDialog(simpledialog.Dialog):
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
        self.attempts = store.attempts(order.id)
        super().__init__(parent, title="Cobrar · Mostral")

    def body(self, parent):
        self.received = tk.StringVar(self)
        self.electronic_amount = tk.StringVar(self)
        self.reference = tk.StringVar(self)
        self.summary = tk.StringVar(self)
        self.error = tk.StringVar(self)
        self.pending_text = tk.StringVar(self)
        self.credit_amount = tk.StringVar(self)
        self.credit_identity = tk.StringVar(self)
        if self.context and self.context.offline:
            tk.Label(parent, text="Sin conexión a ARCA · Sólo efectivo", background=theme.AMBER_SOFT,
                     foreground=theme.AMBER, font=(theme.FAMILY, 10, "bold"), padx=10, pady=6).pack(
                fill="x", pady=(0, 8))
        header = ttk.Frame(parent)
        header.pack(fill="x")
        ttk.Label(header, text=f"Pedido #{self.order.id[:8].upper()}", style="Muted.TLabel").pack(anchor="w")
        ttk.Label(header, text=money(self.order.total), font=(theme.FAMILY, 30, "bold"),
                  foreground=theme.NAVY).pack(anchor="w")

        cash = ttk.LabelFrame(parent, text="Efectivo", padding=10)
        cash.pack(fill="x", pady=(10, 6))
        row = ttk.Frame(cash)
        row.pack(fill="x")
        ttk.Label(row, text="Recibido $", font=(theme.FAMILY, 12)).pack(side="left", padx=(0, 6))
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

        credit = ttk.LabelFrame(parent, text="Fiado", padding=8)
        credit.pack(fill="x", pady=(0, 6))
        controls = ttk.Frame(credit)
        controls.pack(fill="x")
        self.choose_customer = ttk.Button(controls, text="Elegir cuenta…", command=self.choose_account)
        self.choose_customer.pack(side="left")
        self.clear_customer = ttk.Button(controls, text="Quitar", command=lambda: self.set_account(None))
        self.clear_customer.pack(side="left", padx=4)
        ttk.Label(controls, text="Importe $").pack(side="left", padx=(8, 4))
        self.credit_entry = ttk.Entry(controls, textvariable=self.credit_amount, width=14)
        self.credit_entry.pack(side="left")
        amount_entry(self.credit_entry, self.credit_amount)
        self.recheck = ttk.Button(controls, text="Revisar ARCA", command=self.recheck_connection)
        self.recheck.pack(side="right", padx=(6, 0))
        ttk.Label(credit, textvariable=self.credit_identity, wraplength=430, justify="left").pack(anchor="w")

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
        electronic_entry = ttk.Entry(self.new_payment, textvariable=self.electronic_amount, width=13)
        electronic_entry.pack(side="left")
        amount_entry(electronic_entry, self.electronic_amount)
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
        ttk.Button(buttons, text="Volver al pedido · Esc", command=self.cancel).pack(side="left")
        self.confirm_button = ttk.Button(buttons, text="Guardar venta", command=self.save,
                                         style="Big.Success.TButton")
        self.confirm_button.pack(side="right")
        self.bind("<Escape>", self.cancel)
        self.bind("<Return>", self.confirm_with_enter)
        self.received.trace_add("write", self.render_summary)
        self.credit_amount.trace_add("write", self.render_summary)
        self.render_payments()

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
        if "disabled" not in self.confirm_button.state() and self.focus_get() in (self.cash_entry, self):
            self.save()
        return "break"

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
        credited = confirmed_electronic(self.attempts)
        balance = self.order.total - credited
        if self.credit_pending:
            self.summary.set(f"Cuenta {self.credit_pending.customer_id} · Confirmación pendiente\n{self.credit_pending.id}")
        online = bool(self.context and not self.context.offline and not self.verifying and not self.credit_pending)
        session = self.arca.online_session
        credit_enabled = bool(online and session and {READ_CREDIT, SELL_ON_ACCOUNT} <= session.info.permissions)
        for button, enabled in ((self.choose_customer, credit_enabled), (self.credit_entry, credit_enabled and self.account),
                                (self.clear_customer, self.account and not self.verifying and not self.credit_pending),
                                (self.cash_entry, not self.verifying and not self.credit_pending)):
            button.state(["!disabled"] if enabled else ["disabled"])
        self.register_button.state(["!disabled"] if online and balance > ZERO else ["disabled"])
        for button in (self.credit_button, self.discard_button):
            button.state(["!disabled"] if online else ["disabled"])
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
                self.credit_identity.set(f"{account_caption(self.account)}\nSaldo al consultar {money(self.account.balance)}"
                                         f" · Proyectado {money(self.account.balance + credit)}")
            due, change = cash_summary(balance, self.cash_received())
        except CartError as error:
            self.error.set(str(error))
            summary += f"\nSaldo {money(balance)}    Vuelto —"
            can_save = False
        else:
            self.error.set("")
            change_text = "—" if self.pending else money(change)
            summary += f"\nSaldo {money(due)}    Vuelto {change_text}"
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
        self.arca.check()
        self.after(100, self.show_recheck)

    def show_recheck(self):
        if self.arca.job is not None:
            self.after(100, self.show_recheck)
        else:
            self.render_summary()
            self.error.set(self.arca.connection)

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
                f"{account_caption(person)}\nSaldo al consultar {money(person.balance)}\n"
                f"Compra fiada {money(amount)}\nSaldo proyectado {money(person.balance + amount)}",
                default=messagebox.NO, parent=self,
            ):
                return
            attempts = list(self.attempts)
            store, order, catalog_revision = self.store, self.order, self.catalog_revision

            def stage(checkout, origin, _session, shift, fresh):
                if context.shift_id != shift.shift_id:
                    raise CartError("Cambió el turno de la venta. Volvé a abrir Cobrar.")
                store.confirm(order, context, received, catalog_revision, displayed_attempts=attempts,
                              credit=(fresh.customer_id, amount),
                              stage=lambda db, row, order_id: checkout.stage_sale(origin, db, row, order_id))
                return checkout.pending(order.id)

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
            self.arca.refresh_fiados(result.account)
            self.cancel()
            return
        self.credit_pending = self.arca.credit_checkout.pending(self.order.id)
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
        if self.account or self.credit_pending:
            self.save_credit()
        elif self.attempts:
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
