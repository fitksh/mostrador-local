import json
import subprocess
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import patch

from mostrador.scale_clock import PROFILE_NAME, TIMEOUT_SECONDS, ScaleClockPanel, sync_scale_clock


class ScaleClockTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.kretz = Path(temporary.name) / "Kretz con espacios"
        self.profile_path = Path(temporary.name) / PROFILE_NAME
        self.profile = {"kretz_root": str(self.kretz), "device": 1, "adapter_id": "a" * 64}
        self.profile_path.write_text(json.dumps(self.profile), encoding="utf-8")
        self.launch = self.enterContext(patch("mostrador.scale_clock.start_external_process"))
        self.process = self.launch.return_value.__enter__.return_value

    def test_only_exit_zero_confirms_and_exit_one_reports_skipped(self):
        for code, message in (
            (0, "La balanza confirmó el cambio de fecha y hora"),
            (1, "Se omitió la sincronización. Revisá la conexión o si el puerto está ocupado."),
            (2, "No se pudo confirmar la sincronización"),
            (99, "No se pudo confirmar la sincronización"),
        ):
            with self.subTest(code=code):
                self.launch.reset_mock()
                self.process.wait.return_value = code
                self.assertEqual(sync_scale_clock(self.profile_path), message)
                self.launch.assert_called_once_with(
                    [
                        str(self.kretz / ".venv" / "Scripts" / "python.exe"),
                        "-B",
                        str(self.kretz / "scripts" / "sync_clock_startup.py"),
                        "run", "--device", "01", "--adapter-id", self.profile["adapter_id"],
                    ],
                    cwd=self.kretz, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
                self.process.wait.assert_called_once_with(timeout=TIMEOUT_SECONDS)

    def test_start_error_fails_without_retry(self):
        self.launch.side_effect = FileNotFoundError("No se encontró el Python de Kretz")
        self.assertEqual(sync_scale_clock(self.profile_path), "No se pudo confirmar la sincronización")
        self.launch.assert_called_once()

    def test_timeout_kills_the_process_and_fails_without_retry(self):
        self.process.wait.side_effect = subprocess.TimeoutExpired("python.exe", TIMEOUT_SECONDS)
        self.assertEqual(sync_scale_clock(self.profile_path), "No se pudo confirmar la sincronización")
        self.process.kill.assert_called_once()
        self.launch.assert_called_once()

    def test_missing_or_invalid_profile_does_not_start_a_process(self):
        self.profile_path.unlink()
        self.assertEqual(sync_scale_clock(self.profile_path), "No se pudo confirmar la sincronización")
        self.profile_path.write_text(json.dumps({**self.profile, "adapter_id": "COM3"}), encoding="utf-8")
        self.assertEqual(sync_scale_clock(self.profile_path), "No se pudo confirmar la sincronización")
        self.launch.assert_not_called()

    def test_button_ignores_double_click_until_the_current_process_finishes(self):
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk necesita una pantalla para probar el botón: {error}")
        self.addCleanup(root.destroy)
        root.withdraw()
        panel = ScaleClockPanel(root, self.profile_path)
        self.assertEqual(panel.button.cget("text"), "Sincronizar fecha y hora de la balanza")
        self.launch.assert_not_called()
        entered = Event()
        release = Event()

        def wait_for_exit(*, timeout):
            entered.set()
            return 0 if release.wait(5) else 2

        self.process.wait.side_effect = wait_for_exit
        try:
            panel.button.invoke()
            self.assertTrue(entered.wait(5))
            self.assertTrue(panel.button.instate(["disabled"]))
            self.assertEqual(panel.status.cget("text"), "Sincronizando…")
            panel.button.invoke()
            panel.start()
            self.launch.assert_called_once()
        finally:
            release.set()

        deadline = time.monotonic() + 5
        while panel.busy and time.monotonic() < deadline:
            root.update()
            time.sleep(0.01)

        self.assertTrue(panel.button.instate(["!disabled"]))
        self.assertEqual(panel.status.cget("text"), "La balanza confirmó el cambio de fecha y hora")
        self.launch.assert_called_once()
