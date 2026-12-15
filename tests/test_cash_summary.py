import unittest

from mostrador.cash import shift_summary

FIELDS = ("sales_net voids returns cash_refunds mp_refunds debt_reductions cash_sales electronic_sales new_debt "
          "debt_collections cash_collections electronic_collections deposits withdrawals supplier_withdrawals "
          "late_sales late_cash").split()


def totals(**values):
    return {key: values.get(key, "0.00") for key in FIELDS}


def report(shift=None, operators=(), pending_late_sales=0, **values):
    return {"shift": {"shift_id": "s", "status": "open", "opening_cash": "1000.00", "expected_cash": "2900.00",
                      "counted_cash": None, "difference": None, **(shift or {})},
            "totals": totals(**values), "stations": [], "operators": list(operators),
            "pending_late_sales": pending_late_sales}


class ShiftSummaryTests(unittest.TestCase):
    def test_without_report_or_totals(self):
        self.assertEqual(shift_summary(None), [])
        self.assertEqual(shift_summary({"shift": {"shift_id": "s"}}), [])

    def test_quiet_shift_shows_sales_and_cash(self):
        self.assertEqual(shift_summary(report()), [
            "Ventas netas $0",
            "Fondo inicial $1.000 · Efectivo esperado $2.900",
        ])

    def test_full_shift(self):
        lines = shift_summary(report(
            sales_net="2250.00", cash_sales="1500.00", electronic_sales="300.00", new_debt="500.00",
            returns="50.00", cash_refunds="50.00", debt_collections="450.00", cash_collections="450.00",
            deposits="100.00", withdrawals="200.00", supplier_withdrawals="150.00",
            late_sales="80.00", late_cash="80.00", pending_late_sales=1,
            shift={"status": "closed", "counted_cash": "2895.00", "difference": "-5.00"},
        ))
        self.assertEqual(lines, [
            "Ventas netas $2.250 (efectivo $1.500 · electrónico $300 · fiado $500)",
            "Anulaciones y devoluciones $50 (reintegro en efectivo $50)",
            "Cobros de fiado $450 (efectivo $450)",
            "Ingresos de caja $100",
            "Retiros de caja $200 (pagos a proveedores $150)",
            "Ventas cargadas fuera de hora $80 (efectivo $80)",
            "Ventas fuera de hora sin resolver: 1",
            "Fondo inicial $1.000 · Efectivo esperado $2.900",
            "Contado $2.895 · Diferencia -$5",
        ])

    def test_stations_breakdown_when_several(self):
        data = report(sales_net="15.00")
        data["stations"] = [{"station_id": "1", "name": "Caja 1", "totals": totals(sales_net="10.00", cash_sales="10.00")},
                            {"station_id": "2", "name": "Caja 2", "totals": totals(sales_net="5.00")}]
        self.assertEqual(shift_summary(data, cash=False), [
            "Ventas netas $15",
            "Puesto Caja 1: ventas $10 (efectivo $10)",
            "Puesto Caja 2: ventas $5",
        ])

    def test_operators_only_when_several_and_without_cash_lines(self):
        operators = [{"operator_id": "a", "username": "cristi", "totals": totals(sales_net="10.00", cash_sales="10.00")},
                     {"operator_id": "b", "username": "kirchner", "totals": totals(sales_net="5.00")}]
        self.assertEqual(shift_summary(report(operators=operators[:1]), cash=False), ["Ventas netas $0"])
        self.assertEqual(shift_summary(report(operators=operators), cash=False), [
            "Ventas netas $0",
            "Operador cristi: ventas $10 (efectivo $10)",
            "Operador kirchner: ventas $5",
        ])


if __name__ == "__main__":
    unittest.main()
