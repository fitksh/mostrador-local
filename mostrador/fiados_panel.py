"""Lookup and authorized customer creation for Fiados at the counter."""

import sqlite3
import tkinter as tk
from datetime import datetime, timezone
from tkinter import messagebox, ttk

from mostrador.window_placement import CenteredDialog, center_window
from mostrador.amount_input import amount_entry
from mostrador.arca import ArcaProblem
from mostrador.connection_ui import reconnect_button, show_connection
from mostrador.cart import CartError, money
from mostrador.checkout import ELECTRONIC_METHODS, ZERO, read_amount, whole_pesos
from mostrador.credit_checkout import COLLECT_CREDIT, collection_payments
from mostrador.entry_dialog import EntryDialog
from mostrador.fiados import CREATE_CUSTOMER, READ_CREDIT, FiadosClient, customer_command, customer_fields

BALANCE_VALID_MS = 30_000


def account_caption(account):
    return " · ".join(str(value) for value in (account.name, f"Cuenta {account.customer_id}", account.alias, account.phone)
                      if value)


class CollectionDialog(CenteredDialog):
    def __init__(self, parent, account):
        self.account = account
        super().__init__(parent, "Cobrar deuda · Mostral")

    def body(self, parent):
        ttk.Label(parent, text=account_caption(self.account), wraplength=400).grid(row=0, columnspan=2, sticky="w")
        ttk.Label(parent, text=f"Saldo al consultar {money(self.account.balance)}").grid(row=1, columnspan=2, sticky="w")
        self.amount = ttk.Entry(parent, width=25)
        self.amount.insert(0, str(self.account.balance))
        self.method = ttk.Combobox(parent, values=("Efectivo", *ELECTRONIC_METHODS.values()), state="readonly")
        self.method.current(0)
        self.part = ttk.Entry(parent, width=25)
        amount_entry(self.amount)
        amount_entry(self.part)
        self.reference = ttk.Entry(parent, width=25)
        for row, (label, field) in enumerate((
            ("Importe del abono $", self.amount), ("Medio", self.method),
            ("Parte electrónica $", self.part), ("Referencia (opcional salvo MP)", self.reference),
        ), 2):
            ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w", padx=(0, 8))
            field.grid(row=row, column=1, sticky="ew", pady=3)
        self.method.bind("<<ComboboxSelected>>", self.update_method)
        self.update_method()
        return self.amount

    def update_method(self, _event=None):
        state = ["!disabled"] if self.method.current() else ["disabled"]
        self.part.state(state)
        self.reference.state(state)

    def validate(self):
        try:
            amount = whole_pesos(read_amount(self.amount.get()), self.account.balance)
            electronic = None
            if self.method.current():
                part = self.part.get().strip()
                electronic = (tuple(ELECTRONIC_METHODS)[self.method.current() - 1],
                              read_amount(part) if part else amount, self.reference.get().strip())
            collection_payments(amount, electronic)
        except CartError as error:
            messagebox.showerror("Cobrar deuda", str(error), parent=self)
            return False
        cash = amount - (electronic[1] if electronic else ZERO)
        distribution = f"Efectivo {money(cash)}"
        if electronic:
            distribution += f" · {ELECTRONIC_METHODS[electronic[0]]} {money(electronic[1])}"
        if not messagebox.askyesno("Confirmar abono",
            f"{account_caption(self.account)}\nSaldo al consultar {money(self.account.balance)}\n"
            f"Abono {money(amount)} · Saldo proyectado {money(self.account.balance - amount)}\n{distribution}",
            parent=self, default=messagebox.NO,
        ):
            return False
        self.result = amount, electronic
        return True


