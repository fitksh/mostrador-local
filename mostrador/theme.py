"""Paleta, tipografía y estilos ttk compartidos por todas las pantallas de Mostral."""

import tkinter as tk
from tkinter import font, ttk


FAMILY = "Segoe UI"

BG = "#eef2f5"
SURFACE = "#ffffff"
SURFACE_ALT = "#f6f8fa"
BORDER = "#dbe2e8"
TEXT = "#14232e"
MUTED = "#5d6d79"
SUBTLE = "#8a98a3"
NAVY = "#17384a"
NAVY_DARK = "#0f2836"
TEAL = "#1f7a7a"
TEAL_SOFT = "#e3f1f0"
GREEN = "#1d8348"
GREEN_DARK = "#156b39"
RED = "#b83b2e"
RED_SOFT = "#fbe9e7"
AMBER = "#a8650c"
AMBER_SOFT = "#fdf1dc"
SELECTED = "#d7ecea"


def apply(root: tk.Misc) -> ttk.Style:
    """Usa un tema plano para que los diálogos heredados también se vean actuales."""
    style = ttk.Style(root)
    style.theme_use("clam")
    base = font.nametofont("TkDefaultFont", root=root)
    base.configure(family=FAMILY, size=10)
    for name in ("TkTextFont", "TkMenuFont", "TkHeadingFont"):
        font.nametofont(name, root=root).configure(family=FAMILY, size=10)
    root.option_add("*Menu.font", (FAMILY, 11))
    root.option_add("*Menu.background", SURFACE)
    root.option_add("*Menu.activeBackground", TEAL_SOFT)
    root.option_add("*Menu.activeForeground", TEXT)
    root.option_add("*Menu.relief", "flat")
    root.option_add("*TCombobox*Listbox.font", (FAMILY, 11))
    root.option_add("*TCombobox*Listbox.selectBackground", TEAL)
    root.configure(background=BG)

    style.configure(".", background=BG, foreground=TEXT, bordercolor=BORDER, lightcolor=BG, darkcolor=BG,
                    troughcolor=SURFACE_ALT, focuscolor=TEAL, font=(FAMILY, 10), selectbackground=TEAL,
                    selectforeground="white", insertcolor=TEXT)
    style.configure("TFrame", background=BG)
    style.configure("Card.TFrame", background=SURFACE)
    style.configure("TLabel", background=BG, foreground=TEXT)
    style.configure("Card.TLabel", background=SURFACE)
    style.configure("Muted.TLabel", foreground=MUTED)
    style.configure("CardMuted.TLabel", background=SURFACE, foreground=MUTED)
    style.configure("Title.TLabel", font=(FAMILY, 18, "bold"), foreground=NAVY)
    style.configure("TLabelframe", background=BG, bordercolor=BORDER, relief="solid")
    style.configure("TLabelframe.Label", background=BG, foreground=NAVY, font=(FAMILY, 10, "bold"))
    style.configure("TSeparator", background=BORDER)

    style.configure("TButton", padding=(12, 6), relief="flat", borderwidth=1, background=SURFACE_ALT,
                    foreground=TEXT, bordercolor=BORDER, lightcolor=SURFACE_ALT, darkcolor=SURFACE_ALT,
                    font=(FAMILY, 10))
    style.map("TButton",
              background=[("disabled", SURFACE_ALT), ("pressed", SELECTED), ("active", TEAL_SOFT)],
              foreground=[("disabled", SUBTLE)],
              bordercolor=[("focus", TEAL), ("active", TEAL)],
              lightcolor=[("active", TEAL_SOFT)], darkcolor=[("active", TEAL_SOFT)])
    for name, color, hover in (("Primary", NAVY, NAVY_DARK), ("Success", GREEN, GREEN_DARK),
                               ("Accent", TEAL, "#17605f"), ("Danger", RED, "#952f24")):
        style.configure(f"{name}.TButton", background=color, foreground="white", bordercolor=color,
                        lightcolor=color, darkcolor=color, font=(FAMILY, 10, "bold"))
        style.map(f"{name}.TButton",
                  background=[("disabled", "#b9c4cc"), ("pressed", hover), ("active", hover)],
                  foreground=[("disabled", "#f2f5f7")],
                  bordercolor=[("disabled", "#b9c4cc"), ("active", hover)],
                  lightcolor=[("active", hover)], darkcolor=[("active", hover)])
    style.configure("Big.Success.TButton", font=(FAMILY, 15, "bold"), padding=(16, 12))
    style.configure("Ghost.TButton", background=SURFACE, bordercolor=SURFACE, lightcolor=SURFACE,
                    darkcolor=SURFACE, padding=(8, 4))
    style.map("Ghost.TButton", background=[("active", TEAL_SOFT)], bordercolor=[("active", TEAL_SOFT)])
    style.configure("Toolbar.TButton", padding=(12, 7), font=(FAMILY, 10))
    style.configure("Toolbar.TMenubutton", padding=(12, 7), background=SURFACE, bordercolor=BORDER,
                    relief="flat", arrowcolor=MUTED)
    style.map("Toolbar.TMenubutton", background=[("active", TEAL_SOFT)])
    style.configure("TMenubutton", background=SURFACE, bordercolor=BORDER, relief="flat", padding=(10, 5))
    style.map("TMenubutton", background=[("active", TEAL_SOFT)])

    style.configure("TEntry", padding=(8, 6), fieldbackground=SURFACE, bordercolor=BORDER,
                    lightcolor=SURFACE, darkcolor=SURFACE)
    style.map("TEntry", bordercolor=[("focus", TEAL)], lightcolor=[("focus", TEAL)])
    style.configure("Search.TEntry", padding=(12, 9))
    style.configure("TCombobox", padding=(8, 5), fieldbackground=SURFACE, background=SURFACE,
                    bordercolor=BORDER, arrowcolor=MUTED, lightcolor=SURFACE, darkcolor=SURFACE)
    style.map("TCombobox", fieldbackground=[("readonly", SURFACE)], bordercolor=[("focus", TEAL)],
              selectbackground=[("readonly", SURFACE)], selectforeground=[("readonly", TEXT)])
    style.configure("TSpinbox", padding=(8, 5), fieldbackground=SURFACE, arrowcolor=MUTED)
    style.configure("TCheckbutton", background=BG)
    style.configure("TRadiobutton", background=BG)
    style.configure("Vertical.TScrollbar", background=SURFACE_ALT, troughcolor=BG, bordercolor=BG,
                    arrowcolor=MUTED, lightcolor=SURFACE_ALT, darkcolor=SURFACE_ALT, gripcount=0)
    style.map("Vertical.TScrollbar", background=[("active", BORDER)])

    style.configure("Treeview", background=SURFACE, fieldbackground=SURFACE, foreground=TEXT,
                    bordercolor=BORDER, rowheight=30, font=(FAMILY, 10))
    style.map("Treeview", background=[("selected", SELECTED)], foreground=[("selected", TEXT)])
    style.configure("Treeview.Heading", background=SURFACE_ALT, foreground=MUTED, relief="flat",
                    bordercolor=BORDER, font=(FAMILY, 9, "bold"), padding=(6, 6))
    style.map("Treeview.Heading", background=[("active", BORDER)])
    style.configure("TNotebook", background=BG, bordercolor=BORDER)
    style.configure("TNotebook.Tab", padding=(14, 6), background=SURFACE_ALT, bordercolor=BORDER)
    style.map("TNotebook.Tab", background=[("selected", SURFACE)], foreground=[("selected", NAVY)])
    return style


def money_parts(text: str) -> tuple[str, str]:
    """Separa '$1.234,50' en entero y centavos para mostrar los centavos más chicos."""
    whole, _, cents = text.partition(",")
    return whole, f",{cents}" if cents else ""
