"""Ubicación de ventanas en el área útil del monitor de Mostral."""

import ctypes
import tkinter as tk
from ctypes import wintypes
from tkinter import simpledialog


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
        found = monitor and user32.GetMonitorInfoW(monitor, ctypes.byref(info))
        if found and not info.flags & 1:
            # SPI_GETWORKAREA sólo conoce el monitor principal.
            area = info.work
            return area.left, area.top, area.right, area.bottom
        area = wintypes.RECT()
        if user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(area), 0):
            return area.left, area.top, area.right, area.bottom
        if found:
            area = info.work
            return area.left, area.top, area.right, area.bottom
    return 0, 0, parent.winfo_screenwidth(), max(1, parent.winfo_screenheight() - 48)


def centered_geometry(width, height, area, max_height=None):
    """Devuelve tamaño de cliente y origen exterior, reservando marco y título."""
    left, top, right, bottom = area
    width = max(1, min(width, right - left - 24))
    height = max(1, min(height, bottom - top - 60, max_height or height))
    x = left + max(0, (right - left - width - 16) // 2)
    y = top + max(0, (bottom - top - height - 48) // 2)
    return width, height, x, y


def center_window(win, parent=None, max_height=None, *, size=None, preferred_x=None):
    win.update_idletasks()
    area = monitor_work_area((parent or win.master or win).winfo_toplevel())
    width, height = size or (win.winfo_reqwidth(), win.winfo_reqheight())
    mw, mh = win.minsize()
    width, height, x, y = centered_geometry(max(width, mw), max(height, mh), area, max_height)
    if preferred_x is not None:
        # La foto ampliada deja libres precio y PLU siempre que haya espacio.
        x = max(area[0], min(preferred_x, area[2] - width - 16))
    win.minsize(min(mw, width), min(mh, height))
    win.maxsize(*centered_geometry(area[2] - area[0], area[3] - area[1], area, max_height)[:2])
    win.geometry(f"{width}x{height}+{x}+{y}")


class CenteredDialog(simpledialog.Dialog):
    def wm_deiconify(self):
        # simpledialog llama a wm_deiconify tras calcular su posición por defecto.
        center_window(self, self.parent)
        return super().wm_deiconify()
