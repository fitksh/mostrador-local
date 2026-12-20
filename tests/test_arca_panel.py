import tkinter as tk
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock
from uuid import uuid4

from mostrador.arca import CashShift, LoginSession, SessionInfo
from mostrador.arca_panel import NO_SHIFT, ArcaPanel
from mostrador.cart import CartError


def _session(shift):
    info = SessionInfo(station_id=uuid4(), operator_id=uuid4(), permissions=frozenset({"sell"}),
                       expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
                       cash_register_id=uuid4(), active_cash_shift=shift)
    return LoginSession("cajera", info, "token")


def _shift():
    return CashShift(uuid4(), datetime.now(timezone.utc), date.today())


class OpenShiftTests(unittest.TestCase):
    def setUp(self):
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(f"Tk no está disponible: {error}")
        self.addCleanup(root.destroy)
        root.withdraw()
        store = Mock()
        store.read.return_value = None
        self.panel = ArcaPanel(root, Path("."), store=store)

    def test_fiados_reconnect_status(self):
        from mostrador import theme
        from mostrador.fiados_panel import FiadosWindow

        window = FiadosWindow(self.panel, choose=Mock())
        self.panel.connection = "ArcaDyS conectado ✓"
        window.finish_reconnect()
        self.assertEqual(window.recheck.cget("text"), "Reconectar con ArcaDyS")
        self.assertEqual(window.connection_status.cget("text"), self.panel.connection)
        self.assertEqual(str(window.connection_status.cget("foreground")), theme.GREEN)
        self.panel.connection = "Sin conexión"
        window.finish_reconnect()
        self.assertEqual(str(window.connection_status.cget("foreground")), theme.RED)

    def test_session_uses_the_open_shift_without_a_manual_step(self):
        shift = _shift()
        self.panel.accept_session(_session(shift))
        self.assertEqual(self.panel.selected_shift, shift)
        self.assertEqual(self.panel.sale_context().shift_id, shift.shift_id)

    def test_a_new_shift_replaces_the_previous_one(self):
        self.panel.accept_session(_session(_shift()))
        reopened = _shift()
        self.panel.accept_session(_session(reopened))
        self.assertEqual(self.panel.sale_context().shift_id, reopened.shift_id)

    def test_without_an_open_shift_checkout_points_to_cash(self):
        self.panel.accept_session(_session(None))
        self.assertIsNone(self.panel.selected_shift)
        with self.assertRaisesRegex(CartError, "Abrir turno"):
            self.panel.sale_context()
        self.assertIn("Caja", NO_SHIFT)


if __name__ == "__main__":
    unittest.main()
