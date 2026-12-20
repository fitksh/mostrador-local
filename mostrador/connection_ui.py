"""Estado de la conexión en el mostrador."""
import tkinter as tk
from tkinter import ttk

from mostrador import theme

CONNECTED = "ArcaDyS conectado ✓"
RECONNECT = "Reconectar con ArcaDyS"
HELP = "Mostral revisa la conexión solo; usalo si ves un error de conexión"


def show_connection(label, message):
    color = theme.GREEN if message == CONNECTED else theme.RED
    if message in ("Pendiente de revisión.", "Sin puesto configurado.", "Conectando…"):
        color = theme.MUTED
    label.configure(text=message, foreground=color)


def reconnect_button(parent, command):
    button = ttk.Button(parent, text=RECONNECT, command=command)
    tip = None

    def hide(_event):
        nonlocal tip
        if tip is not None:
            tip.destroy()
            tip = None

    def show(event):
        nonlocal tip
        hide(event)
        tip = tk.Toplevel(button)
        tip.overrideredirect(True)
        ttk.Label(tip, text=HELP, padding=6, relief="solid").pack()
        tip.update_idletasks()
        x = button.winfo_rootx() + button.winfo_width() - tip.winfo_reqwidth()
        tip.geometry(f"+{max(0, x)}+{button.winfo_rooty() + button.winfo_height() + 2}")

    button.bind("<Enter>", show)
    button.bind("<Leave>", hide)
    button.bind("<ButtonPress>", hide)
    return button
