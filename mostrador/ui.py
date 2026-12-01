"""Pantalla local de consulta e importación del catálogo."""

import base64
import sqlite3
import tkinter as tk
from datetime import datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from mostrador.catalog import SALE_UNITS, Catalog, CatalogError, format_price
from mostrador.labels import LabelWindow


class CounterWindow:
    def __init__(self, root: tk.Tk, catalog: Catalog):
        self.root = root
        self.catalog = catalog
        self.results = {}
        self.photo = None
        self.labels = None
        root.title("Mostrador Local")
        root.minsize(680, 410)
        width = min(1000, root.winfo_screenwidth() - 40)
        height = min(570, root.winfo_screenheight() - 90)
        root.geometry(f"{width}x{height}")

        style = ttk.Style(root)
        style.configure("Treeview", rowheight=32, font=("Segoe UI", 11))
        style.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"))
        style.configure("Title.TLabel", font=("Segoe UI", 20, "bold"), foreground="#203d34")
        style.configure("Product.TLabel", font=("Segoe UI", 14, "bold"), foreground="#203d34")
        style.configure("Price.TLabel", font=("Segoe UI", 16, "bold"), foreground="#203d34")

        frame = ttk.Frame(root, padding=(20, 14))
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(3, weight=1)
        ttk.Label(frame, text="Mostrador Local", style="Title.TLabel").grid(row=0, sticky="w")

        actions = ttk.Frame(frame)
        actions.grid(row=0, sticky="e")
        ttk.Button(actions, text="Importar catálogo…", command=self.import_catalog).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="Guardar respaldo…", command=self.save_backup).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="Etiquetas…", command=self.open_labels).pack(side="left")

        searchbar = ttk.Frame(frame)
        searchbar.grid(row=1, sticky="ew", pady=(14, 3))
        searchbar.columnconfigure(1, weight=1)
        ttk.Label(searchbar, text="Buscar").grid(row=0, column=0, padx=(0, 10))
        self.query = tk.StringVar()
        self.search = ttk.Entry(searchbar, textvariable=self.query, font=("Segoe UI", 13))
        self.search.grid(row=0, column=1, sticky="ew", ipady=3)
        ttk.Label(frame, text="Nombre, presentación, PLU o código de barras").grid(row=2, sticky="w", pady=(0, 10))

        table = ttk.Frame(frame)
        table.grid(row=3, sticky="nsew")
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        columns = (
            ("name", "Producto", 310, True, "w"),
            ("presentation", "Presentación", 190, True, "w"),
            ("price", "Precio minorista", 140, False, "e"),
            ("unit", "Unidad", 70, False, "w"),
            ("plu", "PLU", 65, False, "center"),
            ("state", "Estado", 100, False, "w"),
        )
        self.tree = ttk.Treeview(table, columns=[column[0] for column in columns], show="headings", selectmode="browse")
        for key, label, width, stretch, anchor in columns:
            self.tree.heading(key, text=label, anchor=anchor)
            self.tree.column(key, width=width, minwidth=45, stretch=stretch, anchor=anchor)
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.tag_configure("inactive", foreground="#6b6259")
        self.tree.bind("<<TreeviewSelect>>", self.show_product)
        scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=scroll.set)

        detail = ttk.Frame(frame, padding=(0, 12, 0, 8))
        detail.grid(row=4, sticky="ew")
        detail.columnconfigure(1, weight=1)
        self.photo_label = ttk.Label(detail)
        self.photo_label.grid(row=0, column=0, rowspan=3)
        self.product_label = ttk.Label(detail, style="Product.TLabel", wraplength=520)
        self.product_label.grid(row=0, column=1, sticky="w")
        self.details_label = ttk.Label(detail, wraplength=520)
        self.details_label.grid(row=1, column=1, sticky="w")
        self.identifiers_label = ttk.Label(detail, wraplength=520)
        self.identifiers_label.grid(row=2, column=1, sticky="w")
        self.price_label = ttk.Label(detail, style="Price.TLabel")
        self.price_label.grid(row=0, column=2, padx=(8, 0), sticky="e")
        self.label_button = ttk.Button(detail, text="Agregar a etiquetas…", command=self.add_label)
        self.label_button.grid(row=2, column=2, padx=(8, 0), sticky="e")

        ttk.Separator(frame).grid(row=5, sticky="ew")
        self.status = ttk.Label(frame, padding=(0, 6, 0, 0))
        self.status.grid(row=6, sticky="w")
        self.revision = catalog.revision()

        self.query.trace_add("write", self.refresh)
        root.bind("<Control-f>", self.focus_search)
        root.bind("<Escape>", self.clear_search)
        self.search.bind("<Down>", self.focus_results)
        self.refresh()
        self.search.focus_set()

    def refresh(self, *_args):
        self.results = {str(row["id"]): row for row in self.catalog.search(self.query.get()[:240])}
        children = self.tree.get_children()
        if children:
            self.tree.delete(*children)
        for item, row in self.results.items():
            presentation = " ".join(row["presentation"].split())
            self.tree.insert("", "end", iid=item, values=(
                row["name"], presentation, format_price(row["price_ars"]), SALE_UNITS[row["sale_unit"]],
                row["plu"] or "Sin PLU", "" if row["active"] else "Inactivo",
            ), tags=() if row["active"] else ("inactive",))
        first = next(iter(self.results), None)
        if first:
            self.tree.selection_set(first)
            self.tree.focus(first)
        self.show_product()
        if self.revision:
            date = datetime.fromisoformat(self.revision.generated_at).astimezone()
            catalog_name = "Muestra de prueba" if self.revision.profile == "aura-muestra" else "Catálogo"
            self.status.configure(text=f"{len(self.results)} resultados · {catalog_name} del {date:%d/%m/%Y a las %H:%M} · {self.revision.revision[:8]}")
        else:
            self.status.configure(text="Importá un archivo de catálogo para empezar.")

    def show_product(self, _event=None):
        selection = self.tree.selection()
        row = self.results.get(selection[0]) if selection else None
        self.photo = None
        self.label_button.configure(state="normal" if row and row["active"] else "disabled")
        if row is None:
            self.photo_label.configure(image="", padding=0)
            self.product_label.configure(text="Sin resultados" if self.query.get().strip() else "")
            self.details_label.configure(text="")
            self.identifiers_label.configure(text="")
            self.price_label.configure(text="")
            return
        self.product_label.configure(text=row["name"])
        presentation = " ".join(row["presentation"].split())
        self.details_label.configure(text=presentation[:210] + ("…" if len(presentation) > 210 else ""))
        identifiers = [f"PLU {row['plu']}" if row["plu"] else "Sin PLU"]
        if row["barcode"]:
            identifiers.append(f"Código {row['barcode']}")
        if not row["active"]:
            identifiers.append("Inactivo")
        self.identifiers_label.configure(text=" · ".join(identifiers))
        price = format_price(row["price_ars"])
        price_text = f"{price} / {SALE_UNITS[row['sale_unit']]}" if row["price_ars"] is not None else price
        self.price_label.configure(text=price_text)
        blob = self.catalog.thumbnail(row["id"])
        if blob:
            try:
                thumb = tk.PhotoImage(master=self.root, data=base64.b64encode(blob).decode("ascii"), format="png")
                scale = max(1, (max(thumb.width(), thumb.height()) + 79) // 80)
                self.photo = thumb.subsample(scale)
            except tk.TclError:
                pass
        self.photo_label.configure(image=self.photo or "", padding=(0, 0, 10, 0) if self.photo else 0)

    def open_labels(self, preferred=None):
        if self.labels is None or not self.labels.winfo_exists():
            self.labels = LabelWindow(self.root, self.catalog)
        if preferred is not None:
            self.labels.refresh(preferred)
        self.labels.lift()

    def add_label(self):
        selected = self.tree.selection()
        if selected:
            product_id = int(selected[0])
            try:
                self.catalog.add_label(product_id)
            except sqlite3.Error as exc:
                messagebox.showerror("Agregar a etiquetas", str(exc), parent=self.root)
            else:
                self.open_labels(product_id)

    def import_catalog(self):
        selected = filedialog.askopenfilename(
            parent=self.root, title="Elegir catálogo de Mostrador Local",
            filetypes=[("Catálogo JSON", "*.json"), ("Todos los archivos", "*.*")],
        )
        if not selected:
            return
        try:
            applied = self.catalog.import_file(Path(selected))
        except (OSError, CatalogError, sqlite3.Error) as exc:
            messagebox.showerror("Importar catálogo", f"{exc}\n\nLa copia anterior sigue disponible.", parent=self.root)
        else:
            self.revision = self.catalog.revision()
            self.refresh()
            if self.labels is not None and self.labels.winfo_exists():
                self.labels.refresh()
            text = "Se guardó el catálogo en esta computadora." if applied else "El catálogo ya está actualizado."
            messagebox.showinfo("Importar catálogo", text, parent=self.root)
        self.search.focus_set()

    def save_backup(self):
        if not self.revision:
            messagebox.showinfo("Guardar respaldo", "Primero importá un catálogo.", parent=self.root)
            return
        selected = filedialog.asksaveasfilename(
            parent=self.root, title="Guardar respaldo del catálogo", defaultextension=".sqlite3",
            initialfile=f"mostrador-{datetime.now():%Y%m%d-%H%M%S}.sqlite3",
            filetypes=[("Base de SQLite", "*.sqlite3")],
        )
        if selected:
            try:
                self.catalog.backup(Path(selected))
            except (OSError, CatalogError, sqlite3.Error) as exc:
                messagebox.showerror("Guardar respaldo", str(exc), parent=self.root)
            else:
                messagebox.showinfo("Guardar respaldo", "Respaldo guardado.", parent=self.root)

    def focus_search(self, _event=None):
        self.search.focus_set()
        self.search.selection_range(0, "end")
        return "break"

    def clear_search(self, _event=None):
        self.query.set("")
        self.search.focus_set()
        return "break"

    def focus_results(self, _event=None):
        if self.tree.selection():
            self.tree.focus_set()
        return "break"
