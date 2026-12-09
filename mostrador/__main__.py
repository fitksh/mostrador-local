import os
import sqlite3
import sys
import tkinter as tk
from pathlib import Path
from tkinter import messagebox

from mostrador.branding import APP_NAME, profile_directory
from mostrador.catalog import Catalog, CatalogError
from mostrador.install_update import (
    close_handle, hold_installation, installation_root, open_startup_event, signal_startup, wait_for_update_commit,
)
from mostrador.labels import label_station_config
from mostrador.ui import CounterWindow
from mostrador.updates import UpdateError


def main() -> int:
    installation = installation_root()
    args = sys.argv[1:]
    startup = None
    if len(args) == 2 and args[0] == "--verificar-arranque":
        if installation is None:
            return 1
        try:
            startup = open_startup_event(args[1])
        except OSError:
            return 1
    try:
        return run(installation, startup, "--actualizacion-fallida" in args)
    finally:
        if startup is not None:
            close_handle(startup)


def run(installation, startup, recovered: bool) -> int:
    root = tk.Tk()
    root.withdraw()
    if installation is not None:
        try:
            hold_installation(installation, checking_startup=startup is not None)
        except (OSError, UpdateError) as exc:
            if startup is None:
                detail = str(exc) if isinstance(exc, UpdateError) else (
                    "Ya hay una instancia de Mostral abierta o una actualización en curso."
                )
                messagebox.showinfo(
                    APP_NAME, detail, parent=root,
                )
            root.destroy()
            return 1
    local_root = Path(os.environ.get("LOCALAPPDATA") or Path.home())
    try:
        profile = profile_directory(local_root)
        catalog = Catalog(profile / "datos" / "catalogo.sqlite3",
                          label_station=label_station_config(profile / "etiquetas.json"))
        window = CounterWindow(root, catalog, installation=installation)
        if startup is not None:
            if window.draft_store is None:
                raise CatalogError("No se pudo abrir la base operativa.")
            # Keep the window and background jobs stopped until the installer commits the swap.
            signal_startup(startup)
            wait_for_update_commit(installation)
    except UpdateError:
        root.destroy()
        return 1
    except (OSError, sqlite3.Error, CatalogError) as exc:
        if startup is None:
            messagebox.showerror(APP_NAME, f"No se pudo abrir el catálogo local.\n\n{exc}", parent=root)
        root.destroy()
        return 1
    def ready():
        try:
            if sys.platform == "win32":
                root.state("zoomed")
            else:
                root.deiconify()
        except (OSError, tk.TclError):
            root.destroy()

    # Show the window and confirm startup after the first catalog search, before idle jobs start.
    root.after(0, ready)
    if installation is not None and recovered:
        root.after_idle(lambda: messagebox.showwarning(
            f"Actualización de {APP_NAME}",
            "La actualización no se completó. Se reabrió la versión anterior.\n\n"
            f"Registro: {installation / 'actualizacion.log'}", parent=root,
        ))
    root.mainloop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
