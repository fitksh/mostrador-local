"""Grilla de productos con foto, dibujada en un Canvas para que siga fluida con cientos de fichas."""

import tkinter as tk
from collections import OrderedDict
from tkinter import font

from PIL import Image, ImageTk

from mostrador import theme
from mostrador.catalog import SALE_UNITS, format_price
from mostrador.photos import read_photo


CARD_MIN_WIDTH = 168
CARD_HEIGHT = 246
GAP = 12
PADDING = 14
PHOTO_HEIGHT = 128
MAX_CARDS = 240
CACHE_SIZE = 160


def fit_lines(text: str, measure, width: int, lines: int) -> str:
    """Corta el texto en renglones que entren en el ancho, con puntos suspensivos al final."""
    words, rows, current = text.split(), [], ""
    for index, word in enumerate(words):
        candidate = f"{current} {word}".strip()
        if measure(candidate) <= width or not current:
            current = candidate
            continue
        rows.append(current)
        current = word
        if len(rows) == lines:
            current = " ".join(words[index:])
            break
    if current and len(rows) < lines:
        rows.append(current)
        current = ""
    if current or (rows and measure(rows[-1]) > width):
        last = rows[-1] if not current else f"{rows[-1]} {current}"
        while last and measure(last + "…") > width:
            last = last[:-1]
        rows[-1] = last.rstrip() + "…"
    return "\n".join(rows)


SHORT_PRESENTATION = 40


def short_presentation(name: str, presentation: str) -> str:
    """DYS exporta la descripción web como presentación: sólo se muestra si es breve."""
    presentation = (presentation or "").strip()
    if not presentation or presentation == name or len(presentation) > SHORT_PRESENTATION:
        return ""
    return presentation


def price_caption(row) -> tuple[str, str]:
    if row["price_ars"] is None or row["price_ars"] <= 0:
        return "Sin precio", ""
    return format_price(row["price_ars"]), f"/ {SALE_UNITS.get(row['sale_unit'], row['sale_unit'])}"


