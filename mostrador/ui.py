"""Ventana principal de Mostral: barra superior, pantalla de venta y estado de los servicios."""

import re
import sqlite3
import tkinter as tk
from datetime import datetime, timedelta, timezone
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread
from tkinter import filedialog, messagebox, ttk
from tkinter.scrolledtext import ScrolledText

from PIL import Image, ImageTk

from mostrador import theme
from mostrador.arca import ArcaProblem
from mostrador.arca_panel import ArcaPanel
from mostrador.branding import APP_NAME, OPERATIONS_FILENAME
from mostrador.cart_window import SalePanel
from mostrador.catalog import TEST_PROFILE, Catalog, CatalogError, CatalogReduction
from mostrador.catalog_reporting import CatalogReporter
from mostrador.credentials import CredentialError
from mostrador.drafts import DraftCart, DraftError, DraftStore
from mostrador.expiries import ExpirySummary
from mostrador.install_update import launch_update
from mostrador.intake_panel import IntakeWindow
from mostrador.operations_backup import BackupWorker
from mostrador.operations_restore import REQUEST
from mostrador.station_notices import session_notices
from mostrador.labels import LabelWindow
from mostrador.sale_sync import SaleOutbox
from mostrador.sync import CA_FILENAME, SYNC_INTERVAL_MS, SyncError, SyncResult, sync_catalog
from mostrador.update_panel import UpdatePanel
from mostrador.updates import UpdateError, installed_version


STALE_AFTER = timedelta(hours=24)
PILL_REFRESH_MS = 1000


class Pill(tk.Label):
    """Indicador compacto de estado (verde, ámbar o rojo) que abre su detalle con un clic."""

    TONES = {
        "ok": (theme.TEAL_SOFT, theme.TEAL),
        "warn": (theme.AMBER_SOFT, theme.AMBER),
        "error": (theme.RED_SOFT, theme.RED),
        "idle": (theme.SURFACE_ALT, theme.MUTED),
    }

    def __init__(self, parent, command=None):
        super().__init__(parent, padx=10, pady=5, font=(theme.FAMILY, 9, "bold"),
                         cursor="hand2" if command else "")
        if command is not None:
            self.bind("<Button-1>", lambda _e: command())
        self.show("", "idle")

    def show(self, text, tone):
        background, foreground = self.TONES[tone]
        self.configure(text=f"● {text}", background=background, foreground=foreground)


