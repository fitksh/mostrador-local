"""Avisos opcionales de vencimiento por pedido y por sesión."""

import tkinter as tk
from datetime import date
from queue import Empty, SimpleQueue
from threading import Thread
from time import monotonic
from tkinter import ttk

from mostrador import theme
from mostrador.arca import POS_PREFIX


def expiry_message(record, product_id):
    count, days, expires = record["count"], record["days"], record["expires_on"]
    if record["presentation_id"] != str(product_id) or type(count) is not int or count < 0:
        raise ValueError
    if count == 0:
        if days is not None or expires is not None:
            raise ValueError
        return ""
    if type(days) is not int or days > 7:
        raise ValueError
    day = date.fromisoformat(expires)
    if days < 0:
        return "Revisá la fecha: hay un lote vencido"
    if days == 0:
        return "Revisá la fecha: un lote vence hoy"
    return f"Revisá la fecha: un lote vence el {day:%d/%m}"


class ExpiryChecks:
    def __init__(self, arca, after, show):
        self.arca = arca
        self.after = after
        self.show = show
        self.order = None
        self.pending = {}
        self.messages = {}
        self.cache = {}
        self.session_token = None

    def keep(self, order, products):
        if self.order != order:
            self.order = order
            self.pending.clear()
            self.messages.clear()
        for mapping in (self.pending, self.messages):
            for key in mapping.keys() - products:
                del mapping[key]

    def check(self, product_id):
        session, client = self.arca.online_session, self.arca.client
        token = session.token if session else None
        if token != self.session_token:
            self.session_token = token
            self.cache.clear()
            self.pending.clear()
        if not session or not client or "read_expiries" not in session.info.permissions:
            self.publish(product_id, None)
            return
        if product_id in self.pending:
            return
        now = monotonic()
        self.cache = {key: item for key, item in self.cache.items() if item[0] > now}
        if product_id in self.cache:
            self.publish(product_id, self.cache[product_id][1])
            return

        result = self.pending[product_id] = SimpleQueue()

        def run():
            message = None
            try:
                record = client.request("GET", f"{POS_PREFIX}expiries/{product_id}", 200,
                                        operator_token=token, timeout=2)
                message = expiry_message(record, product_id)
            except (ValueError, KeyError, TypeError, OSError, RuntimeError):
                pass
            finally:
                result.put(message)

        def poll():
            if self.pending.get(product_id) is not result:
                return
            try:
                message = result.get_nowait()
            except Empty:
                self.after(80, poll)
                return
            del self.pending[product_id]
            current = self.arca.online_session
            if not current or current.token != token or "read_expiries" not in current.info.permissions:
                return
            self.cache[product_id] = (monotonic() + (180 if message is not None else 30), message)
            self.publish(product_id, message)

        try:
            Thread(target=run, name="mostral-expiries", daemon=True).start()
        except RuntimeError:
            result.put(None)
        self.after(80, poll)

    def publish(self, product_id, message):
        self.messages[product_id] = message
        self.show(product_id, message)


GROUPS = (("Vencidos", theme.RED), ("Vencen hoy", theme.RED),
          ("En los próximos 7 días", theme.AMBER), ("Hasta 15 días", theme.TEAL))
UNAVAILABLE = "No se pudo consultar los vencimientos. La venta sigue normal."


def parse_summary(data):
    if not isinstance(data, dict) or data.keys() != {"days_limit", "total", "items"}:
        raise ValueError
    limit, total, items = data["days_limit"], data["total"], data["items"]
    if (type(limit) is not int or limit != 15 or type(total) is not int
            or not isinstance(items, list) or len(items) > min(total, 100) or (total and not items)):
        raise ValueError
    groups = [[], [], [], []]
    previous = base = None
    for item in items:
        if not isinstance(item, dict) or item.keys() != {"name", "presentation", "lot", "expires_on", "days"}:
            raise ValueError
        days = item["days"]
        if (type(days) is not int or days > limit
                or any(not isinstance(item[k], str) for k in ("name", "presentation", "lot", "expires_on"))
                or not item["name"].strip()):
            raise ValueError
        expiry = date.fromisoformat(item["expires_on"])
        # Usar el día de ARCA, aunque el reloj del puesto difiera.
        origin = expiry.toordinal() - days
        if (expiry.isoformat() != item["expires_on"] or not 1 <= origin <= date.max.toordinal()
                or (previous and (expiry < previous or origin != base))):
            raise ValueError
        previous, base = expiry, origin
        groups[0 if days < 0 else 1 if days == 0 else 2 if days <= 7 else 3].append(item)
    return groups, total - len(items)