class FiadosWindow(tk.Toplevel):
    def __init__(self, panel, *, parent=None, choose=None):
        super().__init__(parent or panel)
        self.withdraw()
        self.title("Elegir cuenta de Fiados" if choose else "Fiados · Mostral")
        self.minsize(580, 545)
        self.transient(parent or panel.winfo_toplevel())
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda _: self.close())
        self.panel = panel
        self.choose = choose
        self.account = None
        self.data_token = None
        self.customer_id = None
        self.search_cursor = self.history_cursor = None
        self.pending = self.pending_origin = None
        self.balance_timer = None
        self.loading = False

        frame = ttk.Frame(self, padding=14)
        frame.pack(fill="both", expand=True)
        header = ttk.Frame(frame)
        header.pack(fill="x", pady=(0, 8))
        self.access = ttk.Label(header, wraplength=415)
        self.access.pack(side="left")
        self.recheck = reconnect_button(header, self.reconnect)
        self.recheck.pack(side="right")
        self.connection_status = ttk.Label(frame, wraplength=560)
        self.connection_status.pack(anchor="w")

        search = ttk.Frame(frame)
        search.pack(fill="x")
        self.query = tk.StringVar(self)
        ttk.Label(search, text="Nombre, alias o celular").pack(side="left", padx=(0, 6))
        self.entry = ttk.Entry(search, textvariable=self.query)
        self.entry.pack(side="left", fill="x", expand=True)
        self.entry.bind("<Return>", lambda _: self.search())
        self.search_button = ttk.Button(search, text="Buscar", command=self.search)
        self.search_button.pack(side="left", padx=6)
        self.create_button = ttk.Button(search, command=self.create)
        if not choose:
            self.create_button.pack(side="right")

        self.people = _table(frame, (
            ("id", "Cuenta", 72, False), ("name", "Nombre", 175, True),
            ("alias", "Alias", 130, True), ("phone", "Celular", 108, False),
        ), 4)
        self.people.bind("<Return>", lambda _: self.open_selected())
        self.people.bind("<Double-1>", lambda event: self.open_selected() if self.people.identify_row(event.y) else None)
        self.people.bind("<<TreeviewSelect>>", lambda _: self.render())
        actions = ttk.Frame(frame)
        actions.pack(fill="x")
        self.open_button = ttk.Button(actions, text="Abrir cuenta", command=self.open_selected)
        self.open_button.pack(side="left")
        self.more_people = ttk.Button(actions, text="Más resultados", command=lambda: self.search(more=True))
        self.more_people.pack(side="left", padx=6)

        account = ttk.LabelFrame(frame, text="Cuenta e historial", padding=8)
        account.pack(fill="both", expand=True, pady=(10, 4))
        self.identity = ttk.Label(account, wraplength=500)
        self.identity.pack(anchor="w")
        self.balance = ttk.Label(account)
        self.balance.pack(anchor="w", pady=(2, 0))
        self.history = _table(account, (
            ("day", "Fecha", 90, False), ("kind", "Movimiento", 220, True),
            ("amount", "Importe", 125, False),
        ), 4)
        actions = ttk.Frame(account)
        actions.pack(fill="x")
        self.refresh_button = ttk.Button(actions, text="Actualizar cuenta", command=self.refresh)
        self.refresh_button.pack(side="left")
        self.more_history = ttk.Button(actions, text="Más movimientos", command=self.load_more_history)
        self.more_history.pack(side="left", padx=6)
        self.credit_button = ttk.Button(actions, command=self.use_account if choose else self.collect)
        self.credit_button.pack(side="right")
        self.collection_ref = ttk.Label(account, wraplength=500)
        if not choose:
            self.collection_ref.pack(anchor="w")
        self.notice = ttk.Label(frame, wraplength=530)
        self.notice.pack(anchor="w")
        self.reset_account()

    def reconnect(self):
        self.panel.check()
        self.recheck.state(["disabled"])
        show_connection(self.connection_status, "Conectando…")
        self.after(100, self.finish_reconnect)

    def finish_reconnect(self):
        # El selector abierto desde Cobrar no es la ventana principal del panel.
        if self.panel.job is None:
            self.render()
        else:
            self.after(100, self.finish_reconnect)

    def show(self):
        center_window(self)
        self.deiconify()
        self.lift()
        self.render()
        if self.can(READ_CREDIT):
            self.entry.focus_set()

    def close(self):
        if self.loading:
            return
        if self.choose:
            self.destroy()
            return
        self.clear_people()
        self.reset_account()
        self.notice.configure(text="")
        self.withdraw()

    def can(self, permission):
        session = self.panel.online_session
        return bool(self.panel.job is None and session and permission in session.info.permissions)

    def render(self):
        show_connection(self.connection_status, self.panel.connection)
        current = self.panel.session
        token = current.token if current and current.info.expires_at > datetime.now(timezone.utc) else None
        if self.data_token != token:
            self.data_token = token
            self.clear_people()
            self.reset_account()
            self.notice.configure(text="")
        if self.pending is not None and current is not None:
            if (self.pending_origin != self.panel.client.station.origin
                    or self.pending["station_id"] != str(current.info.station_id)
                    or self.pending["operator_id"] != str(current.info.operator_id)):
                self.pending = self.pending_origin = None

        online = self.panel.online_session
        if online is None:
            self.invalidate_history()
            info = "Fiados sin verificar. Reconectá o ingresá desde Sesión ARCA."
        elif READ_CREDIT not in online.info.permissions:
            self.clear_people()
            self.reset_account()
            info = "El operador no tiene permiso para consultar Fiados."
        else:
            info = f"Operador · {online.operator}"
        self.access.configure(text=info)
        read = self.can(READ_CREDIT)
        for control, enabled in (
            (self.entry, read), (self.search_button, read), (self.open_button, read and self.people.selection()),
            (self.more_people, read and self.search_cursor), (self.refresh_button, read and self.customer_id),
            (self.more_history, read and self.history_cursor), (self.create_button, self.can(CREATE_CUSTOMER)),
            (self.recheck, self.panel.client is not None and self.panel.job is None),
        ):
            control.state(["!disabled" if enabled else "disabled"])
        self.create_button.configure(text="Reintentar alta" if self.pending else "Nueva persona…")
        if self.choose:
            self.credit_button.configure(text="Usar esta cuenta")
            credit_enabled = read and self.account is not None
        else:
            checkout = self.panel.credit_checkout
            try:
                self.pending_collection = checkout.pending() if checkout else None
            except sqlite3.Error:
                checkout = None
                self.pending_collection = None
            pending = self.pending_collection
            self.credit_button.configure(text="Consultar abono pendiente" if pending else "Cobrar deuda…")
            owns_pending = (pending and online and self.panel.client.station.origin == pending.origin
                            and pending.command["station_id"] == str(online.info.station_id)
                            and pending.command["operator_id"] == str(online.info.operator_id))
            self.collection_ref.configure(text=(f"Abono pendiente · Cuenta {pending.customer_id}\n{pending.id}"
                                                if owns_pending else
                                                "Hay un abono pendiente del puesto u operador original." if pending else ""))
            eligible = (owns_pending if pending
                        else self.panel.selected_shift and self.account and self.account.balance > 0)
            credit_enabled = (checkout and read and self.can(COLLECT_CREDIT) and eligible)
        self.credit_button.state(["!disabled"] if credit_enabled else ["disabled"])

    def use_account(self):
        if self.account is not None and self.can(READ_CREDIT):
            self.choose(self.account)
            self.close()

    def collect(self):
        if self.loading or not self.can(READ_CREDIT) or not self.can(COLLECT_CREDIT):
            return
        pending = self.pending_collection
        options = {}
        if pending:
            options["pending"] = pending
        else:
            person = self.account
            if person is None or self.panel.selected_shift is None:
                return
            details = CollectionDialog(self, person).result
            if details is None:
                return
            amount, electronic = details

            def stage(checkout, origin, session, shift, fresh):
                return checkout.stage_collection(origin, session, shift.shift_id, fresh, amount, electronic)

            options.update(account=person, stage=stage)
        self.loading = True
        self.notice.configure(text="Verificando con ARCA…")
        self.panel.run_credit(COLLECT_CREDIT, accept=self.collection_finished,
                              reject=self.collection_failed, **options)

    def collection_failed(self, message):
        self.loading = False
        self.invalidate_history()
        self.render()
        suffix = " El ID sigue guardado." if self.pending_collection else ""
        self.notice.configure(text=message + suffix)

    def collection_finished(self, result):
        self.loading = False
        self.render()
        self.notice.configure(text=result.message)
        if result.account is not None:
            self.reset_account(result.account.customer_id)
            self.display_account(result.account)
            if result.state == "confirmed" and self.can(READ_CREDIT):
                self.run(lambda api: api.movements(result.account.customer_id), self.append_history,
                         reject=lambda _: self.notice.configure(text=f"{result.message}\nActualizá la cuenta."),
                         success_notice=result.message)
        elif result.state == "confirmed":
            self.invalidate_history()
            self.notice.configure(text=f"{result.message}\nSaldo sin verificar · Actualizá la cuenta.")
        self.render()

    def run(self, operation, accept, reject=None, *, success_notice=""):
        client = FiadosClient(self.panel.client, self.panel.online_session)
        self.loading = True
        self.notice.configure(text="Consultando ARCA…")

        def succeeded(result):
            self.loading = False
            self.notice.configure(text=success_notice)
            accept(result)
            self.render()

        def failed(problem):
            self.loading = False
            self.invalidate_history()
            self.render()
            self.notice.configure(text=problem.value)
            if reject:
                reject(problem)

        self.panel.start(lambda: operation(client), succeeded, reject=failed)

    def search(self, *, more=False):
        if not self.can(READ_CREDIT):
            return
        if more:
            query, cursor = self.last_query, self.search_cursor
            self.query.set(query)
        else:
            query, cursor = self.query.get().strip(), None
            if not 1 <= len(query) <= 150 or not query.isprintable():
                self.notice.configure(text="Ingresá entre 1 y 150 caracteres para buscar.")
                return
            self.people.delete(*self.people.get_children())
            self.search_cursor = None
            self.reset_account()
        self.last_query = query

        def display(page):
            items, self.search_cursor = page
            for person in items:
                key = str(person.customer_id)
                values = (key, person.name, person.alias or "—", person.phone or "—")
                if self.people.exists(key):
                    self.people.item(key, values=values)
                else:
                    self.people.insert("", "end", iid=key, values=values)
            if not self.people.get_children():
                self.notice.configure(text="Sin coincidencias.")

        self.run(lambda api: api.search(query, cursor), display)

    def open_selected(self):
        selected = self.people.selection()
        if selected and self.can(READ_CREDIT):
            self.reset_account(int(selected[0]))
            self.refresh()

    def refresh(self):
        if not self.can(READ_CREDIT) or self.customer_id is None:
            return
        self.invalidate_history()
        customer_id = self.customer_id
        self.balance.configure(text="Consultando saldo…")

        def lookup(api):
            page = api.movements(customer_id)
            return api.account(customer_id), page

        def display(result):
            person, page = result
            if self.display_account(person):
                self.append_history(page)

        self.run(lookup, display)

    def display_account(self, person):
        session = self.panel.online_session
        if session is None:
            return False
        self.account = person
        self.identity.configure(text=account_caption(person))
        now = datetime.now(timezone.utc)
        self.balance.configure(text=f"Saldo al consultar {now.astimezone():%H:%M:%S}   {money(person.balance)}")
        session_ms = int((session.info.expires_at - now).total_seconds() * 1000)
        self.balance_timer = self.after(max(0, min(BALANCE_VALID_MS, session_ms)), self.expire_balance)
        return True

    def append_history(self, page):
        items, self.history_cursor = page
        for movement in items:
            self.history.insert("", "end", values=(movement.day.strftime("%d/%m/%Y"), movement.label,
                                money(movement.delta)))
        if not self.history.get_children():
            self.notice.configure(text="Esta cuenta todavía no tiene movimientos.")

    def load_more_history(self):
        if self.can(READ_CREDIT) and self.history_cursor and self.customer_id is not None:
            identifier, cursor = self.customer_id, self.history_cursor
            self.run(lambda api: api.movements(identifier, cursor), self.append_history)

    def create(self):
        if not self.can(CREATE_CUSTOMER):
            return
        if self.pending is None:
            fields = (("Nombre", "", False), ("Alias (opcional)", "", False), ("Celular (opcional)", "", False))
            self.panel.editing = True
            try:
                values = EntryDialog(self, "Nueva persona de Fiados", fields, customer_fields).result
            finally:
                self.panel.editing = False
            if values is None or not self.can(CREATE_CUSTOMER):
                return
            self.pending = customer_command(self.panel.online_session, values)
            self.pending_origin = self.panel.client.station.origin
        command = self.pending

        def created(identifier):
            self.pending = self.pending_origin = None
            if self.can(READ_CREDIT):
                self.reset_account(identifier)
                self.refresh()
            else:
                self.notice.configure(text=f"Alta confirmada en ARCA · Cuenta {identifier}.")

        def rejected(problem):
            if problem in (ArcaProblem.CUSTOMER_CONFLICT, ArcaProblem.INVALID_REQUEST):
                self.pending = self.pending_origin = None
            else:
                self.notice.configure(text=f"{problem.value} Alta sin confirmar. Usá Reintentar alta al recuperar el acceso.")

        self.run(lambda api: api.create_customer(command), created, rejected)

    def clear_people(self):
        self.query.set("")
        self.people.delete(*self.people.get_children())
        self.search_cursor = None

    def reset_account(self, customer_id=None):
        self.customer_id = customer_id
        self.identity.configure(text=f"Cuenta {customer_id}" if customer_id is not None else "Elegí una cuenta.")
        self.invalidate_history()

    def invalidate_history(self):
        self.account = None
        if self.balance_timer is not None:
            self.after_cancel(self.balance_timer)
            self.balance_timer = None
        self.balance.configure(text="Saldo sin verificar" if self.customer_id is not None else "")
        self.history.delete(*self.history.get_children())
        self.history_cursor = None

    def expire_balance(self):
        self.balance_timer = None
        self.account = None
        self.balance.configure(text="Saldo sin verificar · Actualizá la cuenta.")
        self.render()


def _table(parent, columns, height):
    box = ttk.Frame(parent)
    box.pack(fill="both", expand=True, pady=4)
    keys = [column[0] for column in columns]
    tree = ttk.Treeview(box, columns=keys, show="headings", selectmode="browse", height=height)
    for key, heading, width, stretch in columns:
        tree.heading(key, text=heading)
        tree.column(key, width=width, stretch=stretch, anchor="e" if key == "amount" else "w")
    scroll = ttk.Scrollbar(box, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=scroll.set)
    scroll.pack(side="right", fill="y")
    tree.pack(side="left", fill="both", expand=True)
    return tree
