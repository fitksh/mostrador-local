import os
import sqlite3
import tkinter as tk
from pathlib import Path
from tkinter import messagebox

from mostrador.catalog import Catalog, CatalogError
from mostrador.ui import CounterWindow


def main() -> None:
    root = tk.Tk()
    root.withdraw()
    local_root = Path(os.environ.get("LOCALAPPDATA") or Path.home())
    try:
        catalog = Catalog(local_root / "Mostrador Local" / "datos" / "catalogo.sqlite3")
        CounterWindow(root, catalog)
    except (OSError, sqlite3.Error, CatalogError) as exc:
        messagebox.showerror("Mostrador Local", f"No se pudo abrir el catálogo local.\n\n{exc}", parent=root)
        root.destroy()
        return
    root.deiconify()
    root.mainloop()


if __name__ == "__main__":
    main()
