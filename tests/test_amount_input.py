import tkinter as tk
from tkinter import ttk
import unittest
from decimal import Decimal

from mostrador.amount_input import amount_entry, format_amount, group_thousands
from mostrador.cart import CartError, plain_amount
from mostrador.checkout import read_amount


class AmountEntryTest(unittest.TestCase):
    def test_cursor_after_typing_editing_and_deleting(self):
        try:
            root = tk.Tk()
        except tk.TclError as error:
            self.skipTest(str(error))
        self.addCleanup(root.destroy)
        entry = ttk.Entry(root)
        entry.pack()
        amount_entry(entry)
        root.update()
        for digit in "1234567":
            entry.insert("insert", digit)
            root.update()
        self.assertEqual((entry.get(), entry.index("insert")), ("1.234.567", 9))
        entry.icursor(3)
        entry.delete("insert")
        root.update()
        self.assertEqual((entry.get(), entry.index("insert")), ("124.567", 2))
        entry.insert("insert", "9")
        root.update()
        self.assertEqual((entry.get(), entry.index("insert")), ("1.294.567", 4))
        entry.delete(0, "end")
        root.update()
        self.assertEqual((entry.get(), entry.index("insert")), ("", 0))


class GroupThousandsTest(unittest.TestCase):
    def test_groups_from_the_right(self):
        for digits, expected in (("", ""), ("5", "5"), ("999", "999"), ("1000", "1.000"),
                                 ("25000", "25.000"), ("1234567", "1.234.567")):
            self.assertEqual(group_thousands(digits), expected)


class FormatAmountTest(unittest.TestCase):
    def test_adds_dots_while_typing(self):
        text = ""
        for digit in "1000000":
            text, cursor = format_amount(text + digit)
            self.assertEqual(cursor, len(text))
        self.assertEqual(text, "1.000.000")

    def test_keeps_cursor_behind_the_same_digit(self):
        # Se escribe un 5 después del primer dígito de "100.000": "15|00.000" → "1.5|00.000".
        self.assertEqual(format_amount("1500.000", 2), ("1.500.000", 3))
        # Se borra el 5: el cursor vuelve detrás del 1.
        self.assertEqual(format_amount("1.00.000", 1), ("100.000", 1))
        # Se borra un dígito al lado de un punto.
        self.assertEqual(format_amount("1.00", 2), ("100", 1))

    def test_ignores_typed_dots_letters_and_leading_zeros(self):
        self.assertEqual(format_amount("1.0a0.0")[0], "1.000")
        self.assertEqual(format_amount("0001500", 4), ("1.500", 1))
        self.assertEqual(format_amount("0")[0], "0")
        self.assertEqual(format_amount("")[0], "")

    def test_keeps_existing_cents_and_drops_stray_commas(self):
        self.assertEqual(format_amount("1234,50")[0], "1.234,50")
        self.assertEqual(format_amount("1,0000", 2), ("10.000", 1))


class ReadGroupedAmountTest(unittest.TestCase):
    def test_reads_amounts_with_thousand_dots(self):
        self.assertEqual(read_amount("1.000"), Decimal("1000.00"))
        self.assertEqual(read_amount("1.234.567"), Decimal("1234567.00"))
        self.assertEqual(read_amount("1.234,50"), Decimal("1234.50"))

    def test_keeps_the_previous_formats(self):
        self.assertEqual(read_amount("1000"), Decimal("1000.00"))
        self.assertEqual(read_amount("10,5"), Decimal("10.50"))
        self.assertEqual(read_amount("100.50"), Decimal("100.50"))

    def test_rejects_badly_grouped_amounts(self):
        for text in ("1.00.000", "10.0000", "1.000.", ".500", "1,000.50"):
            with self.assertRaises(CartError):
                read_amount(text)

    def test_plain_amount_only_touches_grouped_text(self):
        self.assertEqual(plain_amount(" 25.000 "), "25000")
        self.assertEqual(plain_amount("1.50"), "1.50")


if __name__ == "__main__":
    unittest.main()
