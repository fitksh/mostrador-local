"""Interfaz de consulta del programa, independiente de la sincronización del catálogo."""

import os
import tkinter as tk
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread
from tkinter import ttk

from mostrador.window_placement import center_window
from mostrador.branding import APP_NAME
from mostrador.updates import CACHE_AGE, INSTALL_MODE, UpdateChannel, UpdateError


class UpdatePanel(ttk.Frame):
    def __init__(self, parent, directory: Path, version: str | None, *, install=None):
        super().__init__(parent, padding=(0, 4, 0, 0))
        self.directory = directory
        self.version = version
        self.install = install
        self.channel = None
        self.release = None
        self.prepared = None
        self.details = None
        self.events = SimpleQueue()
        self.callback = None
        self.check_timer = None
        self.busy = False

        ttk.Label(self, text=f"Versión {version}" if version else "Versión de desarrollo").pack(side="left")
        self.status = ttk.Label(self, wraplength=280)
        self.status.pack(side="left", padx=10)
        self.check_button = ttk.Button(self, text="Buscar actualización", command=lambda: self.check(manual=True))
        self.check_button.pack(side="right")
        self.offer_button = ttk.Button(self, text="Ver actualización…", command=self.show_offer)
        self.folder_button = ttk.Button(self, text="Abrir carpeta", command=self.open_folder)
        self.install_button = ttk.Button(self, text="Instalar y reiniciar", command=lambda: self.install(self.release))
        self.bind("<Destroy>", self.stop)
        if version:
            self.check_timer = self.after_idle(self.scheduled_check)
        else:
            self.check_button.pack_forget()

    def stop(self, event):
        if event.widget is self:
            if self.callback is not None:
                self.after_cancel(self.callback)
            if self.check_timer is not None:
                self.after_cancel(self.check_timer)

    def scheduled_check(self):
        self.check_timer = self.after(CACHE_AGE * 1000, self.scheduled_check)
        if self.release is None:
            self.check()

    def check(self, *, manual=False):
        if self.busy:
            return
        if self.details is not None and self.details.winfo_exists():
            self.details.destroy()
        self.offer_button.pack_forget()
        self.folder_button.pack_forget()
        self.install_button.pack_forget()
        self.status.configure(text="Buscando actualización…")

        def lookup():
            channel = UpdateChannel(self.directory, self.version)
            release = channel.check(refresh=manual)
            if release and not manual:
                try:
                    with (self.directory / "aplazada.txt").open("rb") as file:
                        deferred = file.read(30).decode("ascii").strip()
                except (OSError, UnicodeError):
                    deferred = None
                if deferred == release.version:
                    return channel, None, "Actualización aplazada."
            message = f"Disponible la versión {release.version}." if release else "El programa está al día."
            return channel, release, message

        self.run(lookup, self.show_availability)

    def show_availability(self, outcome):
        self.channel, self.release, message = outcome
        self.status.configure(text=message)
        if self.release:
            self.offer_button.pack(side="right", padx=(0, 6))

    def show_offer(self):
        if self.busy or self.release is None:
            return
        if self.details is not None and self.details.winfo_exists():
            self.details.lift()
            return
        release = self.release
        self.details = dialog = tk.Toplevel(self)
        dialog.withdraw()
        dialog.title(f"Actualización de {APP_NAME}")
        dialog.transient(self.winfo_toplevel())
        frame = ttk.Frame(dialog, padding=16)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=f"Versión instalada {self.version} · Disponible {release.version}").pack(anchor="w")
        if release.notes:
            ttk.Label(frame, text=release.notes, justify="left", wraplength=430).pack(anchor="w", pady=(8, 0))
        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=(14, 0))
        ttk.Button(buttons, text="Descargar", command=self.download).pack(side="right")
        ttk.Button(buttons, text="Más tarde", command=self.defer).pack(side="right", padx=(0, 8))
        center_window(dialog)
        dialog.deiconify()

    def defer(self):
        self.details.destroy()
        self.offer_button.pack_forget()
        self.status.configure(text="Actualización aplazada.")
        try:
            (self.directory / "aplazada.txt").write_text(self.release.version, encoding="ascii")
        except OSError:
            self.status.configure(text="Actualización aplazada para esta sesión.")
        else:
            self.release = None

    def download(self):
        if self.busy:
            return
        self.details.destroy()
        self.folder_button.pack_forget()
        self.status.configure(text="Descargando instalador…")
        self.run(
            lambda: self.channel.download(self.release, lambda done, total: self.events.put(("progress", (done, total)))),
            self.show_prepared,
        )

    def show_prepared(self, path):
        self.prepared = path
        self.status.configure(text=f"Instalador {self.release.version} verificado.")
        self.offer_button.pack_forget()
        self.folder_button.pack(side="right", padx=(0, 6))
        if self.install is not None and self.release.install_mode == INSTALL_MODE:
            self.install_button.pack(side="right", padx=(0, 6))

    def open_folder(self):
        try:
            os.startfile(self.prepared.parent)
        except OSError:
            self.status.configure(text="No se pudo abrir la carpeta del instalador.")

    def run(self, work, on_result):
        self.busy = True
        self.check_button.state(["disabled"])
        self.offer_button.state(["disabled"])

        def worker():
            try:
                result = work()
            except UpdateError as exc:
                self.events.put(("error", str(exc)))
            except Exception:
                self.events.put(("error", "No se pudo completar la actualización del programa."))
            else:
                self.events.put(("result", result))

        Thread(target=worker, name="mostral-updates", daemon=True).start()
        self.callback = self.after(100, self.poll, on_result)

    def poll(self, on_result):
        self.callback = None
        while True:
            try:
                kind, value = self.events.get_nowait()
            except Empty:
                self.callback = self.after(100, self.poll, on_result)
                return
            if kind == "progress":
                done, total = value
                self.status.configure(text=f"Descargando instalador… {done * 100 // total}%")
                continue
            self.busy = False
            self.check_button.state(["!disabled"])
            self.offer_button.state(["!disabled"])
            if kind == "error":
                self.status.configure(text=value)
            else:
                on_result(value)
            return
