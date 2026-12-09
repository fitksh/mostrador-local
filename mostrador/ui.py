"""Pantalla local de consulta e importación del catálogo."""

import sqlite3
import tkinter as tk
from bisect import bisect_right
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from math import ceil
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread
from tkinter import filedialog, font, messagebox, ttk

from PIL import Image, ImageTk

from mostrador.arca_panel import ArcaPanel
from mostrador.branding import APP_NAME, OPERATIONS_FILENAME
from mostrador.cart_window import CartWindow
from mostrador.catalog import LEGACY_PROFILE, SALE_UNITS, TEST_PROFILE, Catalog, CatalogError, format_price
from mostrador.catalog_reporting import CatalogReporter
from mostrador.credentials import CredentialError
from mostrador.intake_panel import IntakeWindow
from mostrador.drafts import DraftCart, DraftError, DraftStore
from mostrador.install_update import launch_update
from mostrador.labels import LabelWindow
from mostrador.photos import PhotoWindow, read_photo
from mostrador.sale_sync import SaleOutbox
from mostrador.sync import CA_FILENAME, SYNC_INTERVAL_MS, SyncError, SyncResult, sync_catalog
from mostrador.update_panel import UpdatePanel
from mostrador.updates import UpdateError, installed_version


THUMBNAIL_SIZE = 288
PHOTO_COLUMN_PADDING = 24
PHOTO_ROW_PADDING = 12
THUMBNAIL_CACHE_SIZE = 96
NAME_CELL_PADDING = 10
CHECKED, UNCHECKED, UNAVAILABLE = "☑", "☐", "—"
STALE_AFTER = timedelta(hours=24)


