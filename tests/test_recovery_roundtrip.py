"""Genera el contrato de prueba que también consume ArcaDyS en tests/fixtures."""
import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from mostrador.checkout import save_sale
from mostrador.credit_checkout import CreditCheckout
from mostrador.drafts import DraftStore
from mostrador.fiados import Account
from mostrador.recovery import export_file, export_plan
from mostrador.recovery_log import archive, remember_person


def uid(number):
    return f"00000000-0000-4000-8000-{number:012d}"


def hour(minute):
    return f"2026-10-10T10:{minute:02d}:00-03:00"


def plans(directory):
    result = []
    for station in (1, 2):
        drafts = DraftStore(directory / f"{station}.db")
        actor = dict(station_id=uid(station), operator_id=uid(3))
        with closing(drafts.connect()) as db, db:
            def sale(key, minute, seq, credit=False):
                payment = (dict(method="on_account", amount="700.00") if credit else
                           dict(method="cash", amount="700.00", tendered="700.00", change="0.00"))
                snapshot = dict(catalog_revision="r", payments=[payment], lines=[
                    dict(product=None, description="Ejemplo", category_name="Varios", amount="700.00")])
                if credit:
                    snapshot.update(offline=True, customer_id=1)
                return (uid(key), 1, uid(station), uid(3), uid(4), uid(5), "2026-10-10", hour(minute),
                        seq, "700.00", "0.00" if credit else "700.00", "0.00", json.dumps(snapshot))

            if station == 1:
                customer = Account(1, "Ana Prueba", "", "1199999999", 700, uid(6))
                creation = dict(actor, operation_id=uid(6), occurred_at=hour(1), offline=True,
                                name=customer.name, phone=customer.phone, alias="")
                archive(db, "create_customer", creation, hour(2), 1)
                CreditCheckout(drafts).stage_sale("prueba", db, sale(7, 10, 1, True), None, customer)
                payment = dict(actor, operation_id=uid(8), occurred_at=hour(11), shift_id=uid(4), customer_id=1,
                               amount="200.00", payments=[dict(method="cash", amount="200.00",
                                                               tendered="200.00", change="0.00")])
                remember_person(db, "prueba", payment, customer)
                db.execute("""INSERT INTO credit_operation(operation_id, kind, origin, command, received_at)
                              VALUES (?, 'credit_payment', 'prueba', ?, ?)""", (uid(8), json.dumps(payment), hour(12)))
                save_sale(db, sale(9, 13, 2))
                db.execute("INSERT INTO sale_outbox(operation_id, state) VALUES (?, 'review')", (uid(9),))
                movement = dict(actor, operation_id=uid(10), occurred_at=hour(14), shift_id=uid(4),
                                kind="deposit", amount="100.00", reason="Fondo adicional")
                archive(db, "cash_movement", movement, hour(15))
                expense = dict(actor, operation_id=uid(11), occurred_at=hour(16), shift_id=uid(4),
                               supplier_id=None, amount="50.00", expense_type="black", payment_method="cash",
                               receipt_number="", description="Gasto de prueba")
                db.execute("""INSERT INTO supplier_outbox(id,kind,command) VALUES (?, 'supplier_payment', ?)""",
                           (uid(11), json.dumps(expense)))
            else:
                save_sale(db, sale(12, 5, 1))
                db.execute("INSERT INTO sale_outbox(operation_id) VALUES (?)", (uid(12),))
        result.append(export_plan(drafts, hour(0)))
    return result


class RoundTrip(unittest.TestCase):
    def test_both_stations_match_arca_fixture(self):
        path = Path(__file__).with_name("fixtures") / "mostral-recovery.json"
        with TemporaryDirectory() as temp:
            self.assertEqual(plans(Path(temp)), json.loads(path.read_text("utf8")))

    def test_export_file_never_changes_sqlite_or_overwrites_a_plan(self):
        with TemporaryDirectory() as temp:
            directory = Path(temp)
            expected = plans(directory)[0]
            source, output = directory / "1.db", directory / "plan.json"
            before = source.read_bytes()
            export_file(source, hour(0), output)
            self.assertEqual(json.loads(output.read_text("utf8")), expected)
            with self.assertRaises(FileExistsError):
                export_file(source, hour(0), output)
            self.assertEqual(source.read_bytes(), before)

    def test_missing_count_and_pending_operations_are_not_lost(self):
        with TemporaryDirectory() as temp:
            drafts = DraftStore(Path(temp) / "local.db")
            with closing(drafts.connect()) as db, db:
                db.execute("INSERT INTO cash_pause VALUES (?, ?, ?)", (uid(1), uid(4), uid(5)))
                for key, kind in [(6, "credit_payment"), (7, "sale_correction"), (8, "cash_movement")]:
                    cmd = json.dumps(dict(operation_id=uid(key), occurred_at=hour(key), shift_id=uid(4)))
                    if kind == "credit_payment":
                        db.execute("""INSERT INTO credit_operation(operation_id, kind, origin, command)
                                      VALUES (?, ?, 'prueba', ?)""", (uid(key), kind, cmd))
                    elif kind == "cash_movement":
                        db.execute("INSERT INTO cash_operation VALUES (?, 'prueba', ?, ?)", (uid(1), kind, cmd))
                    else:
                        db.execute("INSERT INTO sale_correction_pending VALUES (?, 'prueba', ?, NULL)", (uid(1), cmd))
            plan = export_plan(drafts, hour(20))
            self.assertEqual([x["kind"] for x in plan["operations"]],
                             ["credit_payment", "sale_correction", "cash_movement"])
            self.assertIn("conteo", plan["decisions"][0]["reason"])
