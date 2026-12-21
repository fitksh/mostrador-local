"""Pagos a proveedores y gastos del local."""
import json
import sqlite3
import tkinter as tk
from datetime import datetime, timezone
from decimal import Decimal
from tkinter import messagebox, ttk

from mostrador.amount_input import amount_entry, group_thousands
from mostrador.cart import CartError, money
from mostrador.supplier_payments import METHODS, TYPES, fields, key
from mostrador.window_placement import CenteredDialog


class PaymentDialog(CenteredDialog):
    def __init__(self, parent, queue, shift, session, item=None):
        """Con `item` corrige ese pago, de cualquier turno. Sin él registra uno nuevo."""
        self.queue, self.shift, self.session, self.item = queue, shift, session, item
        super().__init__(parent, "Corregir pago" if item else "Pago a proveedor")

    def body(self, parent):
        self.items, _ = self.queue.cached()
        self.search = tk.StringVar(self)
        self.local = tk.BooleanVar(self)
        ttk.Label(parent, text="Buscá por nombre o alias y elegí el proveedor").grid(row=0, columnspan=2, sticky="w")
        entry = ttk.Entry(parent, textvariable=self.search, width=38)
        entry.grid(row=1, column=0, sticky="ew", pady=4)
        ttk.Button(parent, text="+ Nuevo proveedor", command=self.add).grid(row=1, column=1)
        self.matches = tk.Listbox(parent, height=5, exportselection=False)
        self.matches.grid(row=2, columnspan=2, sticky="ew")
        self.search.trace_add("write", self.filter)
        self.filter()
        ttk.Checkbutton(parent, variable=self.local, text="Gasto del local (sin proveedor)",
                        command=self.filter).grid(row=3, columnspan=2, sticky="w", pady=6)
        self.inputs = []
        for row, (label, choices) in enumerate((
            ("Importe $", None), ("Comprobante", TYPES), ("Medio de pago", METHODS),
            ("Número de comprobante (opcional)", None), ("Detalle (opcional)", None)
        ), 4):
            ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w")
            field = (ttk.Combobox(parent, values=list(choices), state="readonly", width=24)
                     if choices else ttk.Entry(parent))
            field.grid(row=row, column=1, pady=4, sticky="ew")
            self.inputs.append(field)
        amount_entry(self.inputs[0])
        if self.item:
            self.fill(parent)
        return entry

    def fill(self, parent):
        item = self.item
        supplier = item["supplier_id"]
        if supplier is None:
            self.local.set(True)
            self.filter()
        else:
            if all(i["id"] != supplier for i in self.items):
                # El proveedor pudo archivarse después del pago.
                self.items.append(dict(id=supplier, name=item["name"], alias=None))
            self.search.set(item["name"])
            self.matches.selection_set(next(j for j, i in enumerate(self.visible) if i["id"] == supplier))
        detail = "" if supplier is None and item["description"] == "Gasto del local" else item["description"]
        self.inputs[0].insert(0, group_thousands(str(int(Decimal(item["amount"])))))
        self.inputs[1].current(list(TYPES.values()).index(item["expense_type"]))
        self.inputs[2].current(list(METHODS.values()).index(item["payment_method"]))
        self.inputs[3].insert(0, item["receipt_number"] or "")
        self.inputs[4].insert(0, detail[:200])
        if item["shift_id"] != self.shift:
            ttk.Label(parent, text="La caja de ese turno ya cerró: se corrige el egreso y el arqueo queda como se confirmó.",
                      wraplength=440).grid(row=9, columnspan=2, sticky="w", pady=(6, 0))

    def buttonbox(self):
        bar = ttk.Frame(self, padding=8)
        bar.pack(fill="x")
        ttk.Button(bar, text="Cancelar", command=self.cancel).pack(side="left")
        ttk.Button(bar, text="Guardar corrección" if self.item else "Registrar pago", command=self.ok).pack(side="right")
        self.bind("<Escape>", self.cancel)

    def filter(self, *_):
        term = key(self.search.get())
        self.visible = [i for i in self.items if not self.local.get() and
                        term in key(i["name"] + " " + (i["alias"] or ""))]
        self.matches.delete(0, "end")
        for item in self.visible:
            self.matches.insert("end", item["name"] + (" · " + item["alias"] if item["alias"] else ""))

    def check_session(self):
        if self.parent.session != self.session or self.session.info.expires_at <= datetime.now(timezone.utc):
            raise CartError("Cambió la sesión. Volvé a abrir Caja.")

    def add(self):
        name = self.search.get().strip()
        if not name:
            messagebox.showinfo("Nuevo proveedor", "Escribí el nombre en el buscador.", parent=self)
            return
        if not messagebox.askyesno("Nuevo proveedor", f"¿Registrar a {name} en ArcaDyS?", parent=self):
            return
        try:
            self.check_session()
            uid = self.queue.new_supplier(name)
            self.items, _ = self.queue.cached()
            self.local.set(False)
            self.search.set(name)
            self.matches.selection_set(next(j for j, i in enumerate(self.visible) if i["id"] == uid))
        except (CartError, sqlite3.Error) as error:
            messagebox.showerror("Nuevo proveedor", str(error), parent=self)

    def validate(self):
        try:
            self.check_session()
            choice = self.matches.curselection()
            if not choice and not self.local.get():
                raise CartError("Elegí un proveedor o marcá Gasto del local.")
            item = None if self.local.get() else self.visible[choice[0]]
            data = fields(item["id"] if item else None, *(i.get() for i in self.inputs))
            if self.item:
                self.result = self.queue.stage("correct_payment", shift_id=self.item["shift_id"],
                                               payment_id=self.item["payment_id"], **data)
            else:
                self.result = self.queue.stage("supplier_payment", shift_id=self.shift, **data)
            return True
        except (CartError, sqlite3.Error) as error:
            messagebox.showerror(self.title(), str(error), parent=self)
            return False


