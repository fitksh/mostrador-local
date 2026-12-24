"""Pantalla de venta: buscador con fotos, rubros y pedido en curso, pensada para teclado, lector y mouse."""

import sqlite3
import tkinter as tk
from datetime import datetime
from collections import OrderedDict
from tkinter import messagebox, simpledialog, ttk

from PIL import Image, ImageTk

from mostrador import theme
from mostrador.window_placement import CenteredDialog
from mostrador.amount_input import amount_entry
from mostrador.cart import MAX_UNITS, CartError, money, product_line
from mostrador.catalog import SALE_UNITS, Catalog, format_price
from mostrador.photos import PhotoWindow, read_photo
from mostrador.product_grid import ProductGrid, fit_lines, short_presentation
from mostrador.checkout import CheckoutStore
from mostrador.checkout_dialog import CheckoutDialog
from mostrador.drafts import DraftCart
from mostrador.expiries import ExpiryChecks
from mostrador.scale import ScaleError
from mostrador.scale_panel import ScalePanel, weight_text


FAVORITE_KEYS = range(5, 9)


def caption(name: str, presentation: str) -> str:
    presentation = short_presentation(name, presentation)
    return f"{name} · {presentation}" if presentation else name


def order_number(order):
    return f"#{order.id[:8].upper()}"


def confirm_cancel(parent, order):
    return messagebox.askyesno(
        "Cancelar pedido", f"¿Cancelar el pedido {order_number(order)} de {money(order.total)}?",
        default=messagebox.NO, parent=parent,
    )


class PausedOrdersDialog(CenteredDialog):
    def __init__(self, parent, orders, *, has_current):
        self.orders = {order.id: order for order in orders}
        self.has_current = has_current
        super().__init__(parent, title="Pedidos pausados")

    def body(self, parent):
        columns = (
            ("number", "Pedido", 94, "w"), ("summary", "Primer renglón", 205, "w"),
            ("time", "Pausado", 105, "center"), ("total", "Total", 105, "e"),
        )
        self.table = ttk.Treeview(parent, columns=[column[0] for column in columns],
                                  show="headings", selectmode="browse", height=8)
        for key, label, width, anchor in columns:
            self.table.heading(key, text=label, anchor=anchor)
            self.table.column(key, width=width, minwidth=55, anchor=anchor)
        scroll = ttk.Scrollbar(parent, orient="vertical", command=self.table.yview)
        self.table.configure(yscrollcommand=scroll.set)
        scroll.pack(side="right", fill="y")
        self.table.pack(side="left", fill="both", expand=True)
        for order in self.orders.values():
            line = order.lines[0]
            paused_at = datetime.fromisoformat(order.updated_at).astimezone().strftime("%d/%m %H:%M")
            self.table.insert("", "end", iid=order.id, values=(
                order_number(order), line.description or line.category_name, paused_at, money(order.total),
            ))
        first = next(iter(self.orders))
        self.table.selection_set(first)
        self.table.focus(first)
        self.table.bind("<Double-1>", self.recover_row)
        return self.table

    def buttonbox(self):
        buttons = ttk.Frame(self, padding=(5, 0, 5, 5))
        buttons.pack(fill="x")
        text = "Pausar actual y recuperar" if self.has_current else "Recuperar"
        self.recover_button = ttk.Button(buttons, text=text, command=self.ok, style="Primary.TButton")
        self.recover_button.pack(side="left")
        self.cancel_button = ttk.Button(buttons, text="Cancelar pedido…", command=self.cancel_order)
        self.cancel_button.pack(side="left", padx=6)
        ttk.Button(buttons, text="Cerrar", command=self.cancel).pack(side="right")
        self.bind("<Return>", self.ok)
        self.bind("<Escape>", self.cancel)

    def recover_row(self, event):
        if self.table.identify_row(event.y):
            self.ok()

    def validate(self):
        return bool(self.table.selection())

    def apply(self):
        self.result = self.orders[self.table.selection()[0]], False

    def cancel_order(self):
        if selection := self.table.selection():
            order = self.orders[selection[0]]
            if confirm_cancel(self, order):
                self.result = order, True
                self.cancel()




LINE_PHOTO = 46
TICKET_WIDTH = 392
RAIL_WIDTH = 176
ALL_CATEGORIES = 0


def line_caption(line):
    if line.product is not None:
        return caption(line.product.name, line.product.presentation)
    return f"{line.category_name} · {line.description}" if line.description else line.category_name


def line_detail(line):
    if line.net_grams is not None:
        return f"{weight_text(line.net_grams)} × {money(line.reference_price)} / {SALE_UNITS[line.price_base]}"
    if line.product is None:
        return "Venta rápida"
    return f"{money(line.reference_price)} c/u"