def relative_day(days):
    if days < 0:
        return "Venció hace 1 día" if days == -1 else f"Venció hace {-days} días"
    return "Hoy" if days == 0 else "Mañana" if days == 1 else f"En {days} días"


def pill_text(groups):
    expired = len(groups[0])
    upcoming = sum(map(len, groups[1:]))
    if expired:
        return f"{expired} vencido{'s' if expired != 1 else ''} · {upcoming} por vencer", "error"
    return f"{upcoming} por vencer", "warn"


class ExpirySummary:
    def __init__(self, counter):
        self.counter = counter
        self.root = counter.root
        self.arca = counter.arca
        self.token = self.pending = self.data = self.window = None
        self.available = False
        self.due = 0

    def allowed(self):
        session = self.arca.online_session
        return bool(session and session.token == self.token and self.arca.client
                    and "read_expiries" in session.info.permissions)

    def sync(self, *_args):
        session = self.arca.session
        token = session.token if session and not self.arca.logout_pending else None
        login = token != self.token
        self.token = token
        allowed = self.allowed()
        if login or (self.available and not allowed):
            self.pending = self.data = None
            self.counter.expiry_pill.pack_forget()
            self.close()
            self.due = 0
        self.available = allowed
        if allowed and monotonic() >= self.due:
            self.fetch(login)

    def fetch(self, login=False):
        if self.pending is not None:
            return
        self.due = monotonic() + 1800
        client, token = self.arca.client, self.token
        result = self.pending = SimpleQueue()

        def run():
            try:
                record = client.request("GET", POS_PREFIX + "expiries", 200, operator_token=token, timeout=3)
                result.put(parse_summary(record))
            except (ValueError, TypeError, OSError, RuntimeError):
                result.put(None)

        def poll():
            if self.pending is not result:
                return
            try:
                data = result.get_nowait()
            except Empty:
                self.root.after(80, poll)
                return
            self.pending = None
            if token != self.token or not self.allowed():
                self.sync()
                return
            self.data = data
            pill = self.counter.expiry_pill
            if data and any(data[0]):
                pill.show(*pill_text(data[0]))
                pill.pack(side="left", padx=(6, 0))
                cart = self.counter.cart_window
                if login and self.auto_open and cart and not cart.cart.lines and not self.root.grab_current():
                    self.show()
            else:
                pill.pack_forget()
            if self.window:
                self.render()

        cart = self.counter.cart_window
        self.auto_open = login and cart and not cart.cart.lines and not self.root.grab_current()
        try:
            Thread(target=run, name="mostral-expiry-summary", daemon=True).start()
        except RuntimeError:
            result.put(None)
        self.root.after(80, poll)

    def open(self):
        self.sync()
        self.auto_open = False
        if self.available:
            self.fetch()
        self.show()
        self.render()


    def close(self, _event=None):
        if self.window:
            self.window.destroy()
            self.window = None
            if self.counter.cart_window and not self.root.grab_current():
                self.counter.cart_window.focus_search()
        return "break"

    def key(self, event):
        if event.char and event.char.isprintable() and self.counter.cart_window:
            self.close()
            entry = self.counter.cart_window.search
            entry.delete(0, "end")
            entry.insert(0, event.char)
            entry.icursor("end")
            return "break"

    def show(self):
        if self.window:
            self.window.lift()
            self.window.focus_set()
            return
        self.window = win = tk.Toplevel(self.root, bg=theme.SURFACE)
        win.title("Productos por vencer")
        win.transient(self.root)
        win.minsize(480, 320)
        x = self.root.winfo_rootx() + (self.root.winfo_width() - 620) // 2
        y = self.root.winfo_rooty() + (self.root.winfo_height() - 520) // 2
        win.geometry(f"620x520+{x}+{y}")
        win.protocol("WM_DELETE_WINDOW", self.close)
        for key in ("Escape", "Return", "KP_Enter"):
            win.bind(f"<{key}>", self.close)
        win.bind("<KeyPress>", self.key)
        self.label(win, "Productos por vencer", theme.NAVY, 16, True).pack(anchor="w", padx=20, pady=(16, 0))
        self.label(win, "Revisá las góndolas y avisá para armar una oferta.", theme.MUTED, 10).pack(
            anchor="w", padx=20, pady=(0, 8))
        ttk.Button(win, text="Entendido", style="Accent.TButton", command=self.close).pack(
            side="bottom", anchor="e", padx=20, pady=12)
        self.canvas = canvas = tk.Canvas(win, bg=theme.SURFACE, highlightthickness=0)
        scroll = ttk.Scrollbar(win, command=canvas.yview)
        scroll.pack(side="right", fill="y")
        canvas.configure(yscrollcommand=scroll.set, yscrollincrement=16)
        canvas.pack(fill="both", expand=True, padx=(20, 8))
        self.body = tk.Frame(canvas, bg=theme.SURFACE)
        slot = canvas.create_window(0, 0, anchor="nw", window=self.body)
        canvas.bind("<Configure>", lambda e: canvas.itemconfigure(slot, width=e.width))
        self.body.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
        win.bind("<MouseWheel>", lambda e: canvas.yview_scroll(-3 if e.delta > 0 else 3, "units"))
        win.focus_set()

    @staticmethod
    def label(parent, text, color, size, bold=False):
        return tk.Label(parent, text=text, fg=color, bg=theme.SURFACE, justify="left",
                        font=(theme.FAMILY, size, "bold" if bold else "normal"))

    def render(self):
        body = self.body
        for child in body.winfo_children():
            child.destroy()
        self.canvas.yview_moveto(0)
        if self.data is None:
            message = "Consultando…" if self.pending else UNAVAILABLE
        else:
            groups, more = self.data
            message = f"Y {more} más en ARCA DyS." if more else ""
            if not any(groups):
                message = "No hay productos por vencer en los próximos 15 días."
            for (title, color), items in zip(GROUPS, groups):
                if not items:
                    continue
                self.label(body, f"{title} ({len(items)})", color, 10, True).pack(anchor="w", pady=(12, 4))
                for item in items:
                    self.row(item, color)
        if message:
            self.label(body, message, theme.MUTED, 10).pack(anchor="w", pady=12)

    def row(self, item, color):
        row = tk.Frame(self.body, bg=theme.SURFACE)
        row.pack(fill="x", pady=6)
        row.columnconfigure(0, weight=1)
        name = self.label(row, item["name"], theme.TEXT, 11, True)
        name.grid(row=0, column=0, sticky="w")
        lot = f"Lote {item['lot']}" if item["lot"] else ""
        detail = " · ".join(filter(None, (item["presentation"], lot)))
        info = self.label(row, detail, theme.MUTED, 9)
        info.grid(row=1, column=0, sticky="w")
        when = self.label(row, relative_day(item["days"]), color, 10, True)
        when.grid(row=0, column=1, sticky="ne")
        expiry = date.fromisoformat(item["expires_on"])
        self.label(row, f"{expiry:%d/%m/%Y}", theme.MUTED, 9).grid(row=1, column=1, sticky="e")

        def wrap(event):
            width = max(80, event.width - when.winfo_reqwidth() - 16)
            name.configure(wraplength=width)
            info.configure(wraplength=width)

        row.bind("<Configure>", wrap)
        tk.Frame(self.body, height=1, bg=theme.BORDER).pack(fill="x")
