"""Pantalla de armado del carrito para teclado y lector con sufijo Enter."""

import sqlite3
import tkinter as tk
from datetime import datetime
from tkinter import messagebox, simpledialog, ttk

from mostrador.cart import MAX_UNITS, CartError, money, product_line
from mostrador.catalog import SALE_UNITS, Catalog, format_price
from mostrador.checkout import CheckoutStore
from mostrador.checkout_dialog import CheckoutDialog
from mostrador.drafts import DraftCart
from mostrador.scale import ScaleError
from mostrador.scale_panel import ScalePanel, weight_text


FAVORITE_KEYS = range(5, 9)


def caption(name: str, presentation: str) -> str:
    return f"{name} · {presentation}" if presentation and presentation != name else name


def order_number(order):
    return f"#{order.id[:8].upper()}"


def confirm_cancel(parent, order):
    return messagebox.askyesno(
        "Cancelar pedido", f"¿Cancelar el pedido {order_number(order)} de {money(order.total)}?",
        default=messagebox.NO, parent=parent,
    )


class PausedOrdersDialog(simpledialog.Dialog):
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
        self.recover_button = ttk.Button(buttons, text=text, command=self.ok)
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


class CartWindow(tk.Toplevel):
    def __init__(self, parent: tk.Tk, catalog: Catalog, cart: DraftCart, arca, *, intake=None):
        super().__init__(parent)
        self.withdraw()
        self.title("Carrito · Mostral")
        self.transient(parent)
        self.minsize(700, 390)
        self.geometry(f"{min(960, self.winfo_screenwidth() - 48)}x{min(500, self.winfo_screenheight() - 85)}")
        self.protocol("WM_DELETE_WINDOW", self.withdraw)
        self.catalog = catalog
        self.cart = cart
        self.checkout = CheckoutStore(cart.store)
        self.arca = arca
        self.intake = intake
        self.query = tk.StringVar(self)
        self.detail = tk.StringVar(self)
        self.status = tk.StringVar(self)
        self.total = tk.StringVar(self)
        self.order_label = tk.StringVar(self)
        self.amount = tk.StringVar(self)
        self.description = tk.StringVar(self)
        self.results = {}
        self.category_ids = []

        body = ttk.Frame(self, padding=12)
        body.pack(fill="both", expand=True)
        body.columnconfigure((0, 1), weight=1, uniform="cart")
        body.rowconfigure(1, weight=1)

        searchbar = ttk.Frame(body)
        searchbar.grid(row=0, column=0, sticky="ew", padx=(0, 8), pady=(0, 6))
        ttk.Label(searchbar, text="Buscar").pack(side="left", padx=(0, 6))
        self.search = ttk.Entry(searchbar, textvariable=self.query)
        self.search.pack(side="left", fill="x", expand=True)
        self.search.bind("<Return>", self.submit_search)
        self.search.bind("<Down>", self.focus_results)
        self.search.bind("<Escape>", self.clear_search)
        self.favorite_button = ttk.Menubutton(searchbar, text="Favoritos")
        self.favorite_button.pack(side="left", padx=(6, 0))
        self.favorite_menu = tk.Menu(self.favorite_button, tearoff=False, postcommand=self.fill_favorites)
        self.favorite_button.configure(menu=self.favorite_menu)
        ttk.Label(body, text="Total $0,00", textvariable=self.total, font=("Segoe UI", 16, "bold")).grid(
            row=0, column=1, sticky="e", pady=(0, 6),
        )
        self.matches = self.make_table(body, 0, (
            ("product", "Producto", 215, True, "w"), ("price", "Precio / base", 110, False, "e"),
        ))
        self.matches.bind("<<TreeviewSelect>>", self.show_match)
        self.matches.bind("<Return>", self.add_selected)
        self.matches.bind("<Double-1>", self.double_click_match)
        self.lines = self.make_table(body, 1, (
            ("product", "Renglón", 185, True, "w"), ("quantity", "Cant.", 85, False, "e"),
            ("amount", "Importe", 105, False, "e"),
        ))
        self.lines.bind("<<TreeviewSelect>>", self.update_line_buttons)
        self.lines.bind("<Return>", self.edit_quantity)
        self.lines.bind("<Delete>", self.remove_selected)

        match_detail = ttk.Frame(body)
        match_detail.grid(row=2, column=0, sticky="nw", padx=(0, 8), pady=(5, 0))
        ttk.Label(match_detail, textvariable=self.detail, wraplength=335).pack(anchor="w")
        if self.intake is not None:
            match_actions = ttk.Frame(match_detail)
            match_actions.pack(anchor="w", pady=(2, 0))
            self.rapid_button = ttk.Button(match_actions, text="Venta rápida", command=self.open_quick_search)
            self.intake_button = ttk.Button(match_actions, text="Alta interna…", command=self.open_intake)
            self.shortage_button = ttk.Button(match_actions, text="Avisar faltante…", command=self.open_shortage)
            self.intake_button.pack(side="left", padx=(0, 5))
        controls = ttk.Frame(body)
        controls.grid(row=2, column=1, sticky="e", pady=(5, 0))
        self.quantity_button = ttk.Button(controls, text="Cantidad…", command=self.edit_quantity)
        self.quantity_button.pack(side="left", padx=(0, 5))
        self.remove_button = ttk.Button(controls, text="Quitar", command=self.remove_selected)
        self.remove_button.pack(side="left", padx=(0, 5))
        self.undo_button = ttk.Button(controls, text="Deshacer", command=self.undo)
        self.undo_button.pack(side="left")

        self.scale = ScalePanel(body, catalog.path.with_name("balanza.json"))
        self.scale.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        self.bind("<Map>", self.map_scale)
        self.bind("<Unmap>", self.unmap_scale)
        quick = ttk.LabelFrame(body, text="Venta rápida · F3", padding=8)
        quick.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        quick.columnconfigure(5, weight=1)
        ttk.Label(quick, text="Rubro").grid(row=0, column=0, padx=(0, 4))
        self.category = ttk.Combobox(quick, state="readonly", width=18, postcommand=self.refresh_categories)
        self.category.grid(row=0, column=1, padx=(0, 8), sticky="ew")
        self.category.bind("<<ComboboxSelected>>", lambda _: self.amount_entry.focus_set())
        ttk.Label(quick, text="Importe $").grid(row=0, column=2, padx=(0, 4))
        self.amount_entry = ttk.Entry(quick, textvariable=self.amount, width=10)
        self.amount_entry.grid(row=0, column=3, padx=(0, 8))
        ttk.Label(quick, text="Descripción opcional").grid(row=0, column=4, padx=(0, 4))
        description_entry = ttk.Entry(quick, textvariable=self.description, width=12)
        description_entry.grid(row=0, column=5, padx=(0, 8), sticky="ew")
        for entry in (self.amount_entry, description_entry):
            entry.bind("<Return>", self.add_open)
        ttk.Button(quick, text="Agregar", command=self.add_open).grid(row=0, column=6)
        orders = ttk.Frame(body)
        orders.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        ttk.Label(orders, textvariable=self.order_label).pack(side="left")
        self.checkout_button = ttk.Button(orders, text="Cobrar · F4", command=self.open_checkout)
        self.checkout_button.pack(side="right", padx=(6, 0))
        self.cancel_order_button = ttk.Button(orders, text="Cancelar pedido…", command=self.cancel_active)
        self.cancel_order_button.pack(side="right")
        self.paused_button = ttk.Button(orders, text="Pedidos pausados…", command=self.show_paused)
        self.paused_button.pack(side="right", padx=6)
        self.pause_button = ttk.Button(orders, text="Pausar", command=self.pause)
        self.pause_button.pack(side="right")
        ttk.Label(body, textvariable=self.status, wraplength=670).grid(
            row=6, column=0, columnspan=2, sticky="w", pady=(6, 0),
        )
        self.bind("<Control-f>", self.focus_search)
        self.bind("<Control-z>", self.undo)
        self.bind("<F3>", self.open_quick_search)
        self.bind("<F4>", self.open_checkout)
        for slot in FAVORITE_KEYS:
            self.bind(f"<F{slot}>", lambda _event, key=slot: self.add_favorite(key))
        self.query.trace_add("write", self.search_changed)
        self.refresh_lines()
        if self.cart.lines:
            self.status.set("Se recuperó el pedido en curso.")

    @staticmethod
    def make_table(parent, column, columns):
        frame = ttk.Frame(parent)
        frame.grid(row=1, column=column, sticky="nsew", padx=(0, 8) if column == 0 else 0)
        tree = ttk.Treeview(frame, columns=[field[0] for field in columns], show="headings", selectmode="browse")
        for key, label, width, stretch, anchor in columns:
            tree.heading(key, text=label, anchor=anchor)
            tree.column(key, width=width, minwidth=40, stretch=stretch, anchor=anchor)
        scroll = ttk.Scrollbar(frame, orient="vertical", command=tree.yview)
        scroll.pack(side="right", fill="y")
        tree.configure(yscrollcommand=scroll.set)
        tree.pack(side="left", fill="both", expand=True)
        return tree

    def show(self):
        try:
            if self.cart.reload():
                self.order_changed("Se actualizó el pedido en curso.")
        except sqlite3.Error as error:
            self.show_cart_error(error)
        self.refresh_search(keep_selection=True)
        self.refresh_categories()
        self.deiconify()
        self.lift()
        self.focus_search()

    def show_cart_error(self, error):
        if isinstance(error, sqlite3.Error):
            self.status.set("No se pudo guardar o leer el pedido. Volvé a intentar.")
        else:
            self.status.set(str(error))

    def order_changed(self, message):
        self.clear_search()
        self.amount.set("")
        self.description.set("")
        self.lines.selection_remove(*self.lines.selection())
        self.refresh_lines()
        self.status.set(message)
        self.focus_search()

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
                status = dialog.credit_status or "Pendiente de envío."
                self.order_changed(f"Venta #{receipt.operation_id[:8].upper()} guardada. "
                                   f"Vuelto {money(receipt.change)}. {status}")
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
            self.order_changed(f"Pedido {order_number(order)} pausado.")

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

    def show_paused(self):
        try:
            orders = self.cart.store.paused()
            if not orders:
                self.status.set("No hay pedidos pausados.")
                return
            dialog = PausedOrdersDialog(self, orders, has_current=bool(self.cart.lines))
            if dialog.result is None:
                return
            order, cancel = dialog.result
            if cancel:
                self.cart.store.cancel(order, paused=True)
                self.status.set(f"Pedido {order_number(order)} cancelado.")
                self.focus_search()
                return
            self.cart.recover(order)
        except (CartError, sqlite3.Error) as error:
            self.show_cart_error(error)
        else:
            self.order_changed(f"Pedido {order_number(order)} recuperado.")

    def map_scale(self, event):
        if event.widget is self:
            self.scale.start()

    def unmap_scale(self, event):
        if event.widget is self:
            self.scale.stop()

    def search_changed(self, *_args):
        if self.query.get() and self.scale.product is not None:
            self.scale.select_product(None)
            self.status.set("")
        self.refresh_search()

    def refresh_search(self, *_args, keep_selection=False):
        selected = self.matches.focus() if keep_selection else ""
        self.results = {str(row["id"]): row for row in self.catalog.search(self.query.get()[:240], include_internal=True)}
        self.matches.delete(*self.matches.get_children())
        for item, row in self.results.items():
            price = "Inactivo" if not row["active"] else format_price(row["price_ars"])
            if row["active"] and row["price_ars"] is not None:
                price += f" / {SALE_UNITS[row['sale_unit']]}"
            self.matches.insert("", "end", iid=item, values=(caption(row["name"], row["presentation"]), price))
        selected = selected if selected in self.results else next(iter(self.results), "")
        if selected:
            self.matches.selection_set(selected)
            self.matches.focus(selected)
            self.matches.see(selected)
        self.show_match()

    def show_match(self, _event=None):
        selection = self.matches.selection()
        row = self.results.get(selection[0]) if selection else None
        if self.intake is not None:
            self.rapid_button.pack_forget()
            self.shortage_button.pack_forget()
            if row is None and self.query.get().strip():
                self.rapid_button.pack(side="left", padx=(0, 5), before=self.intake_button)
            if row is not None and row["active"]:
                self.shortage_button.pack(side="left")
            self.intake_button.state(["disabled" if row is not None else "!disabled"])
        if row is None:
            self.detail.set("Sin resultados." if self.query.get().strip() else "")
            return
        details = [caption(row["name"], row["presentation"])[:145], row["internal_code"], row["category_name"]]
        if row["legacy_plu_codes"]:
            details.append(f"PLU {row['legacy_plu_codes']}")
        self.detail.set(" · ".join(value for value in details if value)[:220])

    def open_quick_search(self, _event=None):
        if not self.results and not self.description.get().strip():
            self.description.set(self.query.get().strip()[:180])
        return self.focus_open()

    def open_intake(self):
        self.intake("create", search=self.query.get().strip()[:180])

    def open_shortage(self):
        selected = self.matches.selection()
        row = self.catalog.sale_product(int(selected[0])) if selected else None
        if row is not None and row["active"]:
            self.intake("restock", product=row)

    def focus_search(self, _event=None):
        self.search.focus_set()
        self.search.selection_range(0, "end")
        return "break"

    def clear_search(self, _event=None):
        self.query.set("")
        if self.scale.product is not None:
            self.scale.select_product(None)
            self.status.set("")
        return "break"

    def focus_results(self, _event=None):
        if self.matches.selection():
            self.matches.focus_set()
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
            self.status.set("El código coincide con varias fichas. Usá ↓ para elegir una.")
        elif rows:
            self.status.set("Elegí el producto con ↓ y pulsá Enter.")
        else:
            self.status.set("Sin coincidencias. Podés usar Venta rápida o solicitar el alta interna.")
        return self.focus_search()

    def add_selected(self, _event=None):
        selected = self.matches.selection()
        if selected:
            return self.add_product(self.catalog.sale_product(int(selected[0])))
        return "break"

    def double_click_match(self, event):
        if self.matches.identify_row(event.y):
            return self.add_selected()

    def add_product(self, row):
        self.scale.select_product(None)
        try:
            if row is not None and row["sale_mode"] == "weight":
                line = product_line(row)
                self.query.set("")
                self.scale.select_product(line)
                self.status.set("Prepará la pesada y pulsá Enter en Buscar para capturar.")
                return self.focus_search()
            index = self.cart.add_product(row)
        except (CartError, sqlite3.Error) as error:
            self.show_cart_error(error)
            if self.focus_get() == self.search:
                self.focus_search()
        else:
            self.added(index)
        return "break"

    def capture_weight(self):
        selected = self.scale.product
        try:
            current = product_line(self.catalog.sale_product(selected.product.id))
            if current.product.sale_mode != "weight":
                raise CartError("Cambió la forma de venta. Volvé a buscar el producto.")
        except CartError as error:
            self.scale.select_product(None)
            self.status.set(str(error))
            return
        if current != selected:
            self.scale.select_product(current)
            self.status.set("Se actualizó la ficha. Revisá el precio y pulsá Enter.")
            return
        try:
            grams = self.scale.current_grams()
            index = self.cart.add_weight(current, grams)
        except (CartError, ScaleError, sqlite3.Error) as error:
            self.show_cart_error(error)
            return
        self.scale.mark_captured()
        self.added(index)

    def added(self, index):
        self.refresh_lines(select=index)
        line = self.cart.lines[index]
        self.status.set(f"Agregado · {(line.description or line.category_name)[:120]}")
        self.query.set("")
        self.focus_search()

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

    def focus_open(self, _event=None):
        self.scale.select_product(None)
        self.refresh_categories()
        if self.category.current() < 0:
            self.category.focus_set()
        else:
            self.amount_entry.focus_set()
        return "break"

    def add_open(self, _event=None):
        self.scale.select_product(None)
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
            self.added(index)
        return "break"

    def fill_favorites(self):
        menu = self.favorite_menu
        menu.delete(0, "end")
        for child in menu.winfo_children():
            child.destroy()
        favorites = self.catalog.cart_favorites()
        assign = tk.Menu(menu, tearoff=False)
        remove = tk.Menu(menu, tearoff=False)
        for slot in FAVORITE_KEYS:
            product = self.catalog.sale_product(favorites[slot]) if slot in favorites else None
            name = product["name"][:40] if product else ("Ficha ausente" if slot in favorites else "Sin asignar")
            menu.add_command(label=f"F{slot} · {name}", command=lambda key=slot: self.add_favorite(key),
                             state="normal" if slot in favorites else "disabled")
            assign.add_command(label=f"F{slot}", command=lambda key=slot: self.set_favorite(key))
            remove.add_command(label=f"F{slot}", command=lambda key=slot: self.clear_favorite(key),
                               state="normal" if slot in favorites else "disabled")
        menu.add_separator()
        menu.add_cascade(label="Asignar ficha seleccionada", menu=assign)
        menu.add_cascade(label="Quitar asignación", menu=remove)

    def set_favorite(self, slot):
        selection = self.matches.selection()
        if not selection:
            self.status.set("Seleccioná la ficha que querés guardar como favorita.")
            return
        product_id = int(selection[0])
        try:
            line = product_line(self.catalog.sale_product(product_id))
            self.catalog.set_cart_favorite(slot, product_id)
        except CartError as error:
            self.status.set(str(error))
        except sqlite3.Error:
            self.status.set("No se pudo guardar el favorito. Volvé a intentar.")
        else:
            self.status.set(f"F{slot} · {line.description[:120]}")
            self.focus_search()

    def clear_favorite(self, slot):
        try:
            self.catalog.set_cart_favorite(slot, None)
        except sqlite3.Error:
            self.status.set("No se pudo quitar el favorito. Volvé a intentar.")
        else:
            self.status.set(f"F{slot} quedó libre.")
            self.focus_search()

    def add_favorite(self, slot):
        product_id = self.catalog.cart_favorites().get(slot)
        if product_id is None:
            self.status.set(f"F{slot} está libre. Podés asignarlo desde Favoritos.")
            return "break"
        return self.add_product(self.catalog.sale_product(product_id))

    def refresh_lines(self, select=None):
        previous = self.selected_line() if select is None else select
        self.lines.delete(*self.lines.get_children())
        for index, line in enumerate(self.cart.lines):
            name = (caption(line.product.name, line.product.presentation) if line.product else
                    f"{line.category_name} · {line.description}" if line.description else line.category_name)
            quantity = line.quantity if line.product else "—"
            if line.net_grams is not None:
                quantity = weight_text(line.net_grams)
            self.lines.insert("", "end", iid=str(index), values=(name, quantity, money(line.amount)))
        if self.cart.lines:
            item = str(min(previous if previous is not None else 0, len(self.cart.lines) - 1))
            self.lines.selection_set(item)
            self.lines.focus(item)
            self.lines.see(item)
        self.total.set(f"Total {money(self.cart.total)}")
        order = self.cart.order
        self.order_label.set(f"Pedido {order_number(order)}" if order is not None else "Nuevo pedido")
        self.checkout_button.state(["!disabled"] if self.cart.lines else ["disabled"])
        self.pause_button.state(["!disabled"] if self.cart.lines else ["disabled"])
        self.cancel_order_button.state(["!disabled"] if order is not None else ["disabled"])
        self.update_line_buttons()

    def selected_line(self):
        selection = self.lines.selection()
        return int(selection[0]) if selection else None

    def update_line_buttons(self, _event=None):
        index = self.selected_line()
        line = self.cart.lines[index] if index is not None else None
        can_edit = line is not None and line.product is not None and line.net_grams is None
        self.quantity_button.state(["!disabled"] if can_edit else ["disabled"])
        self.remove_button.state(["!disabled"] if index is not None else ["disabled"])
        self.undo_button.state(["!disabled"] if self.cart.history else ["disabled"])

    def edit_quantity(self, _event=None):
        index = self.selected_line()
        line = self.cart.lines[index] if index is not None else None
        if line is not None and line.net_grams is not None:
            self.status.set("Para corregir el peso, quitá el renglón y volvé a pesar.")
        elif line is not None and line.product is not None:
            quantity = simpledialog.askinteger(
                "Cantidad", "Ingresá la cantidad de unidades:", parent=self,
                initialvalue=line.quantity, minvalue=1, maxvalue=MAX_UNITS,
            )
            self.lines.focus_set()
            if quantity is not None:
                try:
                    self.cart.set_quantity(index, quantity)
                except (CartError, sqlite3.Error) as error:
                    self.show_cart_error(error)
                else:
                    self.refresh_lines()
                    self.status.set("Cantidad actualizada.")
        return "break"

    def remove_selected(self, _event=None):
        index = self.selected_line()
        if index is not None:
            try:
                self.cart.remove(index)
            except (CartError, sqlite3.Error) as error:
                self.show_cart_error(error)
            else:
                self.refresh_lines()
                self.status.set("Renglón quitado. Ctrl+Z para deshacer.")
        return "break"

    def undo(self, _event=None):
        if self.cart.history:
            try:
                self.cart.undo()
            except (CartError, sqlite3.Error) as error:
                self.show_cart_error(error)
            else:
                self.refresh_lines()
                self.status.set("Último cambio deshecho.")
        return "break"
