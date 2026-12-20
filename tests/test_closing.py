import json
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

from mostrador.cart import CartError
from mostrador.cash import cash_equation, cash_terms, closing_lines, difference_label
from mostrador.thermal_ticket import CONFIG_NAME, FEED_AND_CUT, print_closing
from test_cash_summary import report


def sample():
    data = report(shift={"business_date": "2026-12-20", "expected_cash": "1820.00",
                         "counted_cash": "1825.00", "difference": "5.00", "status": "closed"},
                  sales_net="1600", cash_sales="1050", late_cash="50", late_sales="50", withdrawals="300",
                  deposits="100", cash_collections="60", debt_collections="360", cash_refunds="40",
                  returns="40", new_debt="90")
    methods = dict(tickets=2, gross="1640", sales={"cash": "1050", "debit": "500", "on_account": "90"},
                   collections={"cash": "60", "transfer": "300"})
    event = dict(time="20:10", station="Frente", kind="withdrawal", supplier="Kairos",
                 amount="300", method="cash", reason="Pago a proveedor")
    data["stations"] = [dict(station_id="one", name="Frente", totals=data["totals"])]
    data["closing"] = dict(total=methods, stations={"one": methods},
                           movements=[event, event | dict(kind="supplier_payment", method="transfer")],
                           corrections=[event | dict(kind="return", supplier=None, reason="Cambio", amount="40")])
    return data


class ClosingTests(unittest.TestCase):
    def test_sum_excludes_late_cash_and_non_cash_collections(self):
        data = sample()
        self.assertEqual(sum(v for _, v in cash_terms(data)), Decimal("1820"))
        self.assertEqual(cash_equation(data),
                         "Fondo inicial $1.000 + Ventas en efectivo $1.000 + Cobros de fiado en efectivo $60 "
                         "+ Ingresos $100 − Retiros $300 − Devoluciones en efectivo $40 = Efectivo esperado $1.820")
        lines = "\n".join(closing_lines(data))
        for fragment in ("Frente · 2 tickets", "Débito $500", "Transferencia $300", "Kairos",
                         "Devolución · Cambio", "Pago sin retiro", "Sobra"):
            self.assertIn(fragment, lines)
        data["shift"]["expected_cash"] = "2000"
        with self.assertRaises(CartError):
            cash_equation(data)

    def test_signs_and_ticket(self):
        data = sample()
        colors = set()
        for value, word in (("0", "exacta"), ("-3", "Falta"), ("3", "Sobra")):
            label, color = difference_label(data["shift"] | {"difference": value})
            self.assertIn(word, label)
            colors.add(color)
        self.assertEqual(len(colors), 3)
        with TemporaryDirectory() as folder:
            path = Path(folder)
            (path / CONFIG_NAME).write_text(json.dumps(dict(activo=True, impresora="Prueba")), encoding="utf8")
            printer = Mock()
            print_closing(SimpleNamespace(path=path / "local.db"), data, printer=printer)
            printer.send.assert_called_once()
            _, sent = printer.send.call_args.args
            self.assertIn(b"Cierre de caja", sent)
            self.assertIn(b"Kairos", sent)
            self.assertIn(b"$1.820", sent)
            self.assertTrue(sent.endswith(FEED_AND_CUT))
