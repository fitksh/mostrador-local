"""Acciones de catálogo y reposición sin bloquear el armado del pedido."""

import sqlite3
import tkinter as tk
from datetime import datetime, timezone
from queue import Empty, SimpleQueue
from threading import Thread
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from mostrador import sync
from mostrador.window_placement import CenteredDialog, center_window
from mostrador.arca import ArcaError
from mostrador.cart import CartError
from mostrador.catalog import SALE_UNITS
from mostrador.credentials import CredentialError
from mostrador.entry_dialog import EntryDialog
from mostrador.intake import (
    REPORT_SHORTAGE, RESTOCK_STATES, DysIntake, IntakeStore, RestockClient, create_token,
    product_fields, restock_fields, save_create_token,
)

MODES = {"Por unidad": "unit", "Por peso": "weight"}


class ProductIntakeDialog(CenteredDialog):
    def __init__(self, parent, categories, query):
        self.categories = [f"{key} · {label}" for key, label in categories.items()]
        self.query = query
        self.fields = {}
        super().__init__(parent, "Alta interna en Dulce y Salado")

    def body(self, parent):
        barcode = self.query if self.query.isascii() and self.query.isdigit() else ""
        for index, (key, label, value, choices) in enumerate((
            ("name", "Nombre", "" if barcode else self.query, ()),
            ("category", "Rubro del catálogo o ID", self.categories[0] if len(self.categories) == 1 else "", self.categories),
            ("presentation", "Presentación", "", ()),
            ("barcode", "Código de barras", barcode, ()),
            ("mode", "Modalidad", "Por unidad", tuple(MODES)),
            ("unit", "Base del precio", "unidad", tuple(SALE_UNITS)),
            ("price", "Precio $ (0 si está pendiente)", "", ()),
        )):
            ttk.Label(parent, text=label).grid(row=index, column=0, sticky="w", padx=(0, 8), pady=3)
            field = self.fields[key] = tk.StringVar(self, value)
            if choices or key == "category":
                state = "normal" if key == "category" else "readonly"
                widget = ttk.Combobox(parent, textvariable=field, values=choices, width=43, state=state)
            else:
                widget = ttk.Entry(parent, textvariable=field, width=46)
            widget.grid(row=index, column=1, sticky="ew", pady=3)
            if key == "name":
                first = widget
        self.fields["mode"].trace_add("write", self.change_mode)
        ttk.Label(parent, text="La ficha se incorpora al catálogo privado.").grid(row=7, columnspan=2, sticky="w", pady=(5, 0))
        return first

    def change_mode(self, *_):
        if self.fields["mode"].get() == "Por peso" and self.fields["unit"].get() not in ("kg", "100 gr"):
            self.fields["unit"].set("kg")

    def validate(self):
        values = {key: field.get() for key, field in self.fields.items()}
        try:
            values["mode"] = MODES[values["mode"]]
            self.result = product_fields(**values)
        except CartError as error:
            messagebox.showerror(self.title(), str(error), parent=self)
            return False
        return True


