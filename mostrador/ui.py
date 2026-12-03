"""Pantalla local de consulta e importación del catálogo."""

import sqlite3
import tkinter as tk
from collections import OrderedDict
from datetime import datetime
from math import ceil
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

from mostrador.catalog import SALE_UNITS, Catalog, CatalogError, format_price
from mostrador.credentials import CredentialError
from mostrador.install_update import launch_update
from mostrador.labels import LabelWindow
from mostrador.photos import PhotoWindow, read_photo
from mostrador.sync import (
    CA_FILENAME, PROFILE, SYNC_INTERVAL_MS, TEST_PROFILE, SyncError, SyncResult, prepare_transition, sync_catalog,
)
from mostrador.update_panel import UpdatePanel
from mostrador.updates import UpdateError, installed_version


THUMBNAIL_SIZE = 90
PHOTO_COLUMN_WIDTH = THUMBNAIL_SIZE + 16
THUMBNAIL_CACHE_SIZE = 96
CHECKED, UNCHECKED, UNAVAILABLE = "☑", "☐", "—"


class CounterWindow:
    def __init__(self, root: tk.Tk, catalog: Catalog, *, installation: Path | None = None):
        self.root = root
        self.catalog = catalog
        version = installed_version()
        update_directory = catalog.path.parent.parent / "actualizaciones"
        self.results = {}
        self.result_order = []
        self.photo_cache = OrderedDict()
        self.photo_refresh = None
        self.photo_window = None
        self.marked = set()
        self.labels = None
        self.label_connection = tk.StringVar(root, "USB")
        self.sync_job = None
        self.sync_poll = None
        self.ca_path = catalog.path.parent / CA_FILENAME
        root.title("Mostrador Local")
        root.minsize(680, 410)
        width = min(1000, root.winfo_screenwidth() - 40)
        height = min(655, root.winfo_screenheight() - 90)
        root.geometry(f"{width}x{height}")

        style = ttk.Style(root)
        style.configure("Treeview", rowheight=32, font=("Segoe UI", 11))
        style.configure("Catalog.Treeview", rowheight=THUMBNAIL_SIZE + 12)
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
        filters = ttk.Frame(frame)
        filters.grid(row=2, sticky="ew", pady=(0, 8))
        ttk.Label(filters, text="Nombre, presentación, PLU o código de barras").pack(side="left")
        self.unmark_button = ttk.Button(filters, text="Desmarcar resultados", command=lambda: self.mark_results(False))
        self.unmark_button.pack(side="right")
        self.mark_button = ttk.Button(filters, text="Marcar resultados", command=lambda: self.mark_results(True))
        self.mark_button.pack(side="right", padx=(8, 6))

        table = ttk.Frame(frame)
        table.grid(row=3, sticky="nsew")
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        columns = (
            ("name", "Producto", 146, True, "w"),
            ("price", "Precio minorista", 114, False, "e"),
            ("unit", "Unidad", 62, False, "w"),
            ("plu", "PLU", 54, False, "center"),
            ("state", "Estado", 65, False, "w"),
            ("labels", "Etiquetas", 74, False, "center"),
        )
        self.tree = ttk.Treeview(
            table, columns=[column[0] for column in columns], show=("tree", "headings"),
            selectmode="browse", style="Catalog.Treeview",
        )
        self.tree.heading("#0", text="Foto")
        self.tree.column("#0", width=PHOTO_COLUMN_WIDTH, minwidth=PHOTO_COLUMN_WIDTH, stretch=False, anchor="center")
        for key, label, width, stretch, anchor in columns:
            self.tree.heading(key, text=label, anchor=anchor)
            self.tree.column(key, width=width, minwidth=110 if stretch else 45, stretch=stretch, anchor=anchor)
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.tag_configure("inactive", foreground="#6b6259")
        self.tree.bind("<<TreeviewSelect>>", self.show_product)
        self.tree.bind("<Button-1>", self.click_result)
        self.tree.bind("<space>", self.toggle_selected_label)
        self.tree.bind("<Configure>", self.queue_photos)
        self.tree.bind("<Map>", self.queue_photos)
        self.scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=self.results_scrolled)

        detail = ttk.Frame(frame, padding=(0, 8, 0, 6))
        detail.grid(row=4, sticky="ew")
        detail.columnconfigure(0, weight=1)
        self.product_label = ttk.Label(detail, style="Product.TLabel", wraplength=405)
        self.product_label.grid(row=0, column=0, sticky="w")
        self.details_label = ttk.Label(detail, wraplength=520)
        self.details_label.grid(row=1, column=0, columnspan=2, sticky="w")
        self.identifiers_label = ttk.Label(detail, wraplength=520)
        self.identifiers_label.grid(row=2, column=0, columnspan=2, sticky="w")
        self.price_label = ttk.Label(detail, style="Price.TLabel")
        self.price_label.grid(row=0, column=1, padx=(8, 0), sticky="e")

        ttk.Separator(frame).grid(row=5, sticky="ew")
        self.status = ttk.Label(frame, padding=(0, 6, 0, 0))
        self.status.grid(row=6, sticky="w")
        sync_area = ttk.Frame(frame)
        sync_area.grid(row=7, sticky="ew")
        self.sync_status = ttk.Label(sync_area, wraplength=425)
        self.sync_status.pack(side="left")
        self.transition_button = ttk.Button(
            sync_area, text="Preparar cambio a aura-local…", command=self.prepare_profile,
        )
        install = None
        if installation and version:
            install = lambda release: self.install_update(installation, update_directory, release, version)
        UpdatePanel(frame, update_directory, version, install=install).grid(row=8, sticky="ew")
        self.revision = catalog.revision()

        self.query.trace_add("write", self.refresh)
        root.bind("<Control-f>", self.focus_search)
        root.bind("<Escape>", self.clear_search)
        self.search.bind("<Down>", self.focus_results)
        self.refresh()
        self.search.focus_set()
        self.sync_timer = root.after_idle(self.scheduled_sync)
        root.bind("<Destroy>", self.stop_scheduling, add="+")

    def install_update(self, installation, directory, release, version):
        title = "Actualizar Mostrador Local"
        if not messagebox.askokcancel(
            title,
            f"Se instalará la versión {release.version}. Guardá los cambios pendientes de etiquetas.\n\n"
            "Se verificará un respaldo del catálogo y Mostrador se cerrará y volverá a abrir.",
            parent=self.root,
        ):
            return
        if self.sync_job is not None:
            messagebox.showinfo(title, "Esperá a que termine la operación del catálogo y volvé a intentar.",
                                parent=self.root)
            return
        try:
            self.root.configure(cursor="watch")
            launch_update(installation, self.catalog, directory, release, version)
        except UpdateError as exc:
            self.root.configure(cursor="")
            messagebox.showerror(title, str(exc), parent=self.root)
        else:
            self.root.destroy()

    def refresh(self, *_args, keep_selection=False):
        selected = self.tree.selection() if keep_selection else ()
        scroll = self.tree.yview()[0] if keep_selection else 0
        self.results = {str(row["id"]): row for row in self.catalog.search(self.query.get()[:240])}
        self.result_order = list(self.results)
        self.marked = self.catalog.selected_label_ids()
        children = self.tree.get_children()
        if children:
            self.tree.delete(*children)
        for item, row in self.results.items():
            self.tree.insert("", "end", iid=item, values=(
                row["name"], format_price(row["price_ars"]), SALE_UNITS[row["sale_unit"]],
                row["plu"] or "Sin PLU", "" if row["active"] else "Inactivo", self.checkbox_value(row),
            ), tags=() if row["active"] else ("inactive",))
        first = selected[0] if selected and selected[0] in self.results else next(iter(self.results), None)
        if first:
            self.tree.selection_set(first)
            self.tree.focus(first)
        self.tree.yview_moveto(scroll)
        self.queue_photos()
        self.update_mark_buttons()
        self.show_product()
        if self.revision:
            date = datetime.fromisoformat(self.revision.generated_at).astimezone()
            catalog_name = "Muestra de prueba" if self.revision.profile == "aura-muestra" else "Catálogo"
            self.status.configure(text=f"{len(self.results)} resultados · {catalog_name} del {date:%d/%m/%Y a las %H:%M} · {self.revision.revision[:8]}")
        else:
            self.status.configure(text="Esperando catálogo. También podés importar un archivo.")
        if self.revision and self.revision.profile == TEST_PROFILE:
            self.transition_button.pack(side="right", padx=(8, 0))
        else:
            self.transition_button.pack_forget()

    def results_scrolled(self, first, last):
        self.scroll.set(first, last)
        self.queue_photos()

    def queue_photos(self, *_args):
        if self.photo_refresh is None:
            self.photo_refresh = self.root.after_idle(self.load_visible_photos)

    def load_visible_photos(self):
        self.photo_refresh = None
        if not self.result_order or not self.tree.winfo_ismapped():
            return
        first, last = self.tree.yview()
        size = len(self.result_order)
        visible = self.result_order[max(0, round(first * size) - 1):ceil(last * size) + 1]
        missing = [int(item) for item in visible if item not in self.photo_cache]
        blobs = self.catalog.thumbnails(missing)
        for item in visible:
            if item not in self.photo_cache:
                self.photo_cache[item] = self.make_photo(blobs.get(int(item)))
            self.photo_cache.move_to_end(item)
            photo = self.photo_cache[item]
            self.tree.item(item, image=(photo,) if photo else (), text="" if photo else "Sin foto")
        while len(self.photo_cache) > max(THUMBNAIL_CACHE_SIZE, len(visible)):
            self.photo_cache.popitem(last=False)

    def make_photo(self, blob: bytes | None):
        image = read_photo(blob)
        if image is None:
            return None
        image.thumbnail((THUMBNAIL_SIZE, THUMBNAIL_SIZE), Image.Resampling.LANCZOS)
        tile = Image.new("RGBA", (THUMBNAIL_SIZE, THUMBNAIL_SIZE))
        tile.paste(image, ((THUMBNAIL_SIZE - image.width) // 2, (THUMBNAIL_SIZE - image.height) // 2))
        return ImageTk.PhotoImage(tile, master=self.root)

    def show_product(self, _event=None):
        selection = self.tree.selection()
        row = self.results.get(selection[0]) if selection else None
        if row is None:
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

    def open_labels(self, preferred=None):
        if self.labels is None or not self.labels.winfo_exists():
            self.labels = LabelWindow(self.root, self.catalog, print_connection=self.label_connection,
                                      on_queue_changed=self.refresh_checks)
        if preferred is not None:
            self.labels.refresh(preferred)
        self.labels.lift()

    def checkbox_value(self, row):
        if row["active"]:
            if row["id"] in self.marked:
                return CHECKED
            if row["price_ars"] is not None:
                return UNCHECKED
        return UNAVAILABLE

    def click_result(self, event):
        region = self.tree.identify_region(event.x, event.y)
        item = self.tree.identify_row(event.y)
        if region not in ("tree", "cell") or item not in self.results:
            return
        column = self.tree.identify_column(event.x)
        if column == "#0":
            row = self.results[item]
            image = read_photo(self.catalog.thumbnail(row["id"]))
            if image is None:
                return
            self.select_result(item)
            if self.photo_window is not None and self.photo_window.winfo_exists():
                self.photo_window.destroy()
            price = self.tree.bbox(item, "price")
            plu = self.tree.bbox(item, "plu")
            table_left = self.tree.winfo_rootx()
            protected_columns = (table_left + price[0], table_left + plu[0] + plu[2]) if price and plu else None
            self.photo_window = PhotoWindow(self.root, row["name"], image, protected_columns=protected_columns)
            return "break"
        if self.tree.column(column, "id") == "labels":
            self.select_result(item)
            return self.toggle_selected_label()

    def select_result(self, item):
        self.tree.focus_set()
        self.tree.focus(item)
        self.tree.selection_set(item)

    def toggle_selected_label(self, _event=None):
        selected = self.tree.selection()
        if selected:
            row = self.results[selected[0]]
            value = self.checkbox_value(row)
            if value != UNAVAILABLE:
                self.set_label_selection([row["id"]], selected=value == UNCHECKED)
        return "break"

    def mark_results(self, selected):
        value = UNCHECKED if selected else CHECKED
        ids = [row["id"] for row in self.results.values() if self.checkbox_value(row) == value]
        self.set_label_selection(ids, selected=selected)

    def set_label_selection(self, ids, *, selected):
        if not ids:
            return
        try:
            self.catalog.set_labels_selected(ids, selected)
        except sqlite3.Error as exc:
            messagebox.showerror("Etiquetas", str(exc), parent=self.root)
        else:
            self.refresh_checks()
            if self.labels is not None and self.labels.winfo_exists():
                self.labels.refresh(keep_quantity=True)

    def refresh_checks(self):
        marked = self.catalog.selected_label_ids()
        changed = self.marked ^ marked
        self.marked = marked
        for product_id in changed:
            item = str(product_id)
            if item in self.results:
                self.tree.set(item, "labels", self.checkbox_value(self.results[item]))
        self.update_mark_buttons()

    def update_mark_buttons(self):
        values = {self.checkbox_value(row) for row in self.results.values()}
        self.mark_button.state(["!disabled"] if UNCHECKED in values else ["disabled"])
        self.unmark_button.state(["!disabled"] if CHECKED in values else ["disabled"])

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
            self.catalog_changed()
            text = "Se guardó el catálogo en esta computadora." if applied else "El catálogo ya está actualizado."
            messagebox.showinfo("Importar catálogo", text, parent=self.root)
        self.search.focus_set()

    def catalog_changed(self, *, background=False):
        revision = self.catalog.revision()
        if revision != self.revision:
            self.photo_cache.clear()
        if not background or revision != self.revision:
            self.revision = revision
            self.refresh(keep_selection=background)
            if self.labels is not None and self.labels.winfo_exists():
                self.labels.refresh(keep_quantity=background)

    def scheduled_sync(self):
        if self.revision and self.revision.profile != PROFILE:
            if self.sync_job is None:
                self.sync_status.configure(text="Sincronización disponible para el perfil aura-local.")
        else:
            self.start_sync()
        self.sync_timer = self.root.after(SYNC_INTERVAL_MS, self.scheduled_sync)

    def stop_scheduling(self, event):
        if event.widget is self.root:
            for callback in (self.sync_timer, self.sync_poll, self.photo_refresh):
                if callback is not None:
                    self.root.after_cancel(callback)

    def start_sync(self, backup_path=None):
        if self.sync_job is not None:
            return
        result = self.sync_job = SimpleQueue()
        self.transition_button.state(["disabled"])
        self.sync_status.configure(text="Preparando cambio de perfil…" if backup_path else "Consultando catálogo…")

        def run():
            try:
                outcome = (
                    prepare_transition(self.catalog, self.ca_path, backup_path)
                    if backup_path else sync_catalog(self.catalog, self.ca_path)
                )
            except (CatalogError, CredentialError, SyncError) as exc:
                result.put((None, str(exc)))
            except Exception:
                result.put((None, "No se pudo completar la actualización del catálogo."))
            else:
                result.put((outcome, None))

        Thread(target=run, name="mostrador-sync", daemon=True).start()
        self.sync_poll = self.root.after(100, self.poll_sync, backup_path)

    def poll_sync(self, backup_path):
        self.sync_poll = None
        try:
            outcome, error = self.sync_job.get_nowait()
        except Empty:
            self.sync_poll = self.root.after(100, self.poll_sync, backup_path)
            return
        self.sync_job = None
        self.transition_button.state(["!disabled"])
        if error:
            self.sync_status.configure(text=error)
            if backup_path:
                messagebox.showerror("Cambio de perfil", error, parent=self.root)
        elif backup_path:
            self.sync_status.configure(text="Base aura-local preparada.")
            messagebox.showinfo(
                "Cambio de perfil",
                f"Respaldo verificado\n{backup_path}\n\n"
                f"Base aura-local preparada\n{outcome}\n\n"
                "Cerrá todas las ventanas de Mostrador. Renombrá el catálogo vigente para archivarlo "
                "y activá el archivo preparado como catalogo.sqlite3 en la misma carpeta. "
                "Volvé a abrir Mostrador y probá la búsqueda y las fotos.",
                parent=self.root,
            )
        elif outcome is SyncResult.OTHER_PROFILE:
            self.sync_status.configure(text="Sincronización disponible para el perfil aura-local.")
        elif outcome is SyncResult.BUSY:
            self.sync_status.configure(text="Otro Mostrador está sincronizando.")
        else:
            self.catalog_changed(background=True)
            self.sync_status.configure(text="Catálogo sincronizado.")

    def prepare_profile(self):
        confirmed = messagebox.askokcancel(
            "Preparar cambio de perfil",
            "Se verificará un respaldo del catálogo de prueba y su cola. "
            "La nueva base aura-local empezará con su propia cola. "
            "Podrás activarla después de cerrar Mostrador.",
            parent=self.root,
        )
        if confirmed:
            backup_path = self.choose_backup()
            if backup_path:
                self.start_sync(Path(backup_path))

    def choose_backup(self):
        return filedialog.asksaveasfilename(
            parent=self.root, title="Guardar respaldo del catálogo", defaultextension=".sqlite3",
            initialfile=f"mostrador-{datetime.now():%Y%m%d-%H%M%S}.sqlite3",
            filetypes=[("Base de SQLite", "*.sqlite3")],
        )

    def save_backup(self):
        if not self.revision:
            messagebox.showinfo("Guardar respaldo", "Primero importá un catálogo.", parent=self.root)
            return
        selected = self.choose_backup()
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
