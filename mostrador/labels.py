"""Preparación local de etiquetas de góndola."""

import sqlite3
import tkinter as tk
from datetime import datetime
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

from mostrador.catalog import CatalogError, format_price
from mostrador.label_art import DEFAULT_HEIGHT_MM, DEFAULT_WIDTH_MM, export_label_bundle, render_label
from mostrador.windows_print import print_label_batch


class LabelWindow(tk.Toplevel):
    def __init__(self, parent, catalog, *, print_connection, on_queue_changed=None):
        super().__init__(parent)
        self.title("Etiquetas de góndola")
        self.transient(parent)
        self.minsize(680, 420)
        width = min(930, self.winfo_screenwidth() - 40)
        height = min(500, self.winfo_screenheight() - 90)
        self.geometry(f"{width}x{height}")
        self.catalog = catalog
        self.on_queue_changed = on_queue_changed
        self.print_connection = print_connection
        self.rows = {}
        self.image = None
        self.print_job = None
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.copies = tk.StringVar(self, "1")
        self.width_mm = tk.StringVar(self, str(DEFAULT_WIDTH_MM))
        self.height_mm = tk.StringVar(self, str(DEFAULT_HEIGHT_MM))

        frame = ttk.Frame(self, padding=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=2)
        frame.columnconfigure(1, weight=1)
        frame.rowconfigure(1, weight=1)
        ttk.Label(frame, text="Etiquetas de góndola", style="Title.TLabel").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 12))

        list_area = ttk.Frame(frame)
        list_area.grid(row=1, column=0, sticky="nsew", padx=(0, 16))
        list_area.columnconfigure(0, weight=1)
        list_area.rowconfigure(0, weight=1)
        columns = (("name", "Producto", 160), ("reason", "Motivo", 118),
                   ("before", "Anterior", 75), ("price", "Actual", 80), ("copies", "Copias", 60))
        self.table = ttk.Treeview(list_area, columns=[column[0] for column in columns], show="headings", selectmode="browse")
        for key, title, width in columns:
            self.table.heading(key, text=title, anchor="w")
            self.table.column(key, width=width, minwidth=44, stretch=key == "name")
        self.table.grid(row=0, column=0, sticky="nsew")
        self.table.bind("<<TreeviewSelect>>", self.select_item)
        bar = ttk.Scrollbar(list_area, orient="vertical", command=self.table.yview)
        bar.grid(row=0, column=1, sticky="ns")
        self.table.configure(yscrollcommand=bar.set)

        quantity = ttk.Frame(list_area, padding=(0, 10, 0, 0))
        quantity.grid(row=1, column=0, sticky="w")
        ttk.Label(quantity, text="Copias del producto").pack(side="left")
        spin = ttk.Spinbox(quantity, from_=0, to=999, width=5, textvariable=self.copies)
        spin.pack(side="left", padx=7)
        spin.bind("<Return>", self.save_copies)
        ttk.Button(quantity, text="Guardar cantidad", command=self.save_copies).pack(side="left")

        pane = ttk.Frame(frame)
        pane.grid(row=1, column=1, sticky="nsew")
        pane.columnconfigure(0, weight=1)
        pane.rowconfigure(2, weight=1)
        ttk.Label(pane, text="Vista previa").grid(row=0, sticky="w")
        roll = ttk.Frame(pane)
        roll.grid(row=1, sticky="w", pady=(5, 8))
        ttk.Label(roll, text="Ancho × alto").pack(side="left", padx=(0, 6))
        ttk.Spinbox(roll, from_=20, to=72, width=4, textvariable=self.width_mm).pack(side="left")
        ttk.Label(roll, text="×").pack(side="left", padx=4)
        ttk.Spinbox(roll, from_=10, to=170, width=4, textvariable=self.height_mm).pack(side="left")
        ttk.Label(roll, text="mm").pack(side="left", padx=4)
        self.canvas = tk.Canvas(pane, width=250, height=170, background="#e7ebe8", highlightthickness=0)
        self.canvas.grid(row=2, sticky="nsew")
        self.canvas.bind("<Configure>", self.preview)
        self.warning = ttk.Label(pane, wraplength=270)
        self.warning.grid(row=3, sticky="w", pady=(6, 0))
        for value in (self.width_mm, self.height_mm):
            value.trace_add("write", self.preview)

        self.summary = ttk.Label(frame, padding=(0, 10, 0, 0))
        self.summary.grid(row=2, column=0, sticky="w")
        actions = ttk.Frame(frame)
        actions.grid(row=2, column=1, sticky="e", pady=(10, 0))
        connection = ttk.Frame(actions)
        connection.pack(anchor="e", pady=(0, 5))
        ttk.Label(connection, text="Conexión").pack(side="left", padx=(0, 6))
        self.connection_selector = ttk.Combobox(connection, textvariable=self.print_connection,
            values=("USB", "Bluetooth"), state="readonly", width=10)
        self.connection_selector.pack(side="left")
        buttons = ttk.Frame(actions)
        buttons.pack(anchor="e")
        self.export_button = ttk.Button(buttons, text="Generar etiquetas…", command=self.export_bundle)
        self.export_button.pack(side="left", padx=(0, 6))
        self.print_button = ttk.Button(buttons, text="Imprimir etiquetas", command=self.print_labels)
        self.print_button.pack(side="left")
        self.print_status = ttk.Label(frame, wraplength=620)
        self.print_status.grid(row=3, column=0, columnspan=2, sticky="w", pady=(5, 0))
        self.refresh()

    def refresh(self, preferred=None, *, keep_quantity=False):
        selected = self.table.selection()
        selected_id = str(preferred) if preferred is not None else (selected[0] if selected else None)
        old_row = self.rows.get(selected_id)
        editing = keep_quantity and old_row is not None and self.copies.get() != str(old_row["copies"])
        self.rows = {str(row["id"]): row for row in self.catalog.labels()}
        obsolete = set(self.table.get_children()) - self.rows.keys()
        if obsolete:
            self.table.delete(*obsolete)
        for index, (key, row) in enumerate(self.rows.items()):
            before = format_price(row["previous_price_ars"]) if row["reason"] == "Cambio" else "—"
            values = (row["name"], row["reason"], before, format_price(row["price_ars"]), row["copies"])
            if self.table.exists(key):
                self.table.item(key, values=values)
                self.table.move(key, "", index)
            else:
                self.table.insert("", index, iid=key, values=values)
        selected_id = selected_id if selected_id in self.rows else next(iter(self.rows), None)
        if selected_id:
            if self.table.selection() != (selected_id,):
                self.table.selection_set(selected_id)
            self.table.focus(selected_id)
            self.table.see(selected_id)
        count = sum(row["copies"] for row in self.rows.values())
        summary = f"{len(self.rows)} productos en cola · {count} copias en el lote"
        self.summary.configure(text=summary if self.rows else "Agregá un producto desde el buscador para comenzar.")
        self.export_button.configure(state="normal" if count else "disabled")
        self.print_button.configure(state="normal" if count and self.print_job is None else "disabled")
        if editing and selected == (selected_id,) and self.rows[selected_id]["copies"] == old_row["copies"]:
            self.preview()
        else:
            self.select_item()

    def select_item(self, _event=None):
        selected = self.table.selection()
        self.copies.set(str(self.rows[selected[0]]["copies"]) if selected else "0")
        self.preview()

    def dimensions(self):
        try:
            return int(self.width_mm.get()), int(self.height_mm.get())
        except ValueError as exc:
            raise CatalogError("Ingresá el ancho y alto del rollo en milímetros.") from exc

    def preview(self, *_args):
        self.canvas.delete("all")
        selected = self.table.selection()
        if not selected:
            self.warning.configure(text="")
            return
        row = self.rows[selected[0]]
        try:
            image, overflow = render_label(row, *self.dimensions())
        except CatalogError as exc:
            self.warning.configure(text=str(exc))
            return
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        image = image.convert("L")
        image.thumbnail((max(1, width - 20), max(1, height - 20)), Image.Resampling.LANCZOS)
        self.image = ImageTk.PhotoImage(image, master=self)
        self.canvas.create_image(width // 2, height // 2, image=self.image)
        if row["price_ars"] is None:
            status = "Precio pendiente. Para excluirlo, guardá 0 copias."
        elif overflow:
            status = "El texto excede la etiqueta. Revisá el ancho y el alto."
        elif row["plu"] is None:
            status = "Ficha sin PLU. La etiqueta incluirá precio y unidad."
        else:
            status = ""
        self.warning.configure(text=status)

    def save_copies(self, _event=None):
        selected = self.table.selection()
        if not selected:
            return
        try:
            copies = int(self.copies.get())
            self.catalog.set_label_copies(int(selected[0]), copies)
        except (ValueError, sqlite3.Error) as exc:
            message = str(exc) if isinstance(exc, (CatalogError, sqlite3.Error)) else "Ingresá una cantidad entre 0 y 999."
            messagebox.showerror("Cantidad de etiquetas", message, parent=self)
        else:
            self.refresh()
            if self.on_queue_changed is not None:
                self.on_queue_changed()

    def export_bundle(self):
        selected = filedialog.asksaveasfilename(parent=self, title="Guardar lote de etiquetas", defaultextension=".zip",
            initialfile=f"etiquetas-{datetime.now():%Y%m%d-%H%M%S}.zip", filetypes=[("Lote ZIP", "*.zip")])
        if not selected:
            return
        try:
            export_label_bundle(Path(selected), self.catalog.labels(), *self.dimensions())
        except (OSError, CatalogError, sqlite3.Error) as exc:
            messagebox.showerror("Generar etiquetas", str(exc), parent=self)
        else:
            messagebox.showinfo("Generar etiquetas", "Lote de etiquetas guardado. Las etiquetas siguen en la cola.", parent=self)

    def close(self):
        if self.print_job is None:
            self.destroy()

    def print_labels(self):
        if self.print_job is not None:
            return
        selected = self.table.selection()
        if selected and self.copies.get() != str(self.rows[selected[0]]["copies"]):
            messagebox.showerror("Imprimir etiquetas", "Guardá la cantidad editada antes de imprimir.", parent=self)
            return
        try:
            dimensions = self.dimensions()
            rows = self.catalog.labels()
        except (CatalogError, sqlite3.Error) as exc:
            messagebox.showerror("Imprimir etiquetas", str(exc), parent=self)
            return

        result = self.print_job = SimpleQueue()
        connection = self.print_connection.get()
        self.print_button.configure(state="disabled")
        self.connection_selector.configure(state="disabled")
        self.print_status.configure(text=f"Enviando el lote por {connection}…")

        def worker():
            try:
                receipt = print_label_batch(rows, *dimensions, connection=connection)
            except Exception as exc:
                result.put((None, str(exc)))
            else:
                result.put((receipt, None))

        Thread(target=worker, name="mostrador-print", daemon=False).start()
        self.after(100, self.poll_print)

    def poll_print(self):
        try:
            receipt, error = self.print_job.get_nowait()
        except Empty:
            self.after(100, self.poll_print)
            return
        self.print_job = None
        self.connection_selector.configure(state="readonly")
        self.print_button.configure(state="normal" if any(row["copies"] for row in self.rows.values()) else "disabled")
        if error is not None:
            self.print_status.configure(text="No se completó el envío del lote.")
            messagebox.showerror("Imprimir etiquetas", error, parent=self)
        elif receipt.job_ids:
            if receipt.copies == 1:
                jobs = f"trabajo {receipt.job_ids[0]}"
            else:
                jobs = f"primer trabajo {receipt.job_ids[0]}, último {receipt.job_ids[-1]}"
            self.print_status.configure(text=f"{receipt.copies} etiquetas enviadas a {receipt.printer} · {jobs}.")
        else:
            count = "1 etiqueta" if receipt.copies == 1 else f"{receipt.copies} etiquetas"
            self.print_status.configure(text=f"{receipt.printer} confirmó {count} por Bluetooth.")
