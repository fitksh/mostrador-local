"""Vista ampliada de la foto del producto."""

import ctypes
import io
import tkinter as tk
from ctypes import wintypes
from queue import Empty, SimpleQueue
from threading import Event, Thread
from tkinter import ttk

from PIL import Image, ImageTk

from mostrador.large_photo import load_photo


ZOOM_STEPS = (0.5, 0.75, 1, 1.5, 2, 3, 4)
FIT_ZOOM = ZOOM_STEPS.index(1)
PHOTO_WIDTH, PHOTO_HEIGHT = 1040, 820
MIN_PHOTO_WIDTH, MIN_PHOTO_HEIGHT = 330, 240
WINDOW_MARGIN = 14
TITLE_BAR_SPACE = 32


def read_photo(blob: bytes | None) -> Image.Image | None:
    if blob is None:
        return None
    try:
        with Image.open(io.BytesIO(blob), formats=["PNG"]) as source:
            return source.convert("RGBA")
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


def monitor_work_area(parent: tk.Tk) -> tuple[int, int, int, int]:
    if parent.tk.call("tk", "windowingsystem") == "win32":
        class MonitorInfo(ctypes.Structure):
            _fields_ = [
                ("size", wintypes.DWORD),
                ("monitor", wintypes.RECT),
                ("work", wintypes.RECT),
                ("flags", wintypes.DWORD),
            ]

        user32 = ctypes.WinDLL("user32")
        user32.MonitorFromWindow.argtypes = (wintypes.HWND, wintypes.DWORD)
        user32.MonitorFromWindow.restype = wintypes.HANDLE
        user32.GetMonitorInfoW.argtypes = (wintypes.HANDLE, ctypes.POINTER(MonitorInfo))
        user32.GetMonitorInfoW.restype = wintypes.BOOL
        monitor = user32.MonitorFromWindow(parent.winfo_id(), 2)  # Nearest monitor if off-screen.
        info = MonitorInfo(size=ctypes.sizeof(MonitorInfo))
        if monitor and user32.GetMonitorInfoW(monitor, ctypes.byref(info)):
            area = info.work
            return area.left, area.top, area.right, area.bottom
    return 0, 0, parent.winfo_screenwidth(), parent.winfo_screenheight()


def photo_geometry(
    work_area: tuple[int, int, int, int],
    protected_columns: tuple[int, int] | None,
) -> tuple[int, int, int, int]:
    left, top, right, bottom = work_area
    left, right = left + WINDOW_MARGIN, right - WINDOW_MARGIN
    width = min(PHOTO_WIDTH, right - left)
    height = min(PHOTO_HEIGHT, bottom - top - TITLE_BAR_SPACE - 2 * WINDOW_MARGIN)
    x = (left + right - width) // 2
    y = (top + bottom - height - TITLE_BAR_SPACE) // 2

    if protected_columns is not None:
        price_left, plu_right = protected_columns
        left_limit = min(right, price_left - WINDOW_MARGIN)
        right_limit = max(left, plu_right + WINDOW_MARGIN)
        if x < right_limit and x + width > left_limit:
            space_left = left_limit - left
            space_right = right - right_limit
            if space_left >= MIN_PHOTO_WIDTH or space_left >= space_right:
                right = left_limit
            else:
                left = right_limit
            width = min(width, right - left)
            x = min(max(x, left), right - width)
    return width, height, x, y