class ProductGrid(tk.Frame):
    """Muestra resultados como tarjetas. Clic agrega, clic derecho abre opciones."""

    def __init__(self, parent, load_thumbnails, *, on_activate, on_context=None, on_zoom=None):
        super().__init__(parent, background=theme.BG)
        self.load_thumbnails = load_thumbnails
        self.on_activate = on_activate
        self.on_context = on_context
        self.on_zoom = on_zoom
        self.rows = []
        self.total = 0
        self.columns = 1
        self.card_width = CARD_MIN_WIDTH
        self.highlight = 0
        self.hover = None
        self.photos = OrderedDict()
        self.photo_size = None
        self.redraw_job = None
        self.empty_text = ""
        self.name_font = font.Font(root=self, family=theme.FAMILY, size=10, weight="bold")
        self.small_font = font.Font(root=self, family=theme.FAMILY, size=9)
        self.price_font = font.Font(root=self, family=theme.FAMILY, size=14, weight="bold")
        self.badge_font = font.Font(root=self, family=theme.FAMILY, size=8, weight="bold")

        self.canvas = tk.Canvas(self, background=theme.BG, highlightthickness=0, borderwidth=0,
                                takefocus=True, yscrollincrement=8)
        self.scroll = tk.Scrollbar(self, orient="vertical", command=self.yview, width=14)
        self.canvas.configure(yscrollcommand=self.scrolled)
        self.canvas.pack(side="left", fill="both", expand=True)
        self.scroll.pack(side="right", fill="y")
        self.canvas.bind("<Configure>", lambda _e: self.schedule_redraw())
        self.canvas.bind("<Button-1>", self.click)
        self.canvas.bind("<Button-3>", self.context)
        self.canvas.bind("<Motion>", self.motion)
        self.canvas.bind("<Leave>", lambda _e: self.set_hover(None))
        self.canvas.bind("<MouseWheel>", self.wheel)
        for key, delta in (("Left", -1), ("Right", 1)):
            self.canvas.bind(f"<{key}>", lambda _e, d=delta: self.move(d))
        self.canvas.bind("<Up>", lambda _e: self.move(-self.columns))
        self.canvas.bind("<Down>", lambda _e: self.move(self.columns))
        self.canvas.bind("<Return>", self.activate_highlight)
        self.canvas.bind("<FocusIn>", lambda _e: self.draw_highlight())
        self.canvas.bind("<FocusOut>", lambda _e: self.draw_highlight())

    # Datos -----------------------------------------------------------------
    def set_rows(self, rows, *, empty_text="", keep_scroll=False):
        rows = list(rows)
        self.total = len(rows)
        self.rows = rows[:MAX_CARDS]
        self.empty_text = empty_text
        self.highlight = min(self.highlight, len(self.rows) - 1) if keep_scroll else 0
        self.hover = None
        self.redraw()
        if not keep_scroll:
            self.canvas.yview_moveto(0)
        self.draw_visible_photos()

    def clear_photos(self):
        self.photos.clear()

    def highlighted(self):
        return self.rows[self.highlight] if 0 <= self.highlight < len(self.rows) else None

    # Dibujo ----------------------------------------------------------------
    def schedule_redraw(self):
        if self.redraw_job is None:
            self.redraw_job = self.after_idle(self.redraw_now)

    def redraw_now(self):
        self.redraw_job = None
        self.redraw()
        self.draw_visible_photos()

    def geometry(self):
        width = max(self.canvas.winfo_width(), CARD_MIN_WIDTH + 2 * PADDING)
        columns = max(1, (width - 2 * PADDING + GAP) // (CARD_MIN_WIDTH + GAP))
        card_width = (width - 2 * PADDING - GAP * (columns - 1)) // columns
        return columns, card_width

    def card_box(self, index):
        row, column = divmod(index, self.columns)
        x = PADDING + column * (self.card_width + GAP)
        y = PADDING + row * (CARD_HEIGHT + GAP)
        return x, y, x + self.card_width, y + CARD_HEIGHT

    def redraw(self):
        canvas = self.canvas
        canvas.delete("all")
        self.columns, self.card_width = self.geometry()
        photo_size = (self.card_width - 20, PHOTO_HEIGHT)
        if photo_size != self.photo_size:
            self.photo_size = photo_size
            self.photos.clear()
        if not self.rows:
            canvas.create_text(canvas.winfo_width() // 2 or 300, 90, text=self.empty_text, fill=theme.MUTED,
                               font=(theme.FAMILY, 12), justify="center", width=420)
            canvas.configure(scrollregion=(0, 0, 0, 0))
            return
        for index, row in enumerate(self.rows):
            self.draw_card(index, row)
        rows = -(-len(self.rows) // self.columns)
        height = PADDING * 2 + rows * CARD_HEIGHT + (rows - 1) * GAP
        if self.total > len(self.rows):
            height += 36
            canvas.create_text(canvas.winfo_width() // 2, height - 26, fill=theme.MUTED, font=(theme.FAMILY, 10),
                               text=f"Se muestran {len(self.rows)} de {self.total} productos. Escribí más para filtrar.")
        canvas.configure(scrollregion=(0, 0, canvas.winfo_width(), height))
        self.draw_highlight()

    def draw_card(self, index, row):
        canvas = self.canvas
        x0, y0, x1, y1 = self.card_box(index)
        tag = f"card{index}"
        active = bool(row["active"]) and row["price_ars"] is not None and row["price_ars"] > 0
        canvas.create_rectangle(x0, y0, x1, y1, fill=theme.SURFACE, outline=theme.BORDER, width=1,
                                tags=(tag, "card", f"frame{index}"))
        px0, py0 = x0 + 10, y0 + 10
        canvas.create_rectangle(px0, py0, x1 - 10, py0 + PHOTO_HEIGHT, fill=theme.SURFACE_ALT, outline="",
                                tags=(tag, f"photo{index}"))
        canvas.create_text((x0 + x1) // 2, py0 + PHOTO_HEIGHT // 2, text="Sin foto", fill=theme.SUBTLE,
                           font=self.small_font, tags=(tag, f"nophoto{index}"))
        text_width = self.card_width - 20
        name = fit_lines(row["name"], self.name_font.measure, text_width, 2)
        ty = py0 + PHOTO_HEIGHT + 8
        canvas.create_text(px0, ty, text=name, anchor="nw", fill=theme.TEXT if active else theme.MUTED,
                           font=self.name_font, tags=(tag,))
        presentation = short_presentation(row["name"], row["presentation"])
        if presentation:
            canvas.create_text(px0, ty + 38, text=fit_lines(presentation, self.small_font.measure, text_width, 1),
                               anchor="nw", fill=theme.MUTED, font=self.small_font, tags=(tag,))
        price, unit = price_caption(row)
        price_color = theme.NAVY if active else theme.RED
        price_item = canvas.create_text(px0, y1 - 12, text=price, anchor="sw", fill=price_color,
                                        font=self.price_font if active else self.name_font, tags=(tag,))
        if unit:
            bx = canvas.bbox(price_item)[2]
            canvas.create_text(bx + 4, y1 - 14, text=unit, anchor="sw", fill=theme.MUTED, font=self.small_font,
                               tags=(tag,))
        badges = []
        if not row["active"]:
            badges.append(("Inactivo", theme.RED_SOFT, theme.RED))
        elif row["sale_mode"] == "weight":
            badges.append(("⚖ Por peso", theme.AMBER_SOFT, theme.AMBER))
        bx = px0 + 6
        for text, fill, color in badges:
            width = self.badge_font.measure(text) + 12
            canvas.create_rectangle(bx, py0 + 6, bx + width, py0 + 24, fill=fill, outline="",
                                    tags=(tag, f"over{index}"))
            canvas.create_text(bx + 6, py0 + 15, text=text, anchor="w", fill=color, font=self.badge_font,
                               tags=(tag, f"over{index}"))
            bx += width + 4
        if self.on_zoom is not None:
            zx, zy = x1 - 34, py0 + 6
            canvas.create_rectangle(zx, zy, zx + 22, zy + 22, fill=theme.SURFACE, outline=theme.BORDER,
                                    tags=(tag, f"zoom{index}", "zoom", f"over{index}"))
            canvas.create_text(zx + 11, zy + 11, text="⤢", fill=theme.MUTED, font=(theme.FAMILY, 10),
                               tags=(tag, f"zoom{index}", "zoom", f"over{index}"))

    def draw_highlight(self):
        canvas = self.canvas
        canvas.itemconfigure("card", outline=theme.BORDER, width=1)
        if self.hover is not None:
            canvas.itemconfigure(f"frame{self.hover}", outline=theme.TEAL, width=1)
        if self.rows and 0 <= self.highlight < len(self.rows):
            focused = self.focus_get() is canvas
            canvas.itemconfigure(f"frame{self.highlight}", outline=theme.TEAL if focused else "#9cc9c6",
                                 width=3 if focused else 2)

    def draw_visible_photos(self):
        if not self.rows or self.photo_size is None:
            return
        top = self.canvas.canvasy(0)
        bottom = top + self.canvas.winfo_height()
        first = max(0, int((top - PADDING) // (CARD_HEIGHT + GAP)) * self.columns)
        last = min(len(self.rows), int((bottom - PADDING) // (CARD_HEIGHT + GAP) + 1) * self.columns + self.columns)
        visible = range(first, last)
        missing = [self.rows[i]["id"] for i in visible if self.rows[i]["id"] not in self.photos]
        blobs = self.load_thumbnails(missing) if missing else {}
        for product_id in missing:
            self.photos[product_id] = self.make_photo(blobs.get(product_id))
        for index in visible:
            product_id = self.rows[index]["id"]
            photo = self.photos[product_id]
            self.photos.move_to_end(product_id)
            if photo is None or self.canvas.find_withtag(f"img{index}"):
                continue
            x0, y0, x1, _ = self.card_box(index)
            self.canvas.delete(f"nophoto{index}")
            item = self.canvas.create_image((x0 + x1) // 2, y0 + 10 + PHOTO_HEIGHT // 2, image=photo,
                                            tags=(f"card{index}", f"img{index}"))
            self.canvas.tag_raise(f"over{index}")
        while len(self.photos) > max(CACHE_SIZE, len(visible)):
            self.photos.popitem(last=False)

    def make_photo(self, blob):
        image = read_photo(blob)
        if image is None:
            return None
        width, height = self.photo_size
        image.thumbnail((width, height), Image.Resampling.LANCZOS)
        return ImageTk.PhotoImage(image, master=self)

    # Eventos ---------------------------------------------------------------
    def scrolled(self, first, last):
        self.scroll.set(first, last)
        self.draw_visible_photos()

    def yview(self, *args):
        self.canvas.yview(*args)
        self.draw_visible_photos()

    def wheel(self, event):
        self.canvas.yview_scroll(int(-event.delta / 120) * 6, "units")
        self.draw_visible_photos()
        return "break"

    def index_at(self, event):
        x, y = self.canvas.canvasx(event.x), self.canvas.canvasy(event.y)
        for item in reversed(self.canvas.find_overlapping(x, y, x, y)):
            for tag in self.canvas.gettags(item):
                if tag.startswith("card") and tag[4:].isdigit():
                    return int(tag[4:]), "zoom" in self.canvas.gettags(item)
        return None, False

    def motion(self, event):
        index, _ = self.index_at(event)
        self.set_hover(index)
        self.canvas.configure(cursor="hand2" if index is not None else "")

    def set_hover(self, index):
        if index != self.hover:
            self.hover = index
            self.draw_highlight()

    def click(self, event):
        index, zoom = self.index_at(event)
        if index is None:
            return
        self.highlight = index
        self.draw_highlight()
        if zoom and self.on_zoom:
            self.on_zoom(self.rows[index])
        else:
            self.on_activate(self.rows[index])

    def context(self, event):
        index, _ = self.index_at(event)
        if index is not None and self.on_context is not None:
            self.highlight = index
            self.draw_highlight()
            self.on_context(self.rows[index], event)

    def focus_grid(self):
        if self.rows:
            self.canvas.focus_set()
            self.see(self.highlight)
            self.draw_highlight()

    def move(self, delta):
        if not self.rows:
            return "break"
        self.highlight = max(0, min(len(self.rows) - 1, self.highlight + delta))
        self.see(self.highlight)
        self.draw_highlight()
        return "break"

    def see(self, index):
        _, y0, _, y1 = self.card_box(index)
        region = self.canvas.cget("scrollregion").split()
        total = float(region[3]) if len(region) == 4 and float(region[3]) else 1
        top = self.canvas.canvasy(0)
        height = self.canvas.winfo_height()
        if y0 < top:
            self.canvas.yview_moveto(max(0, (y0 - PADDING) / total))
        elif y1 > top + height:
            self.canvas.yview_moveto(max(0, (y1 + PADDING - height) / total))
        self.draw_visible_photos()

    def activate_highlight(self, _event=None):
        row = self.highlighted()
        if row is not None:
            self.on_activate(row)
        return "break"