class PaymentHistory(CenteredDialog):
    """Pagos de todos los turnos con conexión, o los del turno guardado sin ella.

    El resultado es ("correct", pago), ("more", cursor) o ("saved", None).
    """

    def __init__(self, parent, queue, shift, history=None):
        self.queue, self.shift, self.history = queue, shift, history
        super().__init__(parent, "Pagos y operaciones pendientes")

    def body(self, parent):
        self.rows = []
        self.listing = tk.Listbox(parent, width=95, height=16)
        bar = ttk.Scrollbar(parent, command=self.listing.yview)
        across = ttk.Scrollbar(parent, orient="horizontal", command=self.listing.xview)
        self.listing.configure(yscrollcommand=bar.set, xscrollcommand=across.set)
        self.listing.grid(row=0, column=0, sticky="nsew")
        bar.grid(row=0, column=1, sticky="ns")
        across.grid(row=1, column=0, sticky="ew")
        suppliers, state = self.queue.cached()
        names = {item["id"]: item["name"] for item in suppliers}
        methods = {value: label for label, value in METHODS.items()}
        documents = {value: label.split()[0] for label, value in TYPES.items()}
        for uid, kind, payload, problem, status, attempts in self.queue.pending():
            cmd = json.loads(payload)
            title = cmd.get("name", "Anulación")
            if kind in ("supplier_payment", "correct_payment"):
                supplier = names.get(cmd["supplier_id"], "Gasto del local" if not cmd["supplier_id"] else "Proveedor")
                title = (f"{supplier} · {money(Decimal(cmd['amount']))} · {documents[cmd['expense_type']]} · "
                         f"{methods[cmd['payment_method']]}")
                if kind == "correct_payment":
                    title = "Corrección · " + title
                elif status == "pending" and not attempts and cmd["shift_id"] == self.shift:
                    status = "unsent"
            self.listing.insert("end", f"{title} · {problem or 'Pendiente de envío'} · {uid[:8]}")
            self.rows.append((status, uid, None))
        if self.history:
            items = self.history["items"]
        else:
            items = [{"shift_id": self.shift} | row for row in reversed(state["items"])] if self.shift and state.get("shift_id") == self.shift else []
        for row in items:
            at = datetime.fromisoformat(row["occurred_at"]).astimezone()
            title = (f"{at:%d/%m/%Y %H:%M} · {row['name']} · {money(Decimal(row['amount']))} · "
                     f"{documents[row['expense_type']]} · {methods[row['payment_method']]}")
            self.listing.insert("end", title if row["active"] else "Anulado · " + title)
            self.rows.append(("active" if row["active"] else "void", row["payment_id"], row))
        note = ("Cualquier pago se puede corregir o anular, aunque la caja de ese día ya esté cerrada." if self.history
                else "Sin conexión se ven sólo los pagos del turno. Los anteriores aparecen al volver la red.")
        ttk.Label(parent, text=note).grid(row=2, column=0, sticky="w", pady=(6, 0))
        return self.listing

    def buttonbox(self):
        bar = ttk.Frame(self, padding=8)
        bar.pack(fill="x")
        ttk.Button(bar, text="Volver", command=self.cancel).pack(side="left")
        if self.history and self.history["next_cursor"]:
            ttk.Button(bar, text="Ver más antiguos", command=self.more).pack(side="left", padx=8)
        ttk.Button(bar, text="Anular pago o descartar rechazo", command=self.ok).pack(side="right")
        ttk.Button(bar, text="Corregir pago…", command=self.correct).pack(side="right", padx=8)
        self.bind("<Escape>", self.cancel)

    def more(self):
        self.result = ("more", self.history["next_cursor"])
        self.cancel()

    def correct(self):
        if not self.listing.curselection():
            return
        index, = self.listing.curselection()
        state, _, item = self.rows[index]
        if state != "active":
            messagebox.showinfo("Pagos", "Elegí un pago vigente y ya confirmado por ArcaDyS.", parent=self)
            return
        if "supplier_id" not in item:  # Copia local anterior a esta versión.
            messagebox.showinfo("Pagos", "Conectate a ArcaDyS para actualizar los pagos.", parent=self)
            return
        self.result = ("correct", item)
        self.cancel()

    def validate(self):
        if not self.listing.curselection():
            return False
        index, = self.listing.curselection()
        state, uid, item = self.rows[index]
        if state not in ("active", "review", "unsent"):
            messagebox.showinfo("Pagos", "Solo se pueden anular pagos confirmados vigentes.", parent=self)
            return False
        question = {"review": "¿Descartar este rechazo ya revisado?",
                    "unsent": "¿Cancelar este pago antes de enviarlo?",
                    "active": "¿Anular el egreso y su retiro si fue en efectivo?"}[state]
        if item and item["shift_id"] != self.shift:
            question = "¿Anular el egreso? La caja de ese turno ya cerró y su arqueo no cambia."
        if not messagebox.askyesno("Pagos", question + "\n" + self.listing.get(index), parent=self):
            return False
        try:
            if not self.parent.session or str(self.parent.session.info.operator_id) != self.queue.scope[2]:
                raise CartError("Volvé a ingresar.")
            if state == "review":
                self.queue.discard(uid)
            elif state == "unsent":
                self.queue.cancel_unsent(uid, self.shift)
            else:
                self.queue.stage("void_payment", shift_id=item["shift_id"], payment_id=uid)
            self.result = ("saved", None)
            return True
        except (sqlite3.Error, CartError) as error:
            messagebox.showerror("Pagos", str(error), parent=self)
            return False