class IntakeWindow(tk.Toplevel):
    def __init__(self, counter):
        super().__init__(counter.root)
        self.withdraw()
        self.counter = counter
        self.transient(counter.root)
        self.protocol("WM_DELETE_WINDOW", self.withdraw)
        self.bind("<Escape>", lambda _: self.withdraw())
        self.kind, self.product, self.search = "create", None, ""
        self.job = None
        self.scope = None
        self.latest = None
        self.notice = tk.StringVar(self)
        self.heading = tk.StringVar(self)
        frame = ttk.Frame(self, padding=12)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, textvariable=self.heading, wraplength=490).pack(fill="x", pady=(0, 6))
        self.details = ScrolledText(frame, width=64, height=10, wrap="word", state="disabled")
        self.details.pack(fill="both", expand=True)
        ttk.Label(frame, textvariable=self.notice, wraplength=485).pack(fill="x", pady=(6, 4))
        actions = ttk.Frame(frame)
        actions.pack(fill="x")
        self.submit_button = ttk.Button(actions, text="Enviar solicitud…", command=self.submit)
        self.recover_button = ttk.Button(actions, text="Recuperar solicitud", command=self.recover)
        self.credential_button = ttk.Button(actions, text="Credencial de alta…", command=self.configure_credential)
        for button in (self.submit_button, self.recover_button, self.credential_button):
            button.pack(side="left", padx=(0, 6))

    def show(self, kind, *, product=None, search=""):
        if self.job is None:
            self.kind, self.product, self.search = kind, product, search
            self.notice.set("")
        self.title("Alta interna" if self.kind == "create" else "Aviso de faltante")
        self.heading.set("Dulce y Salado · Alta interna" if self.kind == "create" else (
            f"ARCA · {self.product['name']} · {self.product['presentation'] or self.product['internal_code']}"
        ))
        center_window(self)
        self.deiconify()
        self.lift()
        self.render()

    def context(self):
        panel = self.counter.arca
        session = panel.session
        if (session is None or session.info.expires_at <= datetime.now(timezone.utc)
                or panel.logout_pending or self.counter.draft_store is None):
            return None, None
        if self.kind == "create":
            origin, subject = f"https://{sync.HOST}:{sync.PORT}", ""
        elif panel.client is not None and self.product is not None:
            origin, subject = panel.client.station.origin, str(self.product["id"])
        else:
            return None, None
        info = session.info
        return session, (self.kind, origin, str(info.station_id), str(info.operator_id), subject)

    def render(self):
        session, self.scope = self.context()
        self.latest, credential = None, None
        detail = "Ingresá en Sesión ARCA para identificar al puesto y operador."
        if session is not None:
            try:
                self.latest = IntakeStore(self.counter.draft_store, self.scope).latest()
                if self.kind == "create":
                    credential = create_token(session.info)
            except (sqlite3.Error, CredentialError):
                self.notice.set("No se pudo leer la base operativa o la credencial de alta.")
            detail = self.describe(self.latest)
            if self.kind == "create" and not credential:
                detail += "\nDYS requiere la credencial de alta del puesto y operador."
            if self.kind == "restock" and REPORT_SHORTAGE not in session.info.permissions:
                detail += "\nEste operador requiere permiso para avisar faltantes."
            if self.counter.arca.online_session is None:
                detail += "\nVerificá la sesión con ARCA para enviar o recuperar solicitudes."
        self.details.configure(state="normal")
        self.details.delete("1.0", "end")
        self.details.insert("1.0", detail.strip())
        self.details.configure(state="disabled")

        online = session is not None and self.counter.arca.online_session is not None and self.job is None
        authorized = online and (bool(credential) if self.kind == "create" else REPORT_SHORTAGE in session.info.permissions)
        pending = self.latest is not None and self.latest.result is None
        shortage_open = (self.kind == "restock" and self.latest and self.latest.result
                         and self.latest.result["status"] in ("pending", "ordered"))
        self.submit_button.configure(text="Solicitar alta…" if self.kind == "create" else "Avisar faltante…")
        self.recover_button.configure(text="Recuperar solicitud" if pending else "Consultar aviso en ARCA")
        self.submit_button.state(["!disabled" if authorized and not pending and not shortage_open else "disabled"])
        self.recover_button.state(["!disabled" if authorized and self.latest and (
            pending or (self.kind == "restock" and self.latest.result["status"] in RESTOCK_STATES)
        ) else "disabled"])
        self.credential_button.state(["!disabled" if self.kind == "create" and session and not self.job else "disabled"])
        if self.kind == "create":
            if not self.credential_button.winfo_manager():
                self.credential_button.pack(side="left", padx=(0, 6))
            if not pending:
                self.recover_button.pack_forget()
            elif not self.recover_button.winfo_manager():
                self.recover_button.pack(side="left", padx=(0, 6), before=self.credential_button)
        else:
            self.credential_button.pack_forget()
            if not self.recover_button.winfo_manager():
                self.recover_button.pack(side="left", padx=(0, 6))

    def describe(self, operation):
        if operation is None:
            return ("Completá la ficha para solicitar el alta privada." if self.kind == "create"
                    else "Podés avisar el faltante de esta presentación a ARCA.")
        reference = f"Solicitud {operation.id}"
        result = operation.result
        if result is None:
            return f"{reference}\nResultado pendiente de confirmar. Recuperá esta misma solicitud."
        state = result["status"]
        if state == "created":
            product = result["product"]
            return f"{reference}\nAlta confirmada · {product['internal_code']} · {product['name']}"
        if state == "duplicate":
            matches = "\n".join(
                f"{row['internal_code']} · {row['name']} · {row['presentation'] or row['barcode']} · "
                f"{'Activa' if row['active'] else 'Retirada'}" for row in result["matches"]
            )
            return f"{reference}\nCoincidencias para revisar\n{matches}"
        if state == "invalid":
            return f"{reference}\n{result['reason']}"
        status = f"{reference}\nFaltante #{result['receipt']['resource_id']} · {RESTOCK_STATES[state]}"
        if result["order_id"] is not None:
            status += f" · Pedido #{result['order_id']}"
        if result["quantity"] is not None:
            status += f"\nCantidad vigente {result['quantity'].replace('.', ',')}"
        if not result["has_supplier"]:
            status += "\nProveedor pendiente"
        if not result["product_available"]:
            status += "\nFicha retirada del catálogo"
        return status

    def configure_credential(self):
        session, _ = self.context()
        if session is None or self.kind != "create":
            return

        def save(token):
            save_create_token(session.info, session.operator, token)
            return True

        fields = (("Credencial emitida por Dulce y Salado", "", True),)
        if EntryDialog(self, "Credencial de alta", fields, save).result:
            self.notice.set("Credencial de alta guardada para este puesto y operador.")
            self.render()

    def submit(self):
        if self.submit_button.instate(["disabled"]):
            return
        if self.kind == "create":
            form = ProductIntakeDialog(self, self.counter.catalog.sale_categories(), self.search)
        else:
            fields = (("Cantidad (opcional)", "", False), ("Nota (opcional)", "", False))

            def parse(quantity, notes):
                try:
                    return restock_fields(quantity, notes)
                except CartError as error:
                    raise CredentialError(str(error)) from None

            form = EntryDialog(self, "Avisar faltante", fields, parse)
        if form.result is not None:
            self.run(fields=form.result)

    def recover(self):
        if not self.recover_button.instate(["disabled"]):
            self.run(operation=self.latest)

    def run(self, *, fields=None, operation=None):
        session, scope = self.context()
        panel = self.counter.arca
        if (self.job is not None or session is None or scope != self.scope or panel.online_session is None
                or (self.kind == "restock" and REPORT_SHORTAGE not in session.info.permissions)):
            self.render()
            return
        store = IntakeStore(self.counter.draft_store, scope)
        try:
            if self.kind == "create":
                token = create_token(session.info)
                if token is None:
                    raise CredentialError("Configurá la credencial de alta del operador.")
                client = DysIntake(self.counter.ca_path, token)
            else:
                client = RestockClient(panel.client, session)
        except CredentialError as error:
            self.notice.set(str(error))
            self.render()
            return

        completed = self.job = SimpleQueue()
        self.notice.set("Consultando al servicio…")
        self.render()

        def work():
            try:
                current = operation or store.stage(fields)
                result = (client.send(current) if scope[0] == "create" else
                          client.send(current, recover=operation is not None))
                store.finish(current, result)
                completed.put((result, ""))
            except (CartError, sync.SyncError) as error:
                completed.put((None, str(error)))
            except ArcaError as error:
                completed.put((None, error.detail or error.problem.value))
            except sqlite3.Error:
                completed.put((None, "No se pudo leer o guardar la operación en Mostral."))

        Thread(target=work, name="mostral-alta-faltante", daemon=True).start()
        self.after(75, self.poll, completed, scope)

    def poll(self, completed, scope):
        try:
            result, notice = completed.get_nowait()
        except Empty:
            self.after(75, self.poll, completed, scope)
            return
        self.job = None
        if self.context()[1] == scope:
            self.notice.set(notice)
            if result and result["status"] == "created":
                self.notice.set("Se pidió la actualización del catálogo privado.")
                self.counter.start_sync()
        self.render()
