"""Vista previa y programación de la balanza elegida en el puesto."""

import os
import sqlite3
import tkinter as tk
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread
from tkinter import filedialog, messagebox, ttk

from mostrador.aura_catalog import AuraError, AuraProduct
from mostrador.aura_jdatagate import DEFAULT_ITEGRA, JDataGate
from mostrador.aura_sync import AuraSync
from mostrador.credentials import CredentialError


TITLE = "Productos y precios de la Aura"
PORTS_BY_STATION = {"NETBOOKCRISTI": "COM4", "NETBOOKIRCHNER": "COM5"}


def record_label(record: AuraProduct | None) -> str:
    if record is None:
        return "—"
    pesos, cents = divmod(record.cents, 100)
    value = f"${pesos:,}".replace(",", ".")
    if cents:
        value += f",{cents:02d}"
    unit = "kg" if record.kind in "PB" else "u."
    return f"{record.name} · {value}/{unit}"


class AuraPanel(tk.Toplevel):
    def __init__(self, parent, catalog, ca_path, refresh_catalog):
        super().__init__(parent)
        self.transient(parent)
        self.title(TITLE)
        self.minsize(670, 410)
        width = min(960, self.winfo_screenwidth() - 45)
        height = min(580, self.winfo_screenheight() - 80)
        self.geometry(f"{width}x{height}")
        self.catalog = catalog
        self.ca_path = ca_path
        self.refresh_catalog = refresh_catalog
        self.results = SimpleQueue()
        self.preview = None
        self.worker = None
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.grab_set()

        content = ttk.Frame(self, padding=14)
        content.pack(fill="both", expand=True)
        settings = ttk.Frame(content)
        settings.pack(fill="x", pady=(0, 8))
        self.port = tk.StringVar(self, PORTS_BY_STATION.get(os.environ.get("COMPUTERNAME", "").upper(), ""))
        self.device = tk.StringVar(self, "01")
        self.itegra = DEFAULT_ITEGRA
        ttk.Label(settings, text="Puerto de la Aura").pack(side="left")
        self.port_entry = ttk.Entry(settings, textvariable=self.port, width=8)
        self.port_entry.pack(side="left", padx=(6, 16))
        ttk.Label(settings, text="N.º de equipo").pack(side="left")
        self.device_entry = ttk.Entry(settings, textvariable=self.device, width=4)
        self.device_entry.pack(side="left", padx=6)
        self.locate_button = ttk.Button(settings, text="Ubicación de iTegra…", command=self.select_itegra)
        self.locate_button.pack(side="right")
        ttk.Label(
            content, text="Usá la Aura libre, en la pantalla de pesaje y con COMUNI → MODO = DATOS por RS-232.",
            wraplength=610,
        ).pack(fill="x", pady=(0, 8))

        tabs = ttk.Notebook(content)
        tabs.pack(fill="both", expand=True)
        self.changes = self.add_table(tabs, "Cambios", (
            ("plu", "PLU", 54), ("action", "Operación", 82), ("name", "Producto en catálogo", 156),
            ("before", "En la Aura", 155), ("after", "A grabar", 155),
        ), "extended", {"name", "before", "after"})
        self.review = self.add_table(tabs, "Para revisar", (
            ("plu", "PLU", 54), ("name", "Producto", 170), ("detail", "Motivo", 355),
        ), "browse", {"name", "detail"})
        self.changes.bind("<<TreeviewSelect>>", self.selection_changed)
        self.port.trace_add("write", self.invalidate)
        self.device.trace_add("write", self.invalidate)

        self.status = ttk.Label(content, text="Compará la memoria de esta Aura con el catálogo vigente.", wraplength=625)
        self.status.pack(fill="x", pady=8)
        actions = ttk.Frame(content)
        actions.pack(fill="x")
        self.compare = ttk.Button(actions, text="Buscar diferencias", command=self.prepare)
        self.compare.pack(side="left")
        self.apply_button = ttk.Button(actions, text="Aplicar cambios seleccionados", command=self.apply, state="disabled")
        self.apply_button.pack(side="left", padx=8)
        self.close_button = ttk.Button(actions, text="Cerrar", command=self.close)
        self.close_button.pack(side="right")
        self.port_entry.focus_set()

    def add_table(self, tabs, name, columns, selectmode, stretch):
        frame = ttk.Frame(tabs)
        tabs.add(frame, text=name)
        grid = ttk.Treeview(frame, columns=[key for key, _, _ in columns], show="headings", selectmode=selectmode)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=grid.yview)
        grid.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        grid.pack(side="left", fill="both", expand=True)
        for key, heading, width in columns:
            grid.heading(key, text=heading)
            grid.column(key, width=width, minwidth=45, stretch=key in stretch, anchor="w")
        return grid

    def select_itegra(self):
        folder = filedialog.askdirectory(parent=self, title="Elegir la carpeta de iTegra")
        if folder:
            self.itegra = Path(folder)
            self.invalidate()

    def invalidate(self, *_):
        self.preview = None
        self.changes.delete(*self.changes.get_children())
        self.review.delete(*self.review.get_children())
        self.selection_changed()

    def selection_changed(self, _event=None):
        ready = self.worker is None and self.preview is not None and bool(self.changes.selection())
        self.apply_button.configure(state="normal" if ready else "disabled")

    def prepare(self):
        self.invalidate()
        try:
            device = self.device.get().strip()
            if not device.isascii() or not device.isdecimal():
                raise AuraError("Indicá el número de equipo que figura en la Aura.")
            port = self.port.get().strip()
            transport = JDataGate(self.itegra, port, int(device), self.catalog.path.parent / "balanzas")
            self.sync = AuraSync(self.catalog, self.ca_path, transport)
        except (OSError, ValueError) as exc:
            messagebox.showerror(TITLE, str(exc), parent=self)
            return
        self.start(self.sync.prepare, self.show_preview, "Leyendo la Aura. La lectura completa puede tardar varios minutos.")

    def show_preview(self, preview):
        self.preview = preview
        for change in preview.plan.changes:
            self.changes.insert("", "end", iid=str(change.plu), values=(
                change.plu, change.action, change.name, record_label(change.before), record_label(change.after),
            ))
        for plu, name, detail in preview.plan.review:
            self.review.insert("", "end", values=(plu or "—", name, detail))
        upserts = [str(change.plu) for change in preview.plan.changes if change.after is not None]
        self.changes.selection_set(upserts)
        self.selection_changed()
        changes = len(preview.plan.changes)
        review = len(preview.plan.review)
        self.status.configure(text=f"{changes} cambios y {review} fichas para revisar. "
                              "Elegí los renglones por aplicar. Los retiros se seleccionan de forma explícita."
                              if changes else f"La lectura no encontró cambios para aplicar. Fichas para revisar: {review}.")

    def apply(self):
        preview = self.preview
        selected = {int(item) for item in self.changes.selection()}
        if preview is None or not selected:
            return
        retirements = sum(change.after is None and change.plu in selected for change in preview.plan.changes)
        detail = f"\nRetirar PLU de la memoria: {retirements}." if retirements else ""
        if not messagebox.askokcancel(
            TITLE,
            f"Aplicar {len(selected)} cambios en COM{self.sync.transport.port}, equipo {self.sync.transport.device:02d}."
            f"{detail}\n\nConfirmá que es la balanza elegida y que está fuera de una venta.",
            parent=self,
        ):
            return
        self.invalidate()
        self.start(lambda: self.sync.apply(preview, selected), self.show_result,
                   "Respaldando, aplicando y releyendo la Aura. Mantené el cable conectado.")

    def show_result(self, result):
        pending = ", ".join(str(plu) for plu in result.pending)
        message = ("1 cambio confirmado por relectura." if result.verified == 1
                   else f"{result.verified} cambios confirmados por relectura.")
        if pending:
            message += f" Pendientes de verificar: {pending}."
        self.status.configure(text=message)
        if result.warning:
            messagebox.showwarning(TITLE, f"{message}\n\n{result.warning}", parent=self)

    def start(self, run, on_result, message):
        self.status.configure(text=message)
        controls = (self.port_entry, self.device_entry, self.locate_button, self.compare, self.close_button)
        for control in controls:
            control.state(["disabled"])

        def work():
            try:
                self.results.put((True, run()))
            except (CredentialError, OSError, sqlite3.Error, ValueError) as exc:
                self.results.put((False, str(exc)))

        self.worker = Thread(target=work, name="mostral-aura")
        self.worker.start()
        self.after(100, self.poll, on_result, controls)

    def poll(self, on_result, controls):
        try:
            success, result = self.results.get_nowait()
        except Empty:
            self.after(100, self.poll, on_result, controls)
            return
        self.worker = None
        for control in controls:
            control.state(["!disabled"])
        self.refresh_catalog()
        if success:
            on_result(result)
        else:
            self.status.configure(text="La operación quedó sin confirmar. Buscá diferencias antes de reintentar.")
            messagebox.showerror(TITLE, result, parent=self)

    def close(self):
        if self.worker is None:
            self.destroy()
