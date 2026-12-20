"""Preparación local de etiquetas de góndola."""

import json
import sqlite3
import tkinter as tk
from datetime import datetime
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

from mostrador.window_placement import center_window
from mostrador.catalog import CatalogError, format_price
from mostrador.label_art import DEFAULT_HEIGHT_MM, DEFAULT_WIDTH_MM, export_label_bundle, render_label, validate_roll
from mostrador.windows_print import print_label_batch


def label_station_config(path: Path) -> bool:
    try:
        config = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return False
    return isinstance(config, dict) and config.get("encargado") is True


class LabelWindow(tk.Toplevel):
    def __init__(self, parent, catalog, *, print_connection, on_queue_changed=None):
        super().__init__(parent)
        self.withdraw()
        self.title("Etiquetas de góndola")
        self.transient(parent)
        self.minsize(680, 430)
        width = min(970, self.winfo_screenwidth() - 32)
        height = min(560, max(430, self.winfo_screenheight() - 100))
        self.catalog = catalog
        self.on_queue_changed = on_queue_changed
        self.print_connection = print_connection
        self.batch = {}
        self.matches = {}
        self.editor_target = None
        self.image = None
        self.print_job = None
        self.query = tk.StringVar(self)
        self.copies = tk.StringVar(self)
        self.width_mm = tk.StringVar(self, str(DEFAULT_WIDTH_MM))
        self.height_mm = tk.StringVar(self, str(DEFAULT_HEIGHT_MM))
        self.protocol("WM_DELETE_WINDOW", self.close)

        style = ttk.Style(self)
        style.configure("Labels.TNotebook.Tab", padding=(12, 7), font=("Segoe UI", 10, "bold"))
        style.configure("Batch.TLabel", font=("Segoe UI", 11, "bold"), foreground="#203d34")
        frame = ttk.Frame(self, padding=16)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(1, weight=1)
        ttk.Label(frame, text="Etiquetas de góndola", style="Title.TLabel").grid(
            row=0, column=0, columnspan=2, sticky="w", pady=(0, 12),
        )

        work = ttk.Frame(frame)
        work.grid(row=1, column=0, sticky="nsew", padx=(0, 12))
        work.columnconfigure(0, weight=1)
        work.rowconfigure(0, weight=1)
        self.notebook = ttk.Notebook(work, style="Labels.TNotebook")
        self.notebook.grid(row=0, sticky="nsew")
        self.batch_tab = ttk.Frame(self.notebook, padding=8)
        self.search_tab = ttk.Frame(self.notebook, padding=8)
        self.notebook.add(self.batch_tab, text="Por imprimir (0)")
        self.notebook.add(self.search_tab, text="Buscar productos")
        self.notebook.enable_traversal()

        self.batch_table = self.make_table(self.batch_tab, 0, (
            ("name", "Producto", 220, "w"), ("price", "Precio", 98, "e"), ("copies", "Copias", 58, "center"),
        ))
        self.batch_empty = ttk.Button(self.batch_tab, text="Lote vacío · Buscar productos", command=self.focus_search)
        self.batch_empty.grid(row=0, column=0)

        search_bar = ttk.Frame(self.search_tab)
        search_bar.grid(row=0, columnspan=2, sticky="ew", pady=(0, 6))
        search_bar.columnconfigure(1, weight=1)
        ttk.Label(search_bar, text="Buscar").grid(row=0, column=0, padx=(0, 6))
        self.search = ttk.Entry(search_bar, textvariable=self.query, font=("Segoe UI", 11))
        self.search.grid(row=0, column=1, sticky="ew", ipady=2)
        ttk.Button(search_bar, text="Limpiar", command=self.clear_search).grid(row=0, column=2, padx=(6, 0))
        ttk.Label(search_bar, text="Nombre, presentación o código de barras").grid(
            row=1, column=0, columnspan=3, sticky="w", pady=(4, 0),
        )
        self.search_table = self.make_table(self.search_tab, 1, (
            ("name", "Producto", 236, "w"), ("price", "Precio", 98, "e"),
            ("copies", "Copias", 58, "center"),
        ))
        self.search_empty = ttk.Label(self.search_tab, text="Sin productos para esta búsqueda.")
        self.search_empty.grid(row=1, column=0)

        quantity = ttk.Frame(work, padding=(0, 9, 0, 0))
        quantity.grid(row=1, sticky="ew")
        ttk.Label(quantity, text="Copias").pack(side="left")
        self.quantity = ttk.Spinbox(quantity, from_=0, to=999, width=5, textvariable=self.copies)
        self.quantity.pack(side="left", padx=6)
        self.quantity.bind("<Return>", self.save_copies)
        self.save_button = ttk.Button(quantity, text="Agregar al lote", command=self.save_copies)
        self.save_button.pack(side="left")
        self.remove_button = ttk.Button(quantity, text="Quitar del lote", command=self.remove_or_resolve)
        self.remove_button.pack(side="left", padx=(6, 0))

        pane = ttk.Frame(frame, padding=(6, 0, 0, 0))
        pane.grid(row=1, column=1, sticky="nsew")
        pane.columnconfigure(0, weight=1)
        pane.rowconfigure(2, weight=1)
        ttk.Label(pane, text="Vista previa", style="Batch.TLabel").grid(row=0, sticky="w")
        roll = ttk.Frame(pane)
        roll.grid(row=1, sticky="w", pady=(6, 8))
        ttk.Label(roll, text="Ancho × alto").pack(side="left", padx=(0, 6))
        ttk.Spinbox(roll, from_=20, to=72, width=4, textvariable=self.width_mm).pack(side="left")
        ttk.Label(roll, text="×").pack(side="left", padx=4)
        ttk.Spinbox(roll, from_=10, to=170, width=4, textvariable=self.height_mm).pack(side="left")
        ttk.Label(roll, text="mm").pack(side="left", padx=4)
        self.canvas = tk.Canvas(pane, width=260, height=130, background="#e7ebe8", highlightthickness=0)
        self.canvas.grid(row=2, sticky="nsew")
        self.canvas.bind("<Configure>", self.preview)
        self.warning = ttk.Label(pane, wraplength=260)
        self.warning.grid(row=3, sticky="w", pady=(6, 0))

        ttk.Separator(frame).grid(row=2, column=0, columnspan=2, sticky="ew", pady=(12, 8))
        footer = ttk.Frame(frame)
        footer.grid(row=3, column=0, columnspan=2, sticky="ew")
        self.summary = ttk.Label(footer, style="Batch.TLabel")
        self.summary.pack(side="left", padx=(0, 8))
        self.print_button = ttk.Button(footer, text="Imprimir etiquetas", command=self.print_labels)
        self.print_button.pack(side="right")
        self.export_button = ttk.Button(footer, text="Exportar ZIP…", command=self.export_bundle)
        self.export_button.pack(side="right", padx=(0, 6))
        self.connection_selector = ttk.Combobox(footer, textvariable=self.print_connection,
            values=("USB", "Bluetooth"), state="readonly", width=9)
        self.connection_selector.pack(side="right", padx=(0, 8))
        ttk.Label(footer, text="Conexión").pack(side="right", padx=(0, 4))
        self.print_status = ttk.Label(frame, wraplength=620)
        self.print_status.grid(row=4, column=0, columnspan=2, sticky="w", pady=(5, 0))

        self.notebook.bind("<<NotebookTabChanged>>", self.select_item)
        self.bind("<Control-f>", self.focus_search)
        self.search.bind("<Escape>", self.clear_search)
        self.search.bind("<Down>", self.focus_search_results)
        self.query.trace_add("write", self.update_search)
        for value in (self.width_mm, self.height_mm):
            value.trace_add("write", self.preview)
        self.refresh()
        center_window(self, size=(width, height))
        self.deiconify()
        if self.batch:
            self.batch_table.focus_set()
        else:
            self.focus_search()

    def make_table(self, parent, row, columns):
        parent.columnconfigure(0, weight=1)
        parent.rowconfigure(row, weight=1)
        table = ttk.Treeview(parent, columns=[column[0] for column in columns], show="headings", selectmode="browse")
        for key, title, width, anchor in columns:
            table.heading(key, text=title, anchor=anchor)
            table.column(key, width=width, minwidth=94 if key == "name" else width, stretch=key == "name", anchor=anchor)
        table.grid(row=row, column=0, sticky="nsew")
        bar = ttk.Scrollbar(parent, orient="vertical", command=table.yview)
        bar.grid(row=row, column=1, sticky="ns")
        table.configure(yscrollcommand=bar.set)
        table.bind("<<TreeviewSelect>>", self.select_item)
        return table

    @staticmethod
    def update_table(table, values):
        selected = table.selection()
        obsolete = set(table.get_children()) - values.keys()
        if obsolete:
            table.delete(*obsolete)
        for index, (item, row) in enumerate(values.items()):
            if table.exists(item):
                table.item(item, values=row)
                table.move(item, "", index)
            else:
                table.insert("", index, iid=item, values=row)
        if values and (not selected or selected[0] not in values):
            first = next(iter(values))
            table.selection_set(first)
            table.focus(first)
            table.see(first)

    def refresh(self):
        self.batch = {str(row["id"]): row for row in self.catalog.labels() if row["copies"] > 0}
        self.notebook.tab(self.batch_tab, text=f"Por imprimir ({len(self.batch)})")
        self.update_table(self.batch_table, {
            item: (row["name"], format_price(row["price_ars"]), f"Revisar · {row['copies']}" if row["batch_id"] else row["copies"])
            for item, row in self.batch.items()
        })
        if self.batch:
            self.batch_empty.grid_remove()
        else:
            self.batch_empty.grid()
        self.update_search()
        self.summary.configure(text=self.describe_batch(self.batch.values()) if self.batch else "Lote vacío")

    @staticmethod
    def describe_batch(rows):
        count = len(rows)
        copies = sum(row["copies"] for row in rows)
        products = "1 producto" if count == 1 else f"{count} productos"
        labels = "1 etiqueta" if copies == 1 else f"{copies} etiquetas"
        return f"{products} · {labels}"

    def update_search(self, *_args):
        self.matches = {str(row["id"]): row for row in self.catalog.search(self.query.get()[:240]) if row["active"]}
        self.update_table(self.search_table, {
            item: (row["name"], format_price(row["price_ars"]),
                   self.batch[item]["copies"] if item in self.batch else "—") for item, row in self.matches.items()
        })
        if self.matches:
            self.search_empty.grid_remove()
        else:
            self.search_empty.grid()
        self.select_item()

    def focus_search(self, _event=None):
        self.notebook.select(self.search_tab)
        self.search.focus_set()
        self.search.selection_range(0, "end")
        return "break"

    def clear_search(self, _event=None):
        self.query.set("")
        self.search.focus_set()
        return "break"

    def focus_search_results(self, _event=None):
        if self.search_table.selection():
            self.search_table.focus_set()
        return "break"

    def selected_row(self):
        if self.notebook.select() == str(self.batch_tab):
            selection = self.batch_table.selection()
            return self.batch.get(selection[0]) if selection else None
        selection = self.search_table.selection()
        return self.matches.get(selection[0]) if selection else None

    def select_item(self, _event=None):
        row = self.selected_row()
        pending = self.batch.get(str(row["id"])) if row is not None else None
        saved = pending["copies"] if pending is not None else 0
        target = (row["id"], saved) if row is not None else None
        if target != self.editor_target:
            self.editor_target = target
            self.copies.set(str(saved or 1) if target else "")
        self.save_button.configure(text="Guardar copias" if saved else "Agregar al lote")
        self.update_actions()
        self.preview()

    def update_actions(self):
        idle = self.print_job is None
        row = self.selected_row()
        pending = self.batch.get(str(row["id"])) if row is not None else None
        uncertain = pending is not None and pending["batch_id"] is not None
        enabled = self.catalog.labels_enabled()
        may_edit = idle and enabled and row is not None and not uncertain and (pending or row["price_ars"] is not None)
        self.quantity.configure(state="normal" if may_edit else "disabled")
        self.save_button.configure(state="normal" if may_edit else "disabled")
        self.remove_button.configure(text="Revisar envío…" if uncertain else "Quitar del lote",
                                     state="normal" if idle and pending else "disabled")
        self.connection_selector.configure(state="readonly" if idle else "disabled")
        ready = idle and any(row["batch_id"] is None for row in self.batch.values())
        self.print_button.configure(state="normal" if ready else "disabled")
        self.export_button.configure(state="normal" if ready else "disabled")

    def dimensions(self):
        try:
            size = int(self.width_mm.get()), int(self.height_mm.get())
        except ValueError as exc:
            raise CatalogError("Ingresá el ancho y alto del rollo en milímetros.") from exc
        validate_roll(*size)
        return size

    def preview(self, *_args):
        self.canvas.delete("all")
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        row = self.selected_row()
        if row is None:
            self.warning.configure(text="")
            self.canvas.create_text(width // 2, height // 2, width=200, justify="center", fill="#42564d",
                                    text="Seleccioná un producto para ver su etiqueta.")
            return
        try:
            image, overflow = render_label(row, *self.dimensions())
        except CatalogError as exc:
            self.warning.configure(text=str(exc))
            return
        image = image.convert("L")
        image.thumbnail((max(1, width - 18), max(1, height - 18)), Image.Resampling.LANCZOS)
        self.image = ImageTk.PhotoImage(image, master=self)
        self.canvas.create_image(width // 2, height // 2, image=self.image)
        pending = self.batch.get(str(row["id"]))
        if pending is not None and pending["batch_id"] is not None:
            status = "Revisá las etiquetas que salieron antes de volver a enviarlas."
        elif row["price_ars"] is None:
            status = "Precio pendiente."
            if pending is not None:
                status += " Quitá este producto del lote antes de imprimir."
        elif overflow:
            status = "El texto excede la etiqueta. Revisá el ancho y el alto."
        elif pending is not None and pending["reason"] == "Cambio":
            status = f"Precio anterior {format_price(pending['previous_price_ars'])}"
        else:
            status = ""
        self.warning.configure(text=status)

    def save_copies(self, _event=None):
        try:
            copies = int(self.copies.get())
        except ValueError:
            messagebox.showerror("Cantidad de etiquetas", "Ingresá una cantidad entre 0 y 999.", parent=self)
        else:
            self.change_copies(copies)
        return "break"

    def change_copies(self, copies):
        row = self.selected_row()
        if row is None or self.print_job is not None:
            return
        try:
            self.catalog.set_label_copies(row["id"], copies)
        except (CatalogError, sqlite3.Error) as exc:
            messagebox.showerror("Cantidad de etiquetas", str(exc), parent=self)
        else:
            self.editor_target = None
            self.refresh()
            if self.on_queue_changed is not None:
                self.on_queue_changed()

    def remove_or_resolve(self):
        row = self.selected_row()
        pending = self.batch.get(str(row["id"])) if row is not None else None
        if pending is None or self.print_job is not None:
            return
        if pending["batch_id"] is None:
            self.change_copies(0)
            return
        copies = "1 copia" if pending["copies"] == 1 else f"{pending['copies']} copias"
        reprint = messagebox.askyesnocancel(
            "Revisar envío de etiquetas",
            f"Mostral no confirmó {copies} de este producto. Comprobá en el rollo si alguna salió.\n\n"
            "¿Quedaron etiquetas sin imprimir?\n\nSí: volver a habilitar el renglón y ajustar las copias."
            "\nNo: retirar el renglón del lote.", default=messagebox.CANCEL, parent=self,
        )
        if reprint is None:
            return
        try:
            self.catalog.resolve_label(pending["id"], pending["batch_id"], reprint=reprint)
        except (CatalogError, sqlite3.Error) as exc:
            messagebox.showerror("Revisar envío de etiquetas", str(exc), parent=self)
        self.refresh()
        if self.on_queue_changed is not None:
            self.on_queue_changed()

    def saved_batch(self):
        if self.editor_target is not None and self.copies.get() != str(self.editor_target[1] or 1):
            raise CatalogError("Guardá la cantidad editada antes de continuar.")
        size = self.dimensions()
        self.refresh()
        return tuple(row for row in self.batch.values() if row["batch_id"] is None), size

    def export_bundle(self):
        title = "Exportar etiquetas"
        try:
            rows, size = self.saved_batch()
        except (CatalogError, sqlite3.Error) as exc:
            messagebox.showerror(title, str(exc), parent=self)
            return
        selected = filedialog.asksaveasfilename(parent=self, title="Guardar lote de etiquetas", defaultextension=".zip",
            initialfile=f"etiquetas-{datetime.now():%Y%m%d-%H%M%S}.zip", filetypes=[("Lote ZIP", "*.zip")])
        if selected and rows:
            try:
                export_label_bundle(Path(selected), rows, *size)
            except (OSError, CatalogError) as exc:
                messagebox.showerror(title, str(exc), parent=self)
            else:
                messagebox.showinfo(title, "Guardé el ZIP. Las etiquetas siguen en el lote.", parent=self)

    def close(self):
        if self.print_job is None:
            self.destroy()

    def print_labels(self):
        if self.print_job is not None:
            return
        try:
            rows, dimensions = self.saved_batch()
        except (CatalogError, sqlite3.Error) as exc:
            messagebox.showerror("Imprimir etiquetas", str(exc), parent=self)
            return
        if not rows:
            self.refresh()
            return
        if any(row["price_ars"] is None for row in rows):
            messagebox.showerror("Imprimir etiquetas", "Quitá del lote los productos con precio pendiente.", parent=self)
            return
        connection = self.print_connection.get()
        width, height = dimensions
        self.notebook.select(self.batch_tab)
        if not messagebox.askokcancel("Imprimir etiquetas",
            f"{self.describe_batch(rows)}\n{width} × {height} mm por {connection}",
            default=messagebox.CANCEL, parent=self):
            return

        try:
            batch_id = self.catalog.claim_labels(rows)
        except (CatalogError, sqlite3.Error) as exc:
            self.refresh()
            messagebox.showerror("Imprimir etiquetas", str(exc), parent=self)
            return
        result = self.print_job = SimpleQueue()
        self.update_actions()
        self.print_status.configure(text=f"Enviando el lote por {connection}…")

        def worker():
            # Cada copia confirmada se descuenta en la base. Ante un error, sólo el producto que se
            # estaba enviando queda para revisar y los siguientes vuelven al lote con sus copias.
            started = set()

            def progress(row, confirmed):
                started.add(row["id"])
                if confirmed:
                    self.catalog.record_label_printed(batch_id, row["id"])

            try:
                receipt = print_label_batch(rows, *dimensions, connection=connection, on_progress=progress)
                self.catalog.finish_labels(batch_id)
            except Exception as exc:
                error = str(exc)
                try:
                    self.catalog.release_labels(batch_id, [row["id"] for row in rows if row["id"] not in started])
                except (CatalogError, sqlite3.Error) as release_error:
                    error = f"{error}\n\nNo se pudo devolver al lote lo que no se envió: {release_error}"
                result.put((None, error))
            else:
                result.put((receipt, None))

        Thread(target=worker, name="mostral-print", daemon=False).start()
        self.after(100, self.poll_print)

    def poll_print(self):
        try:
            receipt, error = self.print_job.get_nowait()
        except Empty:
            self.after(100, self.poll_print)
            return
        self.print_job = None
        self.refresh()
        if self.on_queue_changed is not None:
            self.on_queue_changed()
        if error is not None:
            self.print_status.configure(text="Envío sin confirmar. Revisá las etiquetas antes de repetirlo.")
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