class CounterWindow:
    def __init__(self, root: tk.Tk, catalog: Catalog, *, installation: Path | None = None):
        self.root = root
        self.catalog = catalog
        version = installed_version()
        update_directory = catalog.path.parent.parent / "actualizaciones"
        self.results = {}
        self.result_order = []
        self.thumbnail_size = THUMBNAIL_SIZE
        self.photo_cache = OrderedDict()
        self.visible_refresh = None
        self.photo_window = None
        self.marked = set()
        self.labels = None
        self.cart_window = None
        self.intake_window = None
        self.draft_store = None
        self.label_connection = tk.StringVar(root, "USB")
        self.sync_job = None
        self.sync_poll = None
        self.last_verified = None
        self.sync_failed = False
        self.ca_path = catalog.path.parent / CA_FILENAME
        root.title(APP_NAME)
        if root.tk.call("tk", "windowingsystem") == "win32":
            root.iconbitmap(default=str(Path(__file__).with_name("icono.ico")))
        with Image.open(Path(__file__).with_name("logo.png")) as logo:
            logo.thumbnail((184, 39), Image.Resampling.LANCZOS)
            self.brand_image = ImageTk.PhotoImage(logo, master=root)
        root.minsize(680, 410)
        width = min(1000, root.winfo_screenwidth() - 40)
        height = min(655, root.winfo_screenheight() - 90)
        root.geometry(f"{width}x{height}")

        style = ttk.Style(root)
        self.catalog_font = font.Font(root=root, family="Segoe UI", size=11)
        style.configure("Treeview", rowheight=32, font=self.catalog_font)
        style.configure("Catalog.Treeview", rowheight=self.thumbnail_size + PHOTO_ROW_PADDING)
        style.configure("Treeview.Heading", font=("Segoe UI", 10, "bold"))
        style.configure("Title.TLabel", font=("Segoe UI", 20, "bold"), foreground="#153342")

        frame = ttk.Frame(root, padding=14)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(3, weight=1)
        ttk.Label(frame, text=APP_NAME, image=self.brand_image).grid(row=0, sticky="w")

        actions = ttk.Frame(frame)
        actions.grid(row=0, sticky="e")
        ttk.Button(actions, text="Importar catálogo…", command=self.import_catalog).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="Guardar respaldo…", command=self.save_backup).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="Restaurar catálogo…", command=self.restore_catalog).pack(side="left", padx=(0, 6))
        ttk.Button(actions, text="Etiquetas…", command=self.open_labels).pack(side="left")

        searchbar = ttk.Frame(frame)
        searchbar.grid(row=1, sticky="ew", pady=(14, 3))
        searchbar.columnconfigure(1, weight=1)
        ttk.Label(searchbar, text="Buscar").grid(row=0, column=0, padx=(0, 10))
        self.query = tk.StringVar()
        self.search = ttk.Entry(searchbar, textvariable=self.query, font=("Segoe UI", 13))
        self.search.grid(row=0, column=1, sticky="ew", ipady=3)
        ttk.Button(searchbar, text="Carrito · F2", command=self.open_cart).grid(row=0, column=2, padx=(8, 0))
        filters = ttk.Frame(frame)
        filters.grid(row=2, sticky="ew", pady=(0, 8))
        ttk.Label(filters, text="Nombre, presentación, PLU o código de barras").pack(side="left")
        self.unmark_button = ttk.Button(filters, text="Desmarcar resultados", command=lambda: self.mark_results(False))
        self.unmark_button.pack(side="right")
        self.mark_button = ttk.Button(filters, text="Marcar resultados", command=lambda: self.mark_results(True))
        self.mark_button.pack(side="right", padx=(8, 6))
        ttk.Button(filters, text="Avisar faltante…", command=self.catalog_shortage).pack(side="right", padx=(6, 0))

        table = ttk.Frame(frame)
        table.grid(row=3, sticky="nsew")
        table.rowconfigure(0, weight=1)
        table.columnconfigure(0, weight=1)
        columns = (
            ("name", "Producto", 60, True, "w"),
            ("price", "Precio minorista", 114, False, "e"),
            ("unit", "Unidad", 62, False, "w"),
            ("plu", "PLU", 84, False, "center"),
            ("state", "Estado", 60, False, "w"),
            ("labels", "Etiquetas", 74, False, "center"),
        )
        self.tree = ttk.Treeview(
            table, columns=[column[0] for column in columns], show=("tree", "headings"),
            selectmode="browse", style="Catalog.Treeview", height=1,
        )
        self.tree.heading("#0", text="Foto")
        self.tree.column("#0", width=THUMBNAIL_SIZE + PHOTO_COLUMN_PADDING, stretch=False, anchor="center")
        for key, label, width, stretch, anchor in columns:
            self.tree.heading(key, text=label, anchor=anchor)
            self.tree.column(key, width=width, minwidth=45, stretch=stretch, anchor=anchor)
        self.tree.grid(row=0, column=0, sticky="nsew")
        self.tree.tag_configure("inactive", foreground="#6b6259")
        self.tree.bind("<Button-1>", self.click_result)
        self.tree.bind("<space>", self.toggle_selected_label)
        self.tree.bind("<Configure>", self.queue_visible_rows)
        self.tree.bind("<Map>", self.queue_visible_rows)
        self.tree.bind("<B1-Motion>", self.queue_visible_rows)
        self.scroll = ttk.Scrollbar(table, orient="vertical", command=self.tree.yview)
        self.scroll.grid(row=0, column=1, sticky="ns")
        self.tree.configure(yscrollcommand=self.results_scrolled)

        ttk.Separator(frame).grid(row=4, sticky="ew", pady=(8, 0))
        self.status = ttk.Label(frame, padding=(0, 6, 0, 0))
        self.status.grid(row=5, sticky="w")
        sync_area = ttk.Frame(frame)
        sync_area.grid(row=6, sticky="ew")
        self.sync_status = ttk.Label(sync_area, text="DYS · Pendiente de revisión.", wraplength=425)
        self.sync_status.pack(side="left")
        self.sync_button = ttk.Button(sync_area, text="Actualizar catálogo", command=self.start_sync)
        self.sync_button.pack(side="right")
        self.transition_button = ttk.Button(
            sync_area, text="Pasar a catálogo de venta…", command=self.prepare_profile,
        )
        try:
            self.draft_store = DraftStore(catalog.path.with_name(OPERATIONS_FILENAME))
        except (DraftError, sqlite3.Error):
            pass
        outbox = SaleOutbox(self.draft_store) if self.draft_store is not None else None
        reporter = CatalogReporter(catalog, outbox) if outbox is not None else None
        self.arca = ArcaPanel(frame, catalog.path.parent.parent, outbox=outbox, catalog_reporter=reporter)
        self.arca.grid(row=7, sticky="ew", pady=(4, 0))
        install = None
        if installation and version:
            install = lambda release: self.install_update(installation, update_directory, release, version)
        UpdatePanel(frame, update_directory, version, install=install).grid(row=8, sticky="ew")
        self.revision = catalog.revision()

        self.query.trace_add("write", self.refresh)
        root.bind("<Control-f>", self.focus_search)
        root.bind("<F2>", self.open_cart)
        root.bind("<Escape>", self.clear_search)
        self.search.bind("<Down>", self.focus_results)
        self.refresh()
        self.search.focus_set()
        self.sync_timer = root.after_idle(self.scheduled_sync)
        root.bind("<Destroy>", self.stop_scheduling, add="+")

    def install_update(self, installation, directory, release, version):
        title = f"Actualizar {APP_NAME}"
        if not messagebox.askokcancel(
            title,
            f"Se instalará la versión {release.version}. Guardá los cambios pendientes de etiquetas.\n\n"
            "Se verificará un respaldo del catálogo y Mostral se cerrará y volverá a abrir.",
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
        self.can_label = self.catalog.labels_enabled()
        self.marked = self.catalog.selected_label_ids()
        children = self.tree.get_children()
        if children:
            self.tree.delete(*children)
        for item, row in self.results.items():
            self.tree.insert("", "end", iid=item, values=(
                row["name"], format_price(row["price_ars"]), SALE_UNITS[row["sale_unit"]],
                row["legacy_plu_codes"] or row["plu"] or "Sin PLU",
                "" if row["active"] else "Inactivo", self.checkbox_value(row),
            ), tags=() if row["active"] else ("inactive",))
        first = selected[0] if selected and selected[0] in self.results else next(iter(self.results), None)
        if first:
            self.tree.selection_set(first)
            self.tree.focus(first)
        self.tree.yview_moveto(scroll)
        self.queue_visible_rows()
        self.update_mark_buttons()
        self.show_catalog_status()
        if self.revision and not self.revision.is_sales and self.revision.profile == TEST_PROFILE:
            self.transition_button.pack(side="right", padx=(8, 0))
        else:
            self.transition_button.pack_forget()

    def show_catalog_status(self):
        if self.revision:
            date = datetime.fromisoformat(self.revision.generated_at).astimezone()
            name = "Catálogo de venta" if self.revision.is_sales else f"Catálogo {self.revision.profile}"
            status = (f"{len(self.results)} resultados · {name} v{self.revision.schema_version} "
                      f"· {self.revision.revision[:8]} · actualizado {date:%d/%m/%Y %H:%M}")
            if self.sync_failed or datetime.now(timezone.utc) - (self.last_verified or date) >= STALE_AFTER:
                status += " · Datos posiblemente antiguos"
            self.status.configure(text=status)
        else:
            self.status.configure(text="Esperando catálogo. También podés importar un archivo.")

    def results_scrolled(self, first, last):
        self.scroll.set(first, last)
        self.queue_visible_rows()

    def queue_visible_rows(self, *_args):
        if self.visible_refresh is None:
            self.visible_refresh = self.root.after_idle(self.update_visible_rows)

    def update_visible_rows(self):
        self.visible_refresh = None
        if not self.result_order or not self.tree.winfo_ismapped():
            return
        first, last = self.tree.yview()
        size = len(self.result_order)
        top = min(round(first * size), size - 1)
        first_row = self.tree.bbox(self.result_order[top])
        if first_row:
            # Treeview scrolls by rows and needs room to display at least one complete row.
            body_height = self.tree.winfo_height() - first_row[1] - 2
            width_limit = self.tree.winfo_width() // 3 - PHOTO_COLUMN_PADDING
            thumbnail_size = max(1, min(THUMBNAIL_SIZE, width_limit, body_height - PHOTO_ROW_PADDING))
            if thumbnail_size != self.thumbnail_size:
                self.thumbnail_size = thumbnail_size
                self.photo_cache.clear()
                ttk.Style(self.root).configure("Catalog.Treeview", rowheight=thumbnail_size + PHOTO_ROW_PADDING)
                self.tree.column("#0", width=thumbnail_size + PHOTO_COLUMN_PADDING)
        visible = self.result_order[max(0, top - 1):ceil(last * size) + 1]
        missing = [int(item) for item in visible if item not in self.photo_cache]
        blobs = self.catalog.thumbnails(missing)
        name_width = self.tree.column("name", "width") - NAME_CELL_PADDING
        for item in visible:
            if item not in self.photo_cache:
                self.photo_cache[item] = self.make_photo(blobs.get(int(item)))
            self.photo_cache.move_to_end(item)
            photo = self.photo_cache[item]
            self.tree.item(item, image=(photo,) if photo else (), text="" if photo else "Sin foto")
            self.tree.set(item, "name", self.fit_name(self.results[item]["name"], name_width))
        while len(self.photo_cache) > max(THUMBNAIL_CACHE_SIZE, len(visible)):
            self.photo_cache.popitem(last=False)

    def fit_name(self, name: str, width: int) -> str:
        measure = self.catalog_font.measure
        if measure(name) <= width:
            return name
        ellipsis = "…"
        prefixes = range(len(name))
        end = bisect_right(prefixes, width, key=lambda length: measure(name[:length] + ellipsis)) - 1
        return name[:end].rstrip() + ellipsis if end >= 0 else ""

    def make_photo(self, blob: bytes | None):
        image = read_photo(blob)
        if image is None:
            return None
        side = self.thumbnail_size
        scale = side / max(image.size)
        size = max(1, round(image.width * scale)), max(1, round(image.height * scale))
        image = image.resize(size, Image.Resampling.LANCZOS)
        tile = Image.new("RGBA", (side, side))
        tile.paste(image, ((side - image.width) // 2, (side - image.height) // 2))
        return ImageTk.PhotoImage(tile, master=self.root)

    def open_labels(self):
        if not self.catalog.labels_enabled():
            messagebox.showinfo("Etiquetas de góndola", "Prepará las etiquetas en el puesto de góndola del local.",
                                parent=self.root)
            return
        if self.labels is None or not self.labels.winfo_exists():
            self.labels = LabelWindow(self.root, self.catalog, print_connection=self.label_connection,
                                      on_queue_changed=self.refresh_checks)
        self.labels.deiconify()
        self.labels.lift()

    def checkbox_value(self, row):
        if self.can_label and row["active"]:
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
        except (CatalogError, sqlite3.Error) as exc:
            messagebox.showerror("Etiquetas", str(exc), parent=self.root)
        else:
            self.refresh_checks()
            if self.labels is not None and self.labels.winfo_exists():
                self.labels.refresh()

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
        if self.sync_job is not None:
            return
        selected = filedialog.askopenfilename(
            parent=self.root, title=f"Elegir catálogo de {APP_NAME}",
            filetypes=[("Catálogo JSON", "*.json"), ("Todos los archivos", "*.*")],
        )
        if not selected:
            return
        try:
            applied = self.catalog.import_file(Path(selected))
        except (OSError, CatalogError, sqlite3.Error) as exc:
            messagebox.showerror("Importar catálogo", f"{exc}\n\nLa copia anterior sigue disponible.", parent=self.root)
        else:
            if applied:
                self.last_verified = None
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
                self.labels.refresh()
            if self.cart_window is not None and self.cart_window.winfo_viewable():
                self.cart_window.refresh_search(keep_selection=True)
                self.cart_window.refresh_categories()

    def scheduled_sync(self):
        self.start_sync()
        self.sync_timer = self.root.after(SYNC_INTERVAL_MS, self.scheduled_sync)

    def stop_scheduling(self, event):
        if event.widget is self.root:
            for callback in (self.sync_timer, self.sync_poll, self.visible_refresh):
                if callback is not None:
                    self.root.after_cancel(callback)

    def start_sync(self, backup_path=None):
        if self.sync_job is not None:
            return
        result = self.sync_job = SimpleQueue()
        self.sync_button.state(["disabled"])
        self.transition_button.state(["disabled"])
        self.sync_status.configure(text="DYS · Migrando catálogo…" if backup_path else "DYS · Consultando catálogo…")

        def run():
            try:
                outcome = sync_catalog(self.catalog, self.ca_path, test_backup=backup_path)
            except (CatalogError, CredentialError, SyncError) as exc:
                result.put((None, str(exc)))
            except Exception:
                result.put((None, "No se pudo completar la actualización del catálogo."))
            else:
                result.put((outcome, None))

        Thread(target=run, name="mostral-sync", daemon=True).start()
        self.sync_poll = self.root.after(100, self.poll_sync, backup_path)

    def poll_sync(self, backup_path):
        self.sync_poll = None
        try:
            outcome, error = self.sync_job.get_nowait()
        except Empty:
            self.sync_poll = self.root.after(100, self.poll_sync, backup_path)
            return
        self.sync_job = None
        self.sync_button.state(["!disabled"])
        self.transition_button.state(["!disabled"])
        checked = datetime.now().astimezone()
        last_check = f" · revisión {checked:%d/%m %H:%M:%S}"
        if error:
            self.sync_failed = True
            self.sync_status.configure(text=f"DYS · Sin validar. {error}{last_check}")
            if backup_path:
                messagebox.showerror("Cambio de perfil", error, parent=self.root)
        elif outcome is SyncResult.OTHER_PROFILE:
            self.sync_status.configure(text="DYS · Catálogo de prueba local.")
        elif outcome is SyncResult.BUSY:
            self.sync_status.configure(text="DYS · Otra instancia está sincronizando.")
        else:
            self.last_verified = datetime.now(timezone.utc)
            self.sync_failed = False
            self.catalog_changed(background=True)
            if backup_path:
                self.sync_status.configure(text=f"DYS · Disponible{last_check}. Respaldo guardado en {backup_path}.")
            else:
                self.sync_status.configure(text=f"DYS · Disponible por conexión privada{last_check}.")
        self.show_catalog_status()

    def prepare_profile(self):
        confirmed = messagebox.askokcancel(
            "Pasar a catálogo de venta",
            "Se guardará un respaldo verificado del catálogo de prueba con su cola de etiquetas. "
            "El catálogo de venta empezará con una cola vacía.",
            parent=self.root,
        )
        if confirmed:
            backup_path = self.choose_backup()
            if backup_path:
                self.start_sync(Path(backup_path))

    def choose_backup(self):
        return filedialog.asksaveasfilename(
            parent=self.root, title="Guardar respaldo del catálogo", defaultextension=".sqlite3",
            initialfile=f"mostral-{datetime.now():%Y%m%d-%H%M%S}.sqlite3",
            filetypes=[("Base de SQLite", "*.sqlite3")],
        )

    def save_backup(self):
        if not self.revision:
            messagebox.showinfo("Guardar respaldo", "Primero importá un catálogo.", parent=self.root)
            return
        selected = self.choose_backup()
        if selected:
            try:
                self.catalog.backup(Path(selected), verify=True)
            except (OSError, CatalogError, sqlite3.Error) as exc:
                messagebox.showerror("Guardar respaldo", str(exc), parent=self.root)
            else:
                messagebox.showinfo("Guardar respaldo", "Respaldo guardado.", parent=self.root)

    def restore_catalog(self):
        if self.sync_job is not None:
            return
        source = filedialog.askopenfilename(
            parent=self.root, title="Elegir respaldo de Mostral", filetypes=[("Base de SQLite", "*.sqlite3")],
        )
        if not source or not messagebox.askokcancel(
            "Restaurar catálogo", "Se cargarán las fichas y fotos del respaldo. "
            "Se conservarán las etiquetas y los demás datos guardados en el puesto.", parent=self.root,
        ):
            return
        try:
            self.catalog.restore_catalog(Path(source))
        except (OSError, CatalogError, sqlite3.Error) as exc:
            messagebox.showerror("Restaurar catálogo", f"{exc}\n\nLa copia anterior sigue disponible.", parent=self.root)
        else:
            self.last_verified = None
            self.sync_failed = False
            self.catalog_changed()
            self.sync_status.configure(text="DYS · Catálogo restablecido desde el respaldo local.")

    def open_cart(self, _event=None):
        if self.cart_window is None:
            try:
                if self.draft_store is None:
                    self.draft_store = DraftStore(self.catalog.path.with_name(OPERATIONS_FILENAME))
                    self.arca.outbox = SaleOutbox(self.draft_store)
                cart = DraftCart(self.draft_store)
            except (DraftError, sqlite3.Error) as error:
                messagebox.showerror("Carrito", f"No se pudieron abrir los pedidos del puesto.\n\n{error}",
                                     parent=self.root)
                return "break"
            self.cart_window = CartWindow(self.root, self.catalog, cart, self.arca, intake=self.open_intake)
        self.cart_window.show()
        return "break"

    def open_intake(self, kind, **kwargs):
        if self.intake_window is None:
            self.intake_window = self.arca.intake_window = IntakeWindow(self)
        self.intake_window.show(kind, **kwargs)

    def catalog_shortage(self):
        selection = self.tree.selection()
        product = self.catalog.sale_product(int(selection[0])) if selection else None
        if product is None or not product["active"]:
            self.status.configure(text="Seleccioná una ficha activa del catálogo de venta.")
            return
        self.open_intake("restock", product=product)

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
