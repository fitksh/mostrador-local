"""Respaldo manual del reloj de la balanza Kretz."""

import json
import re
import subprocess
from pathlib import Path
from queue import Empty, SimpleQueue
from threading import Thread
from tkinter import ttk

from mostrador.windows_process import start_external_process


PROFILE_NAME = "balanza-reloj.json"
BUTTON_TEXT = "Sincronizar fecha y hora de la balanza"
CONFIRMED = "La balanza confirmó el cambio de fecha y hora"
SKIPPED = "Se omitió la sincronización. Revisá la conexión o si el puerto está ocupado."
FAILED = "No se pudo confirmar la sincronización"
TIMEOUT_SECONDS = 180  # Mismo límite que la tarea de Windows, incluidas las dos llamadas a JDataGate.


def sync_scale_clock(profile_path: Path) -> str:
    try:
        profile = json.loads(profile_path.read_text(encoding="utf-8-sig"))
        if not isinstance(profile, dict):
            return FAILED
        directory = profile.get("kretz_root")
        device = profile.get("device")
        adapter_id = profile.get("adapter_id")
        if (not isinstance(directory, str) or not Path(directory).is_absolute()
                or type(device) is not int or not 1 <= device <= 99
                or not isinstance(adapter_id, str) or not re.fullmatch(r"[0-9a-f]{64}", adapter_id)):
            return FAILED

        root = Path(directory)
        python = root / ".venv" / "Scripts" / "python.exe"
        script = root / "scripts" / "sync_clock_startup.py"
        args = [str(python), "-B", str(script), "run", "--device", f"{device:02d}", "--adapter-id", adapter_id]
        with start_external_process(
            args, cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        ) as process:
            try:
                code = process.wait(timeout=TIMEOUT_SECONDS)
            except subprocess.TimeoutExpired:
                process.kill()
                return FAILED
    except (OSError, ValueError):
        return FAILED

    if code == 0:
        return CONFIRMED
    if code == 1:
        return SKIPPED
    return FAILED


class ScaleClockPanel(ttk.Frame):
    def __init__(self, parent, profile_path: Path):
        super().__init__(parent, padding=(0, 4, 0, 0))
        self.profile_path = profile_path
        self.results = SimpleQueue()
        self.busy = False
        self.callback = None
        self.button = ttk.Button(self, text=BUTTON_TEXT, command=self.start)
        self.button.pack(side="right", padx=(8, 0))
        self.status = ttk.Label(self, text="Usalo con la balanza libre y fuera de una venta.", wraplength=360)
        self.status.pack(side="left", fill="x", expand=True)
        self.bind("<Destroy>", self.stop)

    def start(self):
        if self.busy:
            return
        self.busy = True
        self.button.state(["disabled"])
        self.status.configure(text="Sincronizando…")

        def worker():
            try:
                result = sync_scale_clock(self.profile_path)
            except Exception:
                result = FAILED
            self.results.put(result)

        try:
            Thread(target=worker, name="mostral-scale-clock", daemon=False).start()
        except RuntimeError:
            self.results.put(FAILED)
        self.callback = self.after(100, self.poll)

    def poll(self):
        self.callback = None
        try:
            result = self.results.get_nowait()
        except Empty:
            self.callback = self.after(100, self.poll)
            return
        self.status.configure(text=result)
        self.busy = False
        self.button.state(["!disabled"])

    def stop(self, event):
        if event.widget is self and self.callback is not None:
            self.after_cancel(self.callback)
            self.callback = None