class CategoryRail(tk.Frame):
    """Columna de rubros para filtrar la grilla con un clic."""

    def __init__(self, parent, on_select):
        super().__init__(parent, background=theme.SURFACE, width=RAIL_WIDTH, highlightthickness=1,
                         highlightbackground=theme.BORDER)
        self.pack_propagate(False)
        self.on_select = on_select
        self.selected = ALL_CATEGORIES
        self.items = {}
        tk.Label(self, text="RUBROS", background=theme.SURFACE, foreground=theme.SUBTLE,
                 font=(theme.FAMILY, 8, "bold"), anchor="w", padx=14, pady=10).pack(fill="x")
        self.canvas = tk.Canvas(self, background=theme.SURFACE, highlightthickness=0, width=RAIL_WIDTH - 2)
        self.canvas.pack(fill="both", expand=True)
        self.inner = tk.Frame(self.canvas, background=theme.SURFACE)
        self.window = self.canvas.create_window(0, 0, window=self.inner, anchor="nw")
        self.inner.bind("<Configure>", lambda _e: self.canvas.configure(scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(self.window, width=e.width))
        for widget in (self.canvas, self.inner):
            widget.bind("<MouseWheel>", self.wheel)

    def wheel(self, event):
        self.canvas.yview_scroll(int(-event.delta / 120) * 2, "units")
        return "break"

    def set_categories(self, categories: dict[int, str]):
        for child in self.inner.winfo_children():
            child.destroy()
        self.items = {}
        if self.selected not in categories:
            self.selected = ALL_CATEGORIES
        for key, name in [(ALL_CATEGORIES, "Todos los productos"), *categories.items()]:
            label = tk.Label(self.inner, text=name, anchor="w", padx=14, pady=7, cursor="hand2",
                             font=(theme.FAMILY, 10), wraplength=RAIL_WIDTH - 30, justify="left")
            label.pack(fill="x")
            label.bind("<Button-1>", lambda _e, k=key: self.select(k))
            label.bind("<MouseWheel>", self.wheel)
            label.bind("<Enter>", lambda _e, k=key: self.paint(k, hover=True))
            label.bind("<Leave>", lambda _e, k=key: self.paint(k))
            self.items[key] = label
            self.paint(key)

    def paint(self, key, *, hover=False):
        label = self.items.get(key)
        if label is None:
            return
        if key == self.selected:
            label.configure(background=theme.TEAL, foreground="white", font=(theme.FAMILY, 10, "bold"))
        else:
            label.configure(background=theme.TEAL_SOFT if hover else theme.SURFACE, foreground=theme.TEXT,
                            font=(theme.FAMILY, 10))

    def select(self, key):
        previous, self.selected = self.selected, key
        self.paint(previous)
        self.paint(key)
        self.on_select(key)


class SalePanel(tk.Frame):
    """Pantalla principal de venta.

    Izquierda: rubros. Centro: buscador y grilla de productos con foto. Derecha: pedido en curso,
    balanza, venta rápida, total y cobro. Conserva los atajos del carrito anterior.
    """

    def __init__(self, parent, catalog: Catalog, cart: DraftCart, arca, *, intake=None, on_change=None):
        super().__init__(parent, background=theme.BG)
        self.catalog = catalog
        self.cart = cart
        self.checkout = CheckoutStore(cart.store)
        self.expiries = ExpiryChecks(arca, self.after, self.show_expiry)
        self.expiry_labels = {}
        self.arca = arca
        self.intake = intake
        self.on_change = on_change
        self.query = tk.StringVar(self)
        self.detail = tk.StringVar(self)
        self.status = tk.StringVar(self)
        self.total = tk.StringVar(self)
        self.order_label = tk.StringVar(self)
        self.amount = tk.StringVar(self)
        self.description = tk.StringVar(self)
        self.paused_count = tk.StringVar(self)
        self.results = {}
        self.category_ids = []
        self.category_filter = ALL_CATEGORIES
        self.selected_index = None
        self.line_photos = OrderedDict()
        self.photo_window = None
        self.status_job = None

        self.columnconfigure(1, weight=1)
        self.rowconfigure(0, weight=1)
        self.rail = CategoryRail(self, self.filter_category)
        self.rail.grid(row=0, column=0, sticky="ns", padx=(14, 0), pady=14)
        self.build_catalog(self)
        self.build_ticket(self)

        self.bind_all_keys()
        self.compact = None
        self.bind("<Configure>", self.adapt_layout, add="+")
        self.query.trace_add("write", self.search_changed)
        self.refresh_categories()
        self.refresh_search()
        self.refresh_lines()
        if self.cart.lines:
            self.set_status("Se recuperó el pedido en curso.")

    # Construcción ----------------------------------------------------------
    def build_catalog(self, parent):
        area = tk.Frame(parent, background=theme.BG)
        area.grid(row=0, column=1, sticky="nsew", padx=14, pady=14)
        area.rowconfigure(2, weight=1)
        area.columnconfigure(0, weight=1)

        bar = tk.Frame(area, background=theme.BG)
        bar.grid(row=0, column=0, sticky="ew")
        bar.columnconfigure(0, weight=1)
        holder = tk.Frame(bar, background=theme.SURFACE, highlightthickness=2, highlightbackground=theme.BORDER,
                          highlightcolor=theme.TEAL)
        holder.grid(row=0, column=0, sticky="ew")
        holder.columnconfigure(1, weight=1)
        tk.Label(holder, text="⌕", background=theme.SURFACE, foreground=theme.MUTED,
                 font=(theme.FAMILY, 16)).grid(row=0, column=0, padx=(12, 4))
        self.search = tk.Entry(holder, textvariable=self.query, relief="flat", background=theme.SURFACE,
                               foreground=theme.TEXT, font=(theme.FAMILY, 15), insertbackground=theme.TEXT,
                               highlightthickness=0, borderwidth=0)
        self.search.grid(row=0, column=1, sticky="ew", ipady=9)
        self.search.bind("<FocusIn>", lambda _e: holder.configure(highlightbackground=theme.TEAL))
        self.search.bind("<FocusOut>", lambda _e: holder.configure(highlightbackground=theme.BORDER))
        self.placeholder = tk.Label(holder, text="Buscá por nombre o escaneá el código de barras",
                                    background=theme.SURFACE, foreground=theme.SUBTLE, font=(theme.FAMILY, 13))
        self.placeholder.bind("<Button-1>", lambda _e: self.focus_search())
        self.placeholder_holder = holder
        clear = tk.Label(holder, text="✕", background=theme.SURFACE, foreground=theme.SUBTLE, cursor="hand2",
                         font=(theme.FAMILY, 12), padx=12)
        clear.grid(row=0, column=2)
        clear.bind("<Button-1>", lambda _e: (self.clear_search(), self.focus_search()))
        self.search.bind("<Return>", self.submit_search)
        self.search.bind("<Down>", self.focus_results)
        self.search.bind("<Escape>", self.clear_search)

        self.favorite_button = ttk.Menubutton(bar, text="★ Favoritos", style="Toolbar.TMenubutton")
        self.favorite_button.grid(row=0, column=1, padx=(10, 0), sticky="ns")
        self.favorite_menu = tk.Menu(self.favorite_button, tearoff=False, postcommand=self.fill_favorites)
        self.favorite_button.configure(menu=self.favorite_menu)

        hints = tk.Frame(area, background=theme.BG)
        hints.grid(row=1, column=0, sticky="ew", pady=(8, 2))
        tk.Label(hints, textvariable=self.detail, background=theme.BG, foreground=theme.MUTED,
                 font=(theme.FAMILY, 9), anchor="w").pack(side="left")
        self.match_actions = tk.Frame(hints, background=theme.BG)
        self.match_actions.pack(side="right")
        self.rapid_button = ttk.Button(self.match_actions, text="Venta rápida · F3", command=self.open_quick_search)
        self.intake_button = ttk.Button(self.match_actions, text="Pedir alta…", command=self.open_intake)
        self.shortage_button = ttk.Button(self.match_actions, text="Avisar faltante…", command=self.open_shortage)

        self.grid_view = ProductGrid(area, self.catalog.thumbnails, on_activate=self.activate_card,
                                     on_context=self.card_menu, on_zoom=self.show_photo)
        self.grid_view.grid(row=2, column=0, sticky="nsew")
        self.matches = self.grid_view.canvas
        self.matches.bind("<Key>", self.type_into_search, add="+")
        self.matches.bind("<Escape>", lambda _e: self.focus_search())

    def build_ticket(self, parent):
        self.ticket = ticket = tk.Frame(parent, background=theme.SURFACE, width=TICKET_WIDTH, highlightthickness=1,
                          highlightbackground=theme.BORDER)
        ticket.grid(row=0, column=2, sticky="ns", padx=(0, 14), pady=14)
        ticket.grid_propagate(False)
        ticket.columnconfigure(0, weight=1)
        ticket.rowconfigure(1, weight=1)

        header = tk.Frame(ticket, background=theme.SURFACE)
        header.grid(row=0, column=0, sticky="ew", padx=16, pady=(14, 8))
        self.paused_button = ttk.Button(header, textvariable=self.paused_count, command=self.show_paused,
                                        style="Ghost.TButton", width=0, padding=(4, 4))
        self.paused_button.grid(row=1, column=1, sticky="e")
        header.columnconfigure(0, weight=1)

        tk.Label(header, textvariable=self.order_label, background=theme.SURFACE, foreground=theme.NAVY,
                 font=(theme.FAMILY, 14, "bold")).grid(row=0, column=0, columnspan=2, sticky="w")
        self.paused_notice = tk.Label(ticket, text="No hay pedidos pausados todavía",
                                      background=theme.NAVY, foreground="white",
                                      font=(theme.FAMILY, 10, "bold"), padx=10, pady=7)
        self.notice_timer = None

        lines = tk.Frame(ticket, background=theme.SURFACE)
        lines.grid(row=1, column=0, sticky="nsew")
        lines.columnconfigure(0, weight=1)
        lines.rowconfigure(0, weight=1)
        self.lines_canvas = tk.Canvas(lines, background=theme.SURFACE, highlightthickness=0)
        self.lines_canvas.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(lines, orient="vertical", command=self.lines_canvas.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.lines_canvas.configure(yscrollcommand=scroll.set)
        self.lines_frame = tk.Frame(self.lines_canvas, background=theme.SURFACE)
        self.lines_window = self.lines_canvas.create_window(0, 0, window=self.lines_frame, anchor="nw")
        self.lines_frame.bind("<Configure>", lambda _e: self.lines_canvas.configure(
            scrollregion=self.lines_canvas.bbox("all")))
        self.lines_canvas.bind("<Configure>", lambda e: self.lines_canvas.itemconfigure(
            self.lines_window, width=e.width))
        self.lines_canvas.bind("<MouseWheel>", self.wheel_lines)

        # Cantidad y quitar están en cada línea; estos botones quedan para teclado y accesibilidad.
        self.quantity_button = ttk.Button(ticket, text="Cantidad…", command=self.edit_quantity)
        self.remove_button = ttk.Button(ticket, text="Quitar", command=self.remove_selected)
        self.undo_button = ttk.Button(header, text="↶ Deshacer", command=self.undo, style="Ghost.TButton")
        self.undo_button.grid(row=1, column=0, sticky="w")

        self.expiry_status = tk.Label(ticket, text="Vencimiento sin datos", background=theme.SURFACE,
                                      foreground=theme.MUTED, font=(theme.FAMILY, 9))
        self.scale = ScalePanel(ticket, self.catalog.path.with_name("balanza.json"))
        self.scale.grid(row=3, column=0, sticky="ew", padx=16, pady=(10, 0))
        self.capture_button = ttk.Button(self.scale, text="Capturar peso · Enter", style="Accent.TButton",
                                         command=self.capture_weight)
        self.capture_button.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.capture_button.grid_remove()
        # La balanza sigue leyendo en segundo plano; la tarjeta aparece sólo al pesar.
        self.scale.grid_remove()
        self.bind("<Map>", self.map_scale)
        self.bind("<Unmap>", self.unmap_scale)

        self.quick = tk.Frame(ticket, background=theme.TEAL_SOFT, padx=12, pady=10)
        self.quick.grid(row=4, column=0, sticky="ew", padx=16, pady=(10, 0))
        self.quick.columnconfigure(1, weight=1)
        tk.Label(self.quick, text="VENTA RÁPIDA · F3", background=theme.TEAL_SOFT, foreground=theme.TEAL,
                 font=(theme.FAMILY, 8, "bold")).grid(row=0, column=0, columnspan=3, sticky="w")
        tk.Label(self.quick, text="Rubro", background=theme.TEAL_SOFT).grid(row=1, column=0, sticky="w", pady=2)
        self.category = ttk.Combobox(self.quick, state="readonly", postcommand=self.refresh_categories)
        self.category.grid(row=1, column=1, columnspan=2, sticky="ew", pady=2)
        self.category.bind("<<ComboboxSelected>>", lambda _: self.amount_entry.focus_set())
        tk.Label(self.quick, text="Importe $", background=theme.TEAL_SOFT).grid(row=2, column=0, sticky="w", pady=2)
        self.amount_entry = ttk.Entry(self.quick, textvariable=self.amount, width=10, font=(theme.FAMILY, 12))
        self.amount_entry.grid(row=2, column=1, sticky="ew", pady=2)
        amount_entry(self.amount_entry, self.amount)
        ttk.Button(self.quick, text="Agregar", style="Accent.TButton", command=self.add_open).grid(
            row=2, column=2, padx=(6, 0))
        tk.Label(self.quick, text="Detalle", background=theme.TEAL_SOFT).grid(row=3, column=0, sticky="w", pady=2)
        description_entry = ttk.Entry(self.quick, textvariable=self.description)
        description_entry.grid(row=3, column=1, columnspan=2, sticky="ew", pady=2)
        for entry in (self.amount_entry, description_entry):
            entry.bind("<Return>", self.add_open)
            entry.bind("<Escape>", lambda _e: self.close_quick())
        self.quick.grid_remove()

        totals = tk.Frame(ticket, background=theme.SURFACE)
        totals.grid(row=5, column=0, sticky="ew", padx=16, pady=(12, 0))
        tk.Label(totals, text="Total", background=theme.SURFACE, foreground=theme.MUTED,
                 font=(theme.FAMILY, 13)).pack(side="left", anchor="s")
        self.total_label = tk.Label(totals, textvariable=self.total, background=theme.SURFACE,
                                    foreground=theme.NAVY, font=(theme.FAMILY, 26, "bold"))
        self.total_label.pack(side="right")

        self.checkout_button = ttk.Button(ticket, text="Cobrar  ·  F4", style="Big.Success.TButton",
                                          command=self.open_checkout)
        self.checkout_button.grid(row=6, column=0, sticky="ew", padx=16, pady=(8, 6))
        actions = tk.Frame(ticket, background=theme.SURFACE)
        actions.grid(row=7, column=0, sticky="ew", padx=16, pady=(0, 8))
        actions.columnconfigure((0, 1), weight=1)
        self.pause_button = ttk.Button(actions, text="Pausar pedido", command=self.pause)
        self.pause_button.grid(row=0, column=0, sticky="ew", padx=(0, 4))
        self.cancel_order_button = ttk.Button(actions, text="Cancelar pedido…", command=self.cancel_active)
        self.cancel_order_button.grid(row=0, column=1, sticky="ew", padx=(4, 0))
        self.status_label = tk.Label(ticket, textvariable=self.status, background=theme.SURFACE,
                                     foreground=theme.MUTED, font=(theme.FAMILY, 9), wraplength=TICKET_WIDTH - 36,
                                     justify="left", anchor="w")
        self.status_label.grid(row=8, column=0, sticky="ew", padx=16, pady=(0, 12))

    def bind_all_keys(self):
        top = self.winfo_toplevel()
        top.bind("<Control-f>", self.focus_search, add="+")
        top.bind("<F2>", self.focus_search, add="+")
        top.bind("<Control-z>", self.undo, add="+")
        top.bind("<F3>", self.open_quick_search, add="+")
        top.bind("<F4>", self.open_checkout, add="+")
        for slot in FAVORITE_KEYS:
            top.bind(f"<F{slot}>", lambda _event, key=slot: self.add_favorite(key), add="+")
        for widget in (self.matches, self.lines_canvas):
            widget.bind("<Delete>", self.remove_selected)
            widget.bind("<plus>", lambda _e: self.step_quantity(1))
            widget.bind("<KP_Add>", lambda _e: self.step_quantity(1))
            widget.bind("<minus>", lambda _e: self.step_quantity(-1))
            widget.bind("<KP_Subtract>", lambda _e: self.step_quantity(-1))

    def adapt_layout(self, event):
        """Ajusta columnas y tamaños para netbooks de 1024 a 1366 px."""
        if event.widget is not self:
            return
        compact = event.width < 1240, event.height < 620
        if compact == self.compact:
            return
        self.compact = compact
        narrow, short = compact
        self.rail.configure(width=140 if narrow else RAIL_WIDTH)
        ticket_width = 336 if narrow else TICKET_WIDTH
        self.ticket.configure(width=ticket_width)
        self.ticket.rowconfigure(1, minsize=96 if short else 140)
        self.scale.set_compact(narrow or short, ticket_width - 60)
        for label in self.rail.items.values():
            label.configure(wraplength=(110 if narrow else RAIL_WIDTH - 30))
        self.status_label.configure(wraplength=ticket_width - 36)
        self.total_label.configure(font=(theme.FAMILY, 20 if short else 26, "bold"))
        ttk.Style(self).configure("Big.Success.TButton", padding=(16, 7 if short else 12),
                                  font=(theme.FAMILY, 13 if short else 15, "bold"))

    # Ciclo de vida ---------------------------------------------------------
    def show(self):
        try:
            if self.cart.reload():
                self.order_changed("Se actualizó el pedido en curso.")
        except sqlite3.Error as error:
            self.show_cart_error(error)
        self.refresh_search(keep_selection=True)
        self.refresh_categories()
        self.focus_search()

    def map_scale(self, event):
        if event.widget is self:
            self.scale.start()

    def unmap_scale(self, event):
        if event.widget is self:
            self.scale.stop()

    def set_status(self, message, *, tone="muted"):
        colors = {"muted": theme.MUTED, "ok": theme.GREEN, "error": theme.RED}
        self.status_label.configure(foreground=colors[tone])
        self.status.set(message)

    def show_cart_error(self, error):
        if isinstance(error, sqlite3.Error):
            self.set_status("No se pudo guardar o leer el pedido. Volvé a intentar.", tone="error")
        else:
            self.set_status(str(error), tone="error")

    def order_changed(self, message):
        self.clear_search()
        self.amount.set("")
        self.description.set("")
        self.close_quick()
        self.selected_index = None
        self.refresh_lines()
        self.set_status(message, tone="ok")
        self.focus_search()

    # Búsqueda y grilla -----------------------------------------------------
    def update_placeholder(self):
        if self.query.get():
            self.placeholder.place_forget()
        else:
            self.placeholder.place(in_=self.search, x=2, rely=0.5, anchor="w")

    def search_changed(self, *_args):
        if self.query.get() and self.scale.product is not None:
            self.select_weight(None)
            self.set_status("")
        self.refresh_search()

    def filter_category(self, key):
        self.category_filter = key
        self.refresh_search()
        self.focus_search()

    def refresh_search(self, *_args, keep_selection=False):
        self.update_placeholder()
        text = self.query.get()[:240]
        rows = self.catalog.search(text, include_internal=True)
        if self.category_filter != ALL_CATEGORIES:
            rows = [row for row in rows if row["category_id"] == self.category_filter]
        self.results = {str(row["id"]): row for row in rows}
        if text.strip():
            empty = "No encontramos productos con esa búsqueda.\nProbá con otra palabra, usá Venta rápida (F3) o pedí el alta."
        else:
            empty = "No hay productos en este rubro." if self.category_filter else "Esperando el catálogo de Dulce y Salado."
        self.grid_view.set_rows(rows, empty_text=empty, keep_scroll=keep_selection)
        self.show_match()

    def selected_row(self):
        row = self.grid_view.highlighted()
        return self.results.get(str(row["id"])) if row is not None else None

    def show_match(self, _event=None):
        row = self.selected_row()
        for button in (self.rapid_button, self.intake_button, self.shortage_button):
            button.pack_forget()
        if self.intake is not None:
            if row is None and self.query.get().strip():
                self.rapid_button.pack(side="left", padx=(0, 6))
                self.intake_button.pack(side="left")
        total = len(self.results)
        if total == 0:
            self.detail.set("Sin resultados." if self.query.get().strip() else "")
        elif self.query.get().strip():
            self.detail.set(f"{total} resultado{'s' if total != 1 else ''} · Enter agrega el primero · ↓ para elegir")
        else:
            self.detail.set(f"{total} productos · Clic en la tarjeta para agregar · Clic derecho para más opciones")

    def type_into_search(self, event):
        if event.char and event.char.isprintable() and event.char not in "+-" and not event.state & 0x4:
            self.search.focus_set()
            self.search.insert("end", event.char)
            return "break"

    def focus_search(self, _event=None):
        self.search.focus_set()
        self.search.selection_range(0, "end")
        self.grid_view.draw_highlight()
        return "break"

    def clear_search(self, _event=None):
        self.query.set("")
        if self.scale.product is not None:
            self.select_weight(None)
            self.set_status("")
        return "break"

    def focus_results(self, _event=None):
        self.grid_view.focus_grid()
        return "break"

    def submit_search(self, _event=None):
        if not self.query.get().strip():
            if self.scale.product is not None:
                self.capture_weight()
            return "break"
        self.refresh_search(keep_selection=True)
        rows = list(self.results.values())
        if rows and rows[0]["match_rank"]:
            if len(rows) == 1 or rows[0]["match_rank"] > rows[1]["match_rank"]:
                return self.add_product(rows[0])
            self.set_status("El código coincide con varias fichas. Elegí una con ↓ o con el mouse.")
        elif len(rows) == 1:
            return self.add_product(self.catalog.sale_product(rows[0]["id"]))
        elif rows:
            self.set_status("Elegí el producto con ↓ y Enter, o con un clic.")
        else:
            self.set_status("Sin coincidencias. Podés usar Venta rápida (F3) o pedir el alta.", tone="error")
        return self.focus_search()

    def activate_card(self, row):
        self.show_match()
        return self.add_product(self.catalog.sale_product(row["id"]))

    def add_selected(self, _event=None):
        row = self.selected_row()
        if row is not None:
            return self.add_product(self.catalog.sale_product(row["id"]))
        return "break"

    def card_menu(self, row, event):
        menu = tk.Menu(self, tearoff=False)
        menu.add_command(label="Agregar al pedido", command=lambda: self.activate_card(row))
        menu.add_command(label="Ver foto", command=lambda: self.show_photo(row))
        favorites = tk.Menu(menu, tearoff=False)
        for slot in FAVORITE_KEYS:
            favorites.add_command(label=f"F{slot}", command=lambda key=slot: self.set_favorite(key, row["id"]))
        menu.add_cascade(label="Asignar a tecla favorita", menu=favorites)
        if self.intake is not None and row["active"]:
            menu.add_separator()
            menu.add_command(label="Avisar faltante…", command=lambda: self.open_shortage(row))
        menu.tk_popup(event.x_root, event.y_root)

    def show_photo(self, row):
        thumbnail = self.catalog.thumbnail(row["id"])
        image = read_photo(thumbnail)
        if image is None:
            self.set_status("Este producto todavía no tiene foto en Dulce y Salado.")
            return
        if self.photo_window is not None and self.photo_window.winfo_exists():
            self.photo_window.destroy()
        self.photo_window = PhotoWindow(self.winfo_toplevel(), row["name"], image)
        if row["internal_code"] is not None:
            self.photo_window.request_photo(self.catalog.path.parent, row["id"], thumbnail)

    def open_quick_search(self, _event=None):
        if not self.results and not self.description.get().strip():
            self.description.set(self.query.get().strip()[:180])
        return self.focus_open()

    def open_intake(self):
        if self.intake is not None:
            self.intake("create", search=self.query.get().strip()[:180])

    def open_shortage(self, row=None):
        row = row or self.selected_row()
        row = self.catalog.sale_product(row["id"]) if row is not None else None
        if row is not None and row["active"] and self.intake is not None:
            self.intake("restock", product=row)

    # Agregar ---------------------------------------------------------------
    def add_product(self, row):
        self.select_weight(None)
        try:
            if row is not None and row["sale_mode"] == "weight":
                line = product_line(row)
                self.query.set("")
                self.select_weight(line)
                self.set_status("Poné el producto en la balanza y pulsá Enter cuando el peso esté estable.")
                return self.focus_search()
            index = self.cart.add_product(row)
        except (CartError, sqlite3.Error) as error:
            self.show_cart_error(error)
            if self.focus_get() == self.search:
                self.focus_search()
        else:
            self.added(index)
        return "break"

    def select_weight(self, line):
        self.scale.select_product(line)
        if line is None:
            self.capture_button.grid_remove()
            self.scale.grid_remove()
        else:
            self.scale.grid()
            self.capture_button.grid()

    def capture_weight(self):
        selected = self.scale.product
        if selected is None:
            return
        try:
            current = product_line(self.catalog.sale_product(selected.product.id))
            if current.product.sale_mode != "weight":
                raise CartError("Cambió la forma de venta. Volvé a buscar el producto.")
        except CartError as error:
            self.select_weight(None)
            self.set_status(str(error), tone="error")
            return
        if current != selected:
            self.select_weight(current)
            self.set_status("Se actualizó la ficha. Revisá el precio y pulsá Enter.")
            return
        try:
            grams = self.scale.current_grams()
            index = self.cart.add_weight(current, grams)
        except (CartError, ScaleError, sqlite3.Error) as error:
            self.show_cart_error(error)
            return
        self.scale.mark_captured()
        self.select_weight(None)
        self.added(index)

    def added(self, index):
        self.selected_index = index
        self.refresh_lines(select=index)
        line = self.cart.lines[index]
        self.set_status(f"✓ Agregado: {(line.description or line.category_name)[:120]}", tone="ok")
        self.query.set("")
        self.focus_search()

        if line.product is not None:
            self.expiries.check(line.product.id)

    def update_expiry_status(self):
        if None in self.expiries.messages.values():
            if not self.expiry_status.winfo_manager():
                self.expiry_status.grid(row=2, column=0, sticky="w", padx=16)
        else:
            self.expiry_status.grid_remove()

    def show_expiry(self, product_id, message):
        self.update_expiry_status()
        for label in self.expiry_labels.get(product_id, []):
            if message:
                label.configure(text=message)
                label.grid(row=2, column=0, columnspan=3, sticky="w")
            else:
                label.grid_remove()
        index = self.selected_index
        if message and index is not None:
            product = self.cart.lines[index].product
            if product and product.id == product_id:
                self.lines_canvas.update_idletasks()
                self.see_line(index)

    # Venta rápida ----------------------------------------------------------
    def refresh_categories(self):
        index = self.category.current()
        selected = self.category_ids[index] if 0 <= index < len(self.category_ids) else None
        categories = self.catalog.sale_categories()
        self.category_ids = list(categories)
        names = list(categories.values())
        self.category.configure(values=[
            f"{name} (#{key})" if names.count(name) > 1 else name for key, name in categories.items()
        ])
        if selected in categories:
            self.category.current(self.category_ids.index(selected))
        else:
            self.category.set("")
        if set(self.rail.items) != {ALL_CATEGORIES, *categories}:
            self.rail.set_categories(categories)

    def focus_open(self, _event=None):
        self.select_weight(None)
        self.refresh_categories()
        self.quick.grid()
        if self.category.current() < 0:
            self.category.focus_set()
        else:
            self.amount_entry.focus_set()
        return "break"

    def close_quick(self):
        self.quick.grid_remove()

    def add_open(self, _event=None):
        self.select_weight(None)
        index = self.category.current()
        category_id = self.category_ids[index] if 0 <= index < len(self.category_ids) else 0
        category_name = self.catalog.sale_categories().get(category_id, "")
        try:
            index = self.cart.add_open(category_id, category_name, self.amount.get(), self.description.get())
        except (CartError, sqlite3.Error) as error:
            self.show_cart_error(error)
            if not category_name:
                self.focus_open()
        else:
            self.amount.set("")
            self.description.set("")
            self.close_quick()
            self.added(index)
        return "break"

    # Favoritos -------------------------------------------------------------
    def fill_favorites(self):
        menu = self.favorite_menu
        menu.delete(0, "end")
        for child in menu.winfo_children():
            child.destroy()
        favorites = self.catalog.cart_favorites()
        remove = tk.Menu(menu, tearoff=False)
        for slot in FAVORITE_KEYS:
            product = self.catalog.sale_product(favorites[slot]) if slot in favorites else None
            name = product["name"][:40] if product else ("Ficha ausente" if slot in favorites else "Sin asignar")
            menu.add_command(label=f"F{slot} · {name}", command=lambda key=slot: self.add_favorite(key),
                             state="normal" if slot in favorites else "disabled")
            remove.add_command(label=f"F{slot}", command=lambda key=slot: self.clear_favorite(key),
                               state="normal" if slot in favorites else "disabled")
        menu.add_separator()
        menu.add_command(label="Para asignar: clic derecho sobre un producto", state="disabled")
        menu.add_cascade(label="Quitar asignación", menu=remove)

    def set_favorite(self, slot, product_id=None):
        if product_id is None:
            row = self.selected_row()
            if row is None:
                self.set_status("Elegí el producto que querés guardar como favorito.")
                return
            product_id = row["id"]
        try:
            line = product_line(self.catalog.sale_product(product_id))
            self.catalog.set_cart_favorite(slot, product_id)
        except CartError as error:
            self.set_status(str(error), tone="error")
        except sqlite3.Error:
            self.set_status("No se pudo guardar el favorito. Volvé a intentar.", tone="error")
        else:
            self.set_status(f"F{slot} · {line.description[:120]}", tone="ok")
            self.focus_search()

    def clear_favorite(self, slot):
        try:
            self.catalog.set_cart_favorite(slot, None)
        except sqlite3.Error:
            self.set_status("No se pudo quitar el favorito. Volvé a intentar.", tone="error")
        else:
            self.set_status(f"F{slot} quedó libre.")
            self.focus_search()

    def add_favorite(self, slot):
        product_id = self.catalog.cart_favorites().get(slot)
        if product_id is None:
            self.set_status(f"F{slot} está libre. Asignalo con clic derecho sobre un producto.")
            return "break"
        return self.add_product(self.catalog.sale_product(product_id))

    # Pedido ----------------------------------------------------------------
    def wheel_lines(self, event):
        self.lines_canvas.yview_scroll(int(-event.delta / 120) * 2, "units")
        return "break"

    def line_photo(self, product_id):
        if product_id not in self.line_photos:
            image = read_photo(self.catalog.thumbnail(product_id))
            photo = None
            if image is not None:
                image.thumbnail((LINE_PHOTO, LINE_PHOTO), Image.Resampling.LANCZOS)
                photo = ImageTk.PhotoImage(image, master=self)
            self.line_photos[product_id] = photo
            while len(self.line_photos) > 80:
                self.line_photos.popitem(last=False)
        return self.line_photos[product_id]

    def refresh_lines(self, select=None):
        self.expiry_labels.clear()
        self.expiries.keep(self.cart.order.id if self.cart.order else None,
                           {line.product.id for line in self.cart.lines if line.product})
        self.update_expiry_status()
        if select is not None:
            self.selected_index = select
        if self.selected_index is not None and self.selected_index >= len(self.cart.lines):
            self.selected_index = len(self.cart.lines) - 1 if self.cart.lines else None
        if self.selected_index is None and self.cart.lines:
            self.selected_index = len(self.cart.lines) - 1
        for child in self.lines_frame.winfo_children():
            child.destroy()
        if not self.cart.lines:
            empty = tk.Frame(self.lines_frame, background=theme.SURFACE)
            empty.pack(fill="x", pady=50)
            tk.Label(empty, text="🛒", background=theme.SURFACE, foreground=theme.BORDER,
                     font=(theme.FAMILY, 34)).pack()
            tk.Label(empty, text="El pedido está vacío", background=theme.SURFACE, foreground=theme.TEXT,
                     font=(theme.FAMILY, 11, "bold")).pack()
            tk.Label(empty, text="Tocá un producto o escaneá su código\npara agregarlo.", background=theme.SURFACE,
                     foreground=theme.MUTED, font=(theme.FAMILY, 9), justify="center").pack(pady=(2, 0))
        for index, line in enumerate(self.cart.lines):
            self.draw_line(index, line)
        self.lines_canvas.update_idletasks()
        if self.selected_index is not None:
            self.see_line(self.selected_index)
        self.total.set(money(self.cart.total))
        order = self.cart.order
        count = sum(line.quantity if line.net_grams is None and line.product else 1 for line in self.cart.lines)
        if order is not None:
            self.order_label.set(f"Pedido {order_number(order)} · {count} ítem{'s' if count != 1 else ''}")
        else:
            self.order_label.set("Nuevo pedido")
        try:
            paused = len(self.cart.store.paused())
        except sqlite3.Error:
            paused = 0
        self.paused_count.set(f"⏸ Pausados ({paused})" if paused else "⏸ Pausados")
        self.checkout_button.state(["!disabled"] if self.cart.lines else ["disabled"])
        self.pause_button.state(["!disabled"] if self.cart.lines else ["disabled"])
        self.cancel_order_button.state(["!disabled"] if order is not None else ["disabled"])
        self.update_line_buttons()
        if self.on_change is not None:
            self.on_change()

    def draw_line(self, index, line):
        selected = index == self.selected_index
        background = theme.SELECTED if selected else theme.SURFACE
        row = tk.Frame(self.lines_frame, background=background, padx=12, pady=8)
        row.pack(fill="x")
        tk.Frame(self.lines_frame, background=theme.BORDER, height=1).pack(fill="x", padx=12)
        row.columnconfigure(1, weight=1)
        photo = self.line_photo(line.product.id) if line.product is not None else None
        picture = tk.Label(row, background=theme.SURFACE_ALT, width=LINE_PHOTO, height=LINE_PHOTO)
        if photo is not None:
            picture.configure(image=photo, background=background)
        else:
            picture.configure(text="⚡" if line.product is None else "·", foreground=theme.SUBTLE,
                              font=(theme.FAMILY, 14), width=3, height=1)
        picture.grid(row=0, column=0, rowspan=2, sticky="n", padx=(0, 10))
        name = tk.Label(row, text=fit_lines(line_caption(line), theme_font(self).measure, 190, 2), anchor="w",
                        justify="left", background=background, foreground=theme.TEXT,
                        font=(theme.FAMILY, 10, "bold"))
        name.grid(row=0, column=1, sticky="w")
        tk.Label(row, text=line_detail(line), anchor="w", background=background, foreground=theme.MUTED,
                 font=(theme.FAMILY, 9)).grid(row=1, column=1, sticky="w")
        tk.Label(row, text=money(line.amount), background=background, foreground=theme.NAVY,
                 font=(theme.FAMILY, 11, "bold")).grid(row=0, column=2, sticky="ne", padx=(8, 0))
        controls = tk.Frame(row, background=background)
        controls.grid(row=1, column=2, sticky="e", pady=(4, 0))
        if line.product is not None:
            warning = tk.Label(row, background=background, foreground=theme.RED, wraplength=290,
                               justify="left", font=(theme.FAMILY, 10, "bold"))
            self.expiry_labels.setdefault(line.product.id, []).append(warning)
            message = self.expiries.messages.get(line.product.id)
            if message:
                warning.configure(text=message)
                warning.grid(row=2, column=0, columnspan=3, sticky="w")
        widgets = [row, picture, name]
        if line.product is not None and line.net_grams is None:
            minus = self.round_button(controls, "−", lambda i=index: self.step_quantity(-1, i), background)
            minus.pack(side="left")
            quantity = tk.Label(controls, text=str(line.quantity), width=3, background=background,
                                foreground=theme.TEXT, font=(theme.FAMILY, 11, "bold"), cursor="hand2")
            quantity.pack(side="left")
            quantity.bind("<Button-1>", lambda _e, i=index: self.edit_quantity(index=i))
            self.round_button(controls, "+", lambda i=index: self.step_quantity(1, i), background).pack(side="left")
        trash = self.round_button(controls, "🗑", lambda i=index: self.remove_line(i), background, danger=True)
        trash.pack(side="left", padx=(6, 0))
        for widget in widgets + [child for child in row.winfo_children() if isinstance(child, tk.Label)]:
            widget.bind("<Button-1>", lambda _e, i=index: self.select_line(i), add="+")
            widget.bind("<MouseWheel>", self.wheel_lines)

    @staticmethod
    def round_button(parent, text, command, background, *, danger=False):
        button = tk.Label(parent, text=text, width=2, background=background, cursor="hand2",
                          foreground=theme.RED if danger else theme.NAVY, font=(theme.FAMILY, 11, "bold"),
                          highlightthickness=1, highlightbackground=theme.BORDER)
        button.bind("<Button-1>", lambda _e: (command(), "break")[1])
        button.bind("<Enter>", lambda _e: button.configure(background=theme.RED_SOFT if danger else theme.TEAL_SOFT))
        button.bind("<Leave>", lambda _e: button.configure(background=background))
        return button

    def see_line(self, index):
        rows = [child for child in self.lines_frame.winfo_children() if child.winfo_height() > 2]
        if not rows or index >= len(rows):
            return
        total = max(1, self.lines_frame.winfo_height())
        top = rows[index].winfo_y() / total
        bottom = (rows[index].winfo_y() + rows[index].winfo_height()) / total
        first, last = self.lines_canvas.yview()
        if top < first:
            self.lines_canvas.yview_moveto(top)
        elif bottom > last:
            self.lines_canvas.yview_moveto(max(0, bottom - (last - first)))

    def select_line(self, index):
        self.selected_index = index
        self.refresh_lines()
        self.lines_canvas.focus_set()

    def selected_line(self):
        return self.selected_index if self.cart.lines else None

    def update_line_buttons(self, _event=None):
        index = self.selected_line()
        line = self.cart.lines[index] if index is not None else None
        can_edit = line is not None and line.product is not None and line.net_grams is None
        self.quantity_button.state(["!disabled"] if can_edit else ["disabled"])
        self.remove_button.state(["!disabled"] if index is not None else ["disabled"])
        self.undo_button.state(["!disabled"] if self.cart.history else ["disabled"])

    def step_quantity(self, delta, index=None):
        index = self.selected_line() if index is None else index
        if index is None:
            return "break"
        line = self.cart.lines[index]
        if line.product is None or line.net_grams is not None:
            self.set_status("Esta línea no se modifica por unidades.")
            return "break"
        self.selected_index = index
        if line.quantity + delta < 1:
            return self.remove_line(index)
        try:
            self.cart.set_quantity(index, line.quantity + delta)
        except (CartError, sqlite3.Error) as error:
            self.show_cart_error(error)
        else:
            self.refresh_lines()
            self.set_status("")
        return "break"

    def edit_quantity(self, _event=None, index=None):
        index = self.selected_line() if index is None else index
        line = self.cart.lines[index] if index is not None else None
        if line is not None and line.net_grams is not None:
            self.set_status("Para corregir el peso, quitá la línea y volvé a pesar.")
        elif line is not None and line.product is not None:
            quantity = simpledialog.askinteger(
                "Cantidad", f"{line.product.name}\n\nCantidad de unidades:", parent=self,
                initialvalue=line.quantity, minvalue=1, maxvalue=MAX_UNITS,
            )
            if quantity is not None:
                try:
                    self.cart.set_quantity(index, quantity)
                except (CartError, sqlite3.Error) as error:
                    self.show_cart_error(error)
                else:
                    self.selected_index = index
                    self.refresh_lines()
                    self.set_status("Cantidad actualizada.", tone="ok")
            self.focus_search()
        return "break"

    def remove_line(self, index):
        try:
            self.cart.remove(index)
        except (CartError, sqlite3.Error) as error:
            self.show_cart_error(error)
        else:
            self.selected_index = min(index, len(self.cart.lines) - 1) if self.cart.lines else None
            self.refresh_lines()
            self.set_status("Línea quitada. Ctrl+Z para deshacer.")
        return "break"

    def remove_selected(self, _event=None):
        index = self.selected_line()
        if index is not None:
            self.remove_line(index)
        return "break"

    def undo(self, _event=None):
        if self.cart.history:
            try:
                self.cart.undo()
            except (CartError, sqlite3.Error) as error:
                self.show_cart_error(error)
            else:
                self.refresh_lines()
                self.set_status("Último cambio deshecho.")
        return "break"

    # Cobro y pedidos -------------------------------------------------------
    def open_checkout(self, _event=None):
        if not self.cart.lines:
            return "break"
        try:
            pending = self.arca.credit_checkout.pending(self.cart.order.id)
            context = None if pending else self.arca.sale_context()
            revision = self.catalog.revision()
            if pending is None and (revision is None or not revision.is_sales):
                raise CartError("Para guardar la venta necesitás un catálogo de venta válido.")
            dialog = CheckoutDialog(self, self.cart.order, self.checkout, context,
                                    revision.revision if revision else None, self.arca, pending=pending)
            if dialog.result is not None:
                receipt = dialog.result
                self.cart.sale_completed()
                status = dialog.credit_status or "Pendiente de envío a ARCA."
                self.order_changed(f"✓ Venta #{receipt.operation_id[:8].upper()} guardada. "
                                   f"Vuelto {money(receipt.change)}. {status}")
            elif self.cart.store.set_aside_credit():
                self.cart.reload()
                self.order_changed("Fiado apartado. Revisá su confirmación en Envío de ventas. Podés abrir otro pedido.")
        except (CartError, sqlite3.Error) as error:
            self.show_cart_error(error)
        return "break"

    def pause(self):
        order = self.cart.order
        if order is None:
            return
        try:
            self.cart.pause()
        except (CartError, sqlite3.Error) as error:
            self.show_cart_error(error)
        else:
            self.order_changed(f"Pedido {order_number(order)} pausado. Lo recuperás desde Pausados.")

    def cancel_active(self):
        order = self.cart.order
        if order is None or not confirm_cancel(self, order):
            return
        try:
            self.cart.cancel_active()
        except (CartError, sqlite3.Error) as error:
            self.show_cart_error(error)
        else:
            self.order_changed(f"Pedido {order_number(order)} cancelado.")

    def hide_paused_notice(self):
        self.paused_notice.place_forget()
        self.notice_timer = None

    def show_paused(self):
        try:
            orders = self.cart.store.paused()
            if not orders:
                if self.notice_timer is not None:
                    self.after_cancel(self.notice_timer)
                self.paused_notice.place(in_=self.paused_button, relx=1, rely=1, y=4, anchor="ne")
                self.paused_notice.lift()
                self.notice_timer = self.after(2500, self.hide_paused_notice)
                return
            dialog = PausedOrdersDialog(self, orders, has_current=bool(self.cart.lines))
            if dialog.result is None:
                return
            order, cancel = dialog.result
            if cancel:
                self.cart.store.cancel(order, paused=True)
                self.refresh_lines()
                self.set_status(f"Pedido {order_number(order)} cancelado.")
                self.focus_search()
                return
            self.cart.recover(order)
        except (CartError, sqlite3.Error) as error:
            self.show_cart_error(error)
        else:
            self.order_changed(f"Pedido {order_number(order)} recuperado.")


def theme_font(widget):
    # One font per Tk interpreter: a new root (tests, restart) must not reuse a destroyed one.
    root = widget._root()
    cached = getattr(root, "_mostral_line_font", None)
    if cached is None:
        from tkinter import font
        cached = root._mostral_line_font = font.Font(root=root, family=theme.FAMILY, size=10, weight="bold")
    return cached


CartWindow = SalePanel
