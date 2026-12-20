import tkinter as tk
import unittest
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mostrador import theme
from mostrador.checkout_dialog import CheckoutDialog


class CheckoutTests(unittest.TestCase):
    def test_exact_electronic_deducts_cash_account_and_confirmed_payments(self):
        dialog = CheckoutDialog.__new__(CheckoutDialog)
        dialog.order = SimpleNamespace(total=Decimal("12500.50"))
        dialog.attempts = [SimpleNamespace(amount=Decimal("1000"), reference="123")]
        dialog.received = Mock()
        dialog.received.get.return_value = "2.000"
        dialog.account = object()
        dialog.credit_amount = Mock()
        dialog.credit_amount.get.return_value = "3.000"
        dialog.electronic_amount = Mock()
        dialog.exact_electronic()
        dialog.electronic_amount.set.assert_called_once_with("6.500,50")

    def test_cannot_register_placeholder_as_last_method(self):
        dialog = CheckoutDialog.__new__(CheckoutDialog)
        dialog.method = Mock()
        dialog.method.current.return_value = -1
        dialog.error = Mock()
        dialog.change_payments = Mock()
        dialog.with_electronic_verification = Mock()
        dialog.register()
        dialog.with_electronic_verification.assert_not_called()
        dialog.error.reset_mock()
        dialog.register_verified()
        dialog.change_payments.assert_not_called()
        dialog.error.set.assert_called_once()


class CheckoutLayoutTests(unittest.TestCase):
    def test_checkout_at_125_percent(self):
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        self.addCleanup(root.destroy)
        root.tk.call("tk", "scaling", 120 / 72)
        theme.apply(root)
        root.update()
        store = Mock()
        store.attempts.return_value = []
        order = SimpleNamespace(id="12345678", total=Decimal("12500"))
        with patch("mostrador.window_placement.monitor_work_area", return_value=(0, 0, 1366, 720)), \
                patch.object(CheckoutDialog, "wait_window"):
            dialog = CheckoutDialog(root, order, store, SimpleNamespace(offline=False), None,
                                    SimpleNamespace(online_session=None))
            root.update()
            self.assertFalse(dialog.scrollbar.winfo_ismapped())
            self.assertFalse(dialog.credit_section.winfo_ismapped())
            self.assertFalse(dialog.electronic_section.winfo_ismapped())
            self.assertEqual(dialog.method.get(), "Elegí el medio")
            self.assertTrue(dialog.register_button.instate(["disabled"]))
            dialog.received.set("15000")
            root.update()
            self.assertIn("Vuelto", dialog.change_label.cget("text"))
            with patch.object(dialog, "save") as save:
                with patch.object(dialog, "focus_get", return_value=dialog.confirm_button):
                    dialog.confirm_with_enter()
                    save.assert_not_called()
                with patch.object(dialog, "focus_get", return_value=dialog.method):
                    dialog.confirm_with_enter()
                    save.assert_called_once()
            dialog.credit_section.header.invoke()
            dialog.electronic_section.header.invoke()
            dialog.attempts = [SimpleNamespace(reference=None, amount=Decimal("1000"), method="transfer")]
            dialog.render_payments()
            dialog.error.set("Error de prueba " * 12)
            root.update()
            self.assertTrue(dialog.scrollbar.winfo_ismapped())
            button = dialog.confirm_button
            y = button.winfo_rooty()
            self.assertLessEqual(y + button.winfo_height(), 720)
            dialog.canvas.yview_moveto(1)
            root.update()
            self.assertGreater(dialog.canvas.yview()[0], 0)
            self.assertEqual(button.winfo_rooty(), y)
            dialog.cancel()

            store.attempts.return_value = dialog.attempts
            pending = SimpleNamespace(customer_id="123", id="456")
            reopened = CheckoutDialog(root, order, store, SimpleNamespace(offline=False), None,
                                      SimpleNamespace(online_session=None), pending=pending)
            root.update()
            self.assertTrue(reopened.credit_section.winfo_ismapped())
            self.assertTrue(reopened.pending_payment.winfo_ismapped())
            reopened.cancel()