class CounterWindow:
    def __init__(self, root: tk.Tk, catalog: Catalog, *, installation: Path | None = None, operations=None):
        self.root = root
        self.catalog = catalog
        version = installed_version()
        update_directory = catalog.path.parent.parent / "actualizaciones"
        self.labels = None
        self.cart_window = None
        self.intake_window = None
        self.label_connection = tk.StringVar(root, "USB")
        self.sync_job = None
        self.sync_poll = None
        self.pill_timer = None
        self.last_verified = None
        self.reduction = None
        self.reviewing = False
        self.sync_failed = False
        self.sync_message = "Pendiente de revisión."
        self.ca_path = catalog.path.parent / CA_FILENAME
        root.title(APP_NAME)
        if root.tk.call("tk", "windowingsystem") == "win32":
            root.iconbitmap(default=str(Path(__file__).with_name("icono.ico")))
        theme.apply(root)
        with Image.open(Path(__file__).with_name("logo.png")) as logo:
            logo.thumbnail((150, 32), Image.Resampling.LANCZOS)
            self.brand_image = ImageTk.PhotoImage(logo, master=root)
        root.minsize(1000, 600)
        width = min(1366, root.winfo_screenwidth() - 40)
        height = min(768, root.winfo_screenheight() - 90)
        root.geometry(f"{width}x{height}")

        self.build_topbar(root, version)
        self.notices = tk.Label(root, anchor="w", justify="left", padx=12, pady=3, font=(theme.FAMILY, 9, "bold"))
        self.notices.pack(fill="x")
        self.body = tk.Frame(root, background=theme.BG)
        self.body.pack(fill="both", expand=True)
        self.build_statusbar(root, version, installation, update_directory)

        self.draft_store = operations or DraftStore(catalog.path.with_name(OPERATIONS_FILENAME))
        self.backups = BackupWorker(self.draft_store)
        outbox = SaleOutbox(self.draft_store)
        reporter = CatalogReporter(catalog, outbox)
        # El panel de ARCA conserva su lógica y sus ventanas; su estado se muestra en la barra superior.
        self.arca = ArcaPanel(self.body, catalog.path.parent.parent, outbox=outbox, catalog_reporter=reporter)
        self.revision = catalog.revision()

        root.bind("<Escape>", self.escape, add="+")
        self.open_cart()
        self.expiry_summary = ExpirySummary(self)
        self.arca.summary.trace_add("write", self.expiry_summary.sync)
        self.refresh()
        self.sync_timer = root.after_idle(self.scheduled_sync)
        self.pill_timer = root.after(300, self.refresh_pills)
        root.bind("<Destroy>", self.stop_scheduling, add="+")

    # Construcción ----------------------------------------------------------
    def build_topbar(self, root, version):
        bar = tk.Frame(root, background=theme.SURFACE, highlightthickness=1, highlightbackground=theme.BORDER)
        bar.pack(fill="x")
        tk.Label(bar, image=self.brand_image, background=theme.SURFACE).pack(side="left", padx=(16, 18), pady=10)
        self.catalog_pill = Pill(bar, command=self.review_or_sync)
        self.catalog_pill.pack(side="left", padx=(0, 6))
        self.arca_pill = Pill(bar, command=lambda: self.arca.open_controls())
        self.arca_pill.pack(side="left", padx=(0, 6))
        self.sales_pill = Pill(bar, command=lambda: self.arca.open_sales())
        self.sales_pill.pack(side="left")
        self.expiry_pill = Pill(bar, command=lambda: self.expiry_summary.open())

        menu_button = ttk.Menubutton(bar, text="☰  Más", style="Toolbar.TMenubutton")
        menu_button.pack(side="right", padx=(6, 16))
        self.menu = tk.Menu(menu_button, tearoff=False)
        menu_button.configure(menu=self.menu)
        ttk.Button(bar, text="Caja", style="Toolbar.TButton", command=lambda: self.arca.open_cash()).pack(
            side="right", padx=3)
        self.history_button = ttk.Button(bar, text="Historial", style="Toolbar.TButton",
                                         command=lambda: self.arca.open_history())
        self.history_button.pack(side="right", padx=3)
        self.fiados_button = ttk.Button(bar, text="Fiados", style="Toolbar.TButton",
                                        command=lambda: self.arca.open_fiados())
        self.fiados_button.pack(side="right", padx=3)
        self.operator_label = tk.Label(bar, background=theme.SURFACE, foreground=theme.MUTED, cursor="hand2",
                                       font=(theme.FAMILY, 10))
        self.operator_label.pack(side="right", padx=(0, 12))
        self.operator_label.bind("<Button-1>", lambda _e: self.arca.open_controls())

        self.topbar = bar
        bar.bind("<Configure>", self.adapt_topbar)
        menu = self.menu
        menu.add_command(label="Venta rápida            F3", command=lambda: self.cart_window.open_quick_search())
        menu.add_command(label="Pedidos pausados", command=lambda: self.cart_window.show_paused())
        menu.add_separator()
        menu.add_command(label="Caja (apertura, movimientos, cierre)", command=lambda: self.arca.open_cash())
        menu.add_command(label="Fiados", command=lambda: self.arca.open_fiados())
        menu.add_command(label="Historial y devoluciones", command=lambda: self.arca.open_history())
        menu.add_command(label="Productos por vencer", command=lambda: self.expiry_summary.open())
        menu.add_command(label="Pagos y facturas", command=lambda: self.arca.open_billing())
        menu.add_command(label="Envío de ventas a ARCA", command=lambda: self.arca.open_sales())
        menu.add_command(label="Sesión de ARCA (operador y turno)", command=lambda: self.arca.open_controls())
        menu.add_command(label="Restaurar copia operativa…", command=self.request_restore)
        menu.add_separator()
        menu.add_command(label="Pedir alta de producto…", command=lambda: self.open_intake("create", search=""))
        menu.add_command(label="Avisar faltante del producto elegido…", command=self.catalog_shortage)
        menu.add_command(label="Etiquetas de góndola…", command=self.open_labels)
        menu.add_separator()
        catalog_menu = tk.Menu(menu, tearoff=False)
        catalog_menu.add_command(label="Actualizar ahora", command=self.review_or_sync)
        catalog_menu.add_command(label="Importar catálogo…", command=self.import_catalog)
        catalog_menu.add_command(label="Guardar respaldo…", command=self.save_backup)
        catalog_menu.add_command(label="Restaurar catálogo…", command=self.restore_catalog)
        self.transition_index = None
        self.catalog_menu = catalog_menu
        menu.add_cascade(label="Catálogo", menu=catalog_menu)
        menu.add_command(label=f"Acerca de {APP_NAME}", command=lambda: messagebox.showinfo(
            APP_NAME, f"{APP_NAME} {version or 'de desarrollo'}\nPunto de venta de Dulce y Salado.",
            parent=root))

    def request_restore(self):
        if messagebox.askyesno("Restaurar copia operativa",
                "Para restaurar sin envíos en curso, elegí la copia al volver a abrir Mostral. "
                "¿Querés abrir el asistente de recuperación en el próximo inicio?", parent=self.root):
            try:
                self.draft_store.path.with_name(REQUEST).touch()
            except OSError:
                messagebox.showerror("Restaurar", "No se pudo guardar la solicitud en la carpeta de datos.", parent=self.root)

    def adapt_topbar(self, event):
        # En pantallas angostas Historial queda sólo en el menú para no cortar Fiados y Caja.
        if event.width < 1240:
            self.history_button.pack_forget()
        elif not self.history_button.winfo_ismapped():
            self.history_button.pack(side="right", padx=3, before=self.fiados_button)

    def build_statusbar(self, root, version, installation, update_directory):
        bar = tk.Frame(root, background=theme.BG)
        bar.pack(fill="x", side="bottom")
        ttk.Separator(root).pack(fill="x", side="bottom")
        self.status = ttk.Label(bar, style="Muted.TLabel", padding=(16, 4, 0, 4), font=(theme.FAMILY, 9))
        self.status.pack(side="left")
        self.sync_status = ttk.Label(bar, style="Muted.TLabel", padding=(12, 4), font=(theme.FAMILY, 9))
        self.sync_status.pack(side="left")
        install = None
        if installation and version:
            install = lambda release: self.install_update(installation, update_directory, release, version)
        UpdatePanel(bar, update_directory, version, install=install).pack(side="right", padx=(0, 16))
        # Se conserva como control oculto para el ensayo automatizado y para el menú Catálogo.
        self.sync_button = ttk.Button(bar, text="Actualizar catálogo", command=self.review_or_sync)

    # Estado ----------------------------------------------------------------
    def refresh_pills(self):
        self.pill_timer = self.root.after(PILL_REFRESH_MS, self.refresh_pills)
        arca = self.arca
        self.backups.tick(arca.client)
        backup, strong = self.backups.status()
        notices = [backup]
        if arca.session:
            messages, urgent = session_notices(arca.session.info, datetime.now(timezone.utc), arca.clock_skew)
            notices.extend(messages)
            strong |= urgent
        if arca.queue_notice:
            notices.append(arca.queue_notice)
        if arca.connection == ArcaProblem.CERTIFICATE.value:
            notices.append(arca.connection)
            strong = True
        if not arca.session and arca.session_notice.startswith("No se pudo verificar"):
            notices.append(arca.session_notice)
        warning = len(notices) > 1 + int(bool(arca.session and arca.session.info.offline_cash))
        tone = "error" if strong else "warn" if warning or self.backups.problem or any(
            "vencer" in item or "vencido" in item for item in notices) else "idle"
        bg, fg = Pill.TONES[tone]
        self.notices.configure(text="   ·   ".join(notices), background=bg, foreground=fg,
                               wraplength=max(940, self.root.winfo_width() - 32))
        session = arca.online_session
        if session is not None:
            shift = session.info.active_cash_shift
            text = "ARCA en línea"
            tone = "ok" if shift is not None else "warn"
            if shift is None:
                text += " · sin turno"
            self.operator_label.configure(text=f"👤 {session.operator}")
        elif arca.offline and arca.session is not None:
            text, tone = "ARCA sin conexión · sin pagos electrónicos", "warn"
            self.operator_label.configure(text=f"👤 {arca.session.operator}")
        elif arca.client is None:
            text, tone = "ARCA sin configurar", "idle"
            self.operator_label.configure(text="")
        else:
            text, tone = "ARCA · ingresá operador", "warn"
            self.operator_label.configure(text="👤 Ingresar")
        self.arca_pill.show(text, tone)
        counts = re.search(r"Pendientes (\d+) · Para revisar (\d+)", arca.sales_status.get())
        pending, review = (int(value) for value in counts.groups()) if counts else (0, 0)
        if review:
            self.sales_pill.show(f"{review} {'operaciones' if review != 1 else 'operación'} para revisar", "error")
        elif pending:
            self.sales_pill.show(f"{pending} {'operaciones' if pending != 1 else 'operación'} sin enviar a ARCA", "warn")
        if review or pending:
            self.sales_pill.pack(side="left", after=self.arca_pill)
        else:
            self.sales_pill.pack_forget()
        self.expiry_summary.sync()

    def refresh(self, *_args, keep_selection=False):
        if self.cart_window is not None:
            self.cart_window.refresh_search(keep_selection=keep_selection)
        self.show_catalog_status()
        transition = bool(self.revision and not self.revision.is_sales and self.revision.profile == TEST_PROFILE)
        label = "Pasar a catálogo de venta…"
        if transition and self.transition_index is None:
            self.catalog_menu.add_command(label=label, command=self.prepare_profile)
            self.transition_index = self.catalog_menu.index("end")
        elif not transition and self.transition_index is not None:
            self.catalog_menu.delete(self.transition_index)
            self.transition_index = None

    def show_catalog_status(self):
        if self.revision:
            date = datetime.fromisoformat(self.revision.generated_at).astimezone()
            name = "Catálogo de venta" if self.revision.is_sales else f"Catálogo {self.revision.profile}"
            self.status.configure(text=f"{name} · {self.revision.count} productos · revisión "
                                       f"{self.revision.revision[:8]} del {date:%d/%m %H:%M}")
            stale = self.sync_failed or datetime.now(timezone.utc) - (self.last_verified or date) >= STALE_AFTER
            if self.reduction:
                self.catalog_pill.show(f"Revisar {len(self.reduction.missing)} bajas", "warn")
            elif self.sync_job is not None:
                self.catalog_pill.show("Catálogo · actualizando…", "idle")
            elif stale:
                self.catalog_pill.show("Catálogo sin confirmar", "warn")
            else:
                checked = (self.last_verified or date).astimezone()
                self.catalog_pill.show(f"Catálogo al día · {checked:%H:%M}", "ok")
        else:
            self.status.configure(text="Esperando catálogo. También podés importarlo desde ☰ Más → Catálogo.")
            self.catalog_pill.show("Sin catálogo", "error")

    # Actualización del programa --------------------------------------------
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

    # Venta -----------------------------------------------------------------
    def open_cart(self, _event=None):
        if self.cart_window is None:
            try:
                cart = DraftCart(self.draft_store)
            except (DraftError, sqlite3.Error) as error:
                messagebox.showerror("Pedido", f"No se pudieron abrir los pedidos del puesto.\n\n{error}",
                                     parent=self.root)
                return "break"
            self.cart_window = SalePanel(self.body, self.catalog, cart, self.arca, intake=self.open_intake)
            self.cart_window.pack(fill="both", expand=True)
        self.cart_window.show()
        return "break"

    def escape(self, _event=None):
        if self.cart_window is not None and self.root.focus_get() is not None:
            focus = self.root.focus_get()
            if focus.winfo_toplevel() is self.root:
                return self.cart_window.clear_search()

    def open_intake(self, kind, **kwargs):
        if self.intake_window is None:
            self.intake_window = self.arca.intake_window = IntakeWindow(self)
        self.intake_window.show(kind, **kwargs)

    def catalog_shortage(self):
        row = self.cart_window.selected_row() if self.cart_window else None
        product = self.catalog.sale_product(row["id"]) if row is not None else None
        if product is None or not product["active"]:
            messagebox.showinfo("Avisar faltante", "Elegí un producto activo en la grilla (con ↓ o un clic derecho).",
                                parent=self.root)
            return
        self.open_intake("restock", product=product)

    def open_labels(self):
        if not self.catalog.labels_enabled():
            messagebox.showinfo("Etiquetas de góndola", "Prepará las etiquetas en el puesto de góndola del local.",
                                parent=self.root)
            return
        if self.labels is None or not self.labels.winfo_exists():
            self.labels = LabelWindow(self.root, self.catalog, print_connection=self.label_connection,
                                      on_queue_changed=lambda: None)
        self.labels.deiconify()
        self.labels.lift()

    # Catálogo --------------------------------------------------------------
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
            try:
                applied = self.catalog.import_file(Path(selected))
            except CatalogReduction as change:
                if not self.review_reduction(change):
                    return
                applied = self.catalog.import_file(Path(selected), approval=change.approval)
        except (OSError, CatalogError, sqlite3.Error) as exc:
            messagebox.showerror("Importar catálogo", f"{exc}\n\nLa copia anterior sigue disponible.", parent=self.root)
        else:
            if applied:
                self.last_verified = None
            self.catalog_changed()
            text = "Se guardó el catálogo en esta computadora." if applied else "El catálogo ya está actualizado."
            messagebox.showinfo("Importar catálogo", text, parent=self.root)

    def catalog_changed(self, *, background=False):
        revision = self.catalog.revision()
        if revision != self.revision:
            self.reduction = None
        if revision != self.revision and self.cart_window is not None:
            self.cart_window.grid_view.clear_photos()
            self.cart_window.line_photos.clear()
        if not background or revision != self.revision:
            self.revision = revision
            self.refresh(keep_selection=background)
            if self.labels is not None and self.labels.winfo_exists():
                self.labels.refresh()
            if self.cart_window is not None:
                self.cart_window.refresh_categories()

    def scheduled_sync(self):
        self.start_sync()
        self.sync_timer = self.root.after(SYNC_INTERVAL_MS, self.scheduled_sync)

    def stop_scheduling(self, event):
        if event.widget is self.root:
            for callback in (self.sync_timer, self.sync_poll, self.pill_timer):
                if callback is not None:
                    self.root.after_cancel(callback)

    def review_reduction(self, change):
        self.reviewing = True
        dialog = tk.Toplevel(self.root)
        dialog.title("Revisar baja de productos")
        dialog.transient(self.root)
        source, target = change.approval
        ttk.Label(dialog, text=f"Faltan {len(change.missing)} productos · {source[:10]} → {target[:10]}\n"
                  "Conservamos el catálogo actual. Aceptá solo si el comercio autorizó estas bajas.",
                  padding=12).pack()
        accepted = False

        def accept():
            nonlocal accepted
            accepted = True
            dialog.destroy()

        buttons = ttk.Frame(dialog, padding=10)
        buttons.pack(side="bottom", fill="x")
        ttk.Button(buttons, text="Conservar catálogo", command=dialog.destroy).pack(side="left")
        ttk.Button(buttons, text="Aceptar baja autorizada", command=accept).pack(side="right")
        rows = ScrolledText(dialog, width=72, height=14, wrap="word")
        rows.insert("1.0", "\n".join(change.missing))
        rows.configure(state="disabled")
        rows.pack(fill="both", expand=True)
        dialog.bind("<Escape>", lambda event: dialog.destroy())
        dialog.grab_set()
        try:
            self.root.wait_window(dialog)
        finally:
            self.reviewing = False
        return accepted

    def review_or_sync(self):
        change = self.reduction
        if change is None:
            self.start_sync()
        elif self.sync_job is None and self.review_reduction(change):
            self.start_sync(approval=change.approval)

    def start_sync(self, backup_path=None, *, approval=None):
        if self.sync_job is not None or self.reviewing:
            return
        result = self.sync_job = SimpleQueue()
        self.sync_button.state(["disabled"])
        self.sync_status.configure(text="DYS · Migrando catálogo…" if backup_path else "DYS · Consultando catálogo…")
        self.show_catalog_status()

        def run():
            try:
                outcome = sync_catalog(self.catalog, self.ca_path, test_backup=backup_path, approval=approval)
            except CatalogReduction as exc:
                result.put((None, exc.with_traceback(None)))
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
        checked = datetime.now().astimezone()
        last_check = f" · {checked:%H:%M}"
        if error:
            if isinstance(error, CatalogReduction):
                self.reduction = error
            self.sync_failed = True
            self.sync_status.configure(text=f"DYS · Sin validar: {error}{last_check}")
            if backup_path:
                messagebox.showerror("Cambio de perfil", error, parent=self.root)
        elif outcome is SyncResult.OTHER_PROFILE:
            self.sync_status.configure(text="DYS · Catálogo de prueba local.")
        elif outcome is SyncResult.BUSY:
            self.sync_status.configure(text="DYS · Otra instancia está sincronizando.")
        else:
            self.reduction = None
            self.last_verified = datetime.now(timezone.utc)
            self.sync_failed = False
            self.catalog_changed(background=True)
            if backup_path:
                self.sync_status.configure(text=f"DYS · Disponible{last_check}. Respaldo guardado en {backup_path}.")
            else:
                self.sync_status.configure(text=f"DYS · Conexión privada OK{last_check}")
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