class PhotoWindow(tk.Toplevel):
    def __init__(
        self, parent: tk.Tk, product_name: str, image: Image.Image,
        *, protected_columns: tuple[int, int] | None = None,
    ):
        super().__init__(parent)
        self.title(product_name)
        self.transient(parent)
        width, height, x, y = photo_geometry(monitor_work_area(parent), protected_columns)
        self.minsize(min(MIN_PHOTO_WIDTH, width), min(MIN_PHOTO_HEIGHT, height))
        self.geometry(f"{width}x{height}+{x}+{y}")
        self.source = image
        self.cancelled = Event()
        self.poll_id = None
        self.zoom = FIT_ZOOM
        self.photo = None

        frame = ttk.Frame(self, padding=12)
        frame.pack(fill="both", expand=True)
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        self.canvas = tk.Canvas(frame, background="white", highlightthickness=0)
        self.canvas.grid(row=0, column=0, sticky="nsew")
        vertical = ttk.Scrollbar(frame, orient="vertical", command=self.canvas.yview)
        vertical.grid(row=0, column=1, sticky="ns")
        horizontal = ttk.Scrollbar(frame, orient="horizontal", command=self.canvas.xview)
        horizontal.grid(row=1, column=0, sticky="ew")
        self.canvas.configure(xscrollcommand=horizontal.set, yscrollcommand=vertical.set)
        self.image_item = self.canvas.create_image(0, 0)

        controls = ttk.Frame(frame)
        controls.grid(row=2, columnspan=2, pady=(10, 0))
        self.zoom_out = ttk.Button(controls, text="Alejar", command=lambda: self.change_zoom(-1))
        self.zoom_out.pack(side="left")
        self.zoom_in = ttk.Button(controls, text="Acercar", command=lambda: self.change_zoom(1))
        self.zoom_in.pack(side="left", padx=6)
        ttk.Button(controls, text="Ajustar", command=self.fit).pack(side="left")
        self.zoom_label = ttk.Label(controls, width=8, anchor="center")
        self.zoom_label.pack(side="left")

        self.canvas.bind("<Configure>", self.render)
        self.canvas.bind("<MouseWheel>", self.wheel_zoom)
        self.bind("<Escape>", lambda _event: self.destroy())
        self.zoom_in.focus_set()

    def request_photo(self, directory, product_id, thumbnail):
        result = SimpleQueue()
        cancelled = self.cancelled

        def download():
            image = None
            try:
                image = load_photo(directory, product_id, thumbnail, cancelled)
            finally:
                result.put(image)

        def poll():
            self.poll_id = None
            if cancelled.is_set():
                return
            try:
                image = result.get_nowait()
            except Empty:
                self.poll_id = self.after(40, poll)
                return
            if image is not None:
                self.source = image
                self.photo = None
                self.render()

        Thread(target=download, name="mostral-foto", daemon=True).start()
        self.poll_id = self.after(40, poll)

    def destroy(self):
        self.cancelled.set()
        if self.poll_id is not None:
            self.after_cancel(self.poll_id)
            self.poll_id = None
        super().destroy()

    def change_zoom(self, steps: int):
        zoom = max(0, min(len(ZOOM_STEPS) - 1, self.zoom + steps))
        if zoom != self.zoom:
            self.zoom = zoom
            self.render()

    def wheel_zoom(self, event):
        if event.delta:
            self.change_zoom(1 if event.delta > 0 else -1)

    def fit(self):
        self.zoom = FIT_ZOOM
        self.render()

    def render(self, _event=None):
        width, height = self.canvas.winfo_width(), self.canvas.winfo_height()
        fit_scale = min(width / self.source.width, height / self.source.height, 3)
        scale = fit_scale * ZOOM_STEPS[self.zoom]
        size = max(1, round(self.source.width * scale)), max(1, round(self.source.height * scale))
        if self.photo is None or (self.photo.width(), self.photo.height()) != size:
            resized = self.source.resize(size, Image.Resampling.LANCZOS)
            self.photo = ImageTk.PhotoImage(resized, master=self)
            self.canvas.itemconfigure(self.image_item, image=self.photo)

        center_x = sum(self.canvas.xview()) / 2
        center_y = sum(self.canvas.yview()) / 2
        area_width, area_height = max(width, size[0]), max(height, size[1])
        self.canvas.coords(self.image_item, area_width // 2, area_height // 2)
        self.canvas.configure(scrollregion=(0, 0, area_width, area_height))
        self.canvas.xview_moveto(center_x - width / (2 * area_width))
        self.canvas.yview_moveto(center_y - height / (2 * area_height))
        self.zoom_out.configure(state="disabled" if self.zoom == 0 else "normal")
        self.zoom_in.configure(state="disabled" if self.zoom == len(ZOOM_STEPS) - 1 else "normal")
        self.zoom_label.configure(text=f"{scale:.0%}")
