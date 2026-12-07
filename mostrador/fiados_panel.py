"""Lookup and authorized customer creation for Fiados at the counter."""

import tkinter as tk
from datetime import datetime, timezone
from tkinter import ttk

from mostrador.arca import ArcaProblem
from mostrador.catalog import format_price
from mostrador.entry_dialog import EntryDialog
from mostrador.fiados import CREATE_CUSTOMER, READ_CREDIT, FiadosClient, customer_command, customer_fields

BALANCE_VALID_MS = 30_000


class FiadosWindow(tk.Toplevel):
    def __init__(self, panel):
        super().__init__(panel)
        self.withdraw()
        self.title("Fiados · Mostral")
        self.minsize(580, 545)
        self.transient(panel.winfo_toplevel())
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda _: self.close())
        self.panel = panel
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
        self.recheck = ttk.Button(header, text="Revisar ARCA", command=panel.check)
        self.recheck.pack(side="right")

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
        self.notice = ttk.Label(frame, wraplength=530)
        self.notice.pack(anchor="w")
        self.reset_account()

    def show(self):
        self.deiconify()
        self.lift()
        self.render()
        if self.can(READ_CREDIT):
            self.entry.focus_set()

    def close(self):
        if self.loading:
            return
        self.clear_people()
        self.reset_account()
        self.notice.configure(text="")
        self.withdraw()

    def can(self, permission):
        session = self.panel.online_session
        return bool(self.panel.job is None and session and permission in session.info.permissions)

    def render(self):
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
            info = "Fiados sin verificar. Revisá ARCA o ingresá desde Sesión ARCA."
        elif READ_CREDIT not in online.info.permissions:
            self.clear_people()
            self.reset_account()
            info = "El operador no tiene permiso para consultar Fiados."
        else:
            info = f"Conectado a ARCA · {online.operator}"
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

    def run(self, operation, accept, reject=None):
        client = FiadosClient(self.panel.client, self.panel.online_session)
        self.loading = True
        self.notice.configure(text="Consultando ARCA…")

        def succeeded(result):
            self.loading = False
            self.notice.configure(text="")
            accept(result)

        def failed(problem):
            self.loading = False
            self.invalidate_history()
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
            session = self.panel.online_session
            if session is None:
                return
            person, page = result
            self.identity.configure(text=f"{person.name} · Cuenta {person.customer_id}"
                                         + (f" · {person.alias}" if person.alias else "")
                                         + (f" · {person.phone}" if person.phone else ""))
            now = datetime.now(timezone.utc)
            self.balance.configure(text=f"Saldo al consultar {now.astimezone():%H:%M:%S}   {format_price(person.balance)}")
            session_ms = int((session.info.expires_at - now).total_seconds() * 1000)
            self.balance_timer = self.after(max(0, min(BALANCE_VALID_MS, session_ms)), self.expire_balance)
            self.append_history(page)

        self.run(lookup, display)

    def append_history(self, page):
        items, self.history_cursor = page
        for movement in items:
            self.history.insert("", "end", values=(movement.day.strftime("%d/%m/%Y"), movement.label,
                                ("-" if movement.delta < 0 else "") + "$"
                                + f"{abs(movement.delta):,.2f}".translate(str.maketrans(",.", ".,"))))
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
        if self.balance_timer is not None:
            self.after_cancel(self.balance_timer)
            self.balance_timer = None
        self.balance.configure(text="Saldo sin verificar" if self.customer_id is not None else "")
        self.history.delete(*self.history.get_children())
        self.history_cursor = None

    def expire_balance(self):
        self.balance_timer = None
        self.balance.configure(text="Saldo sin verificar · Actualizá la cuenta.")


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
