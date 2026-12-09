import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock
from uuid import uuid4

from mostrador import recovery
from mostrador.arca import ArcaError, ArcaProblem
from mostrador.checkout import save_sale
from mostrador.drafts import DraftStore

CUTOFF = "2026-12-09T03:00:00+00:00"
STATION, OPERATOR, SHIFT, REGISTER = (str(uuid4()) for _ in range(4))


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.drafts = DraftStore(Path(temporary.name) / "operativa.sqlite3")
        self.sequence = 0

    def sale(self, occurred_at, state, received_at=None):
        self.sequence += 1
        operation_id = str(uuid4())
        command = {"operation_id": operation_id, "shift_id": SHIFT, "occurred_at": occurred_at}
        row = (operation_id, 1, STATION, OPERATOR, SHIFT, REGISTER, "2026-12-09", occurred_at, self.sequence,
               "700.00", "700.00", "0.00", json.dumps({"catalog_revision": "r", "lines": [], "payments": []}))
        with closing(self.drafts.connect()) as db, db:
            save_sale(db, row)
            db.execute("INSERT INTO sale_outbox (operation_id, state, attempts, command, received_at) "
                       "VALUES (?, ?, 1, ?, ?)", (operation_id, state, json.dumps(command), received_at))
        return operation_id

    def payment(self, occurred_at, received_at):
        operation_id = str(uuid4())
        command = {"operation_id": operation_id, "shift_id": SHIFT, "occurred_at": occurred_at, "customer_id": 7}
        with closing(self.drafts.connect()) as db, db:
            db.execute("INSERT INTO credit_operation (operation_id, kind, origin, command, received_at) "
                       "VALUES (?, 'credit_payment', 'https://arca', ?, ?)",
                       (operation_id, json.dumps(command), received_at))
        return operation_id

    def test_plan_lists_only_operations_confirmed_after_the_backup_in_order(self):
        self.sale("2026-12-09T02:00:00+00:00", "confirmed", "2026-12-09T02:00:01.000000+00:00")
        late = self.sale("2026-12-09T03:10:00+00:00", "confirmed", "2026-12-09T03:10:01.000000+00:00")
        self.sale("2026-12-09T03:20:00+00:00", "pending")
        paid = self.payment("2026-12-09T03:05:00+00:00", "2026-12-09T03:05:01.000000+00:00")
        plan = recovery.build_plan(self.drafts, CUTOFF)
        self.assertEqual([op.operation_id for op in plan.operations], [paid, late])
        self.assertEqual(plan.pending_sales, 1)
        self.assertEqual(plan.shifts[SHIFT][0], REGISTER)

    def test_export_adds_pending_sales_and_shift_hours_for_the_arca_import(self):
        first = self.sale("2026-12-09T02:00:00+00:00", "confirmed", "2026-12-09T02:00:01.000000+00:00")
        late = self.sale("2026-12-09T03:10:00+00:00", "confirmed", "2026-12-09T03:10:01.000000+00:00")
        pending = self.sale("2026-12-09T03:20:00+00:00", "pending")
        with closing(self.drafts.connect()) as db, db:  # Nunca reclamada: sin comando guardado.
            db.execute("UPDATE sale_outbox SET command = NULL, attempts = 0 WHERE operation_id = ?", (pending,))
        exported = json.loads(json.dumps(recovery.export_plan(self.drafts, CUTOFF)))
        self.assertEqual(exported["format"], "mostral-recovery/1")
        self.assertEqual([op["operation_id"] for op in exported["operations"]], [late, pending])
        self.assertNotIn(first, [op["operation_id"] for op in exported["operations"]])
        wired = exported["operations"][1]["command"]
        self.assertEqual((wired["station_sale_seq"], wired["total"], wired["catalog_revision"]), (3, "700.00", "r"))
        self.assertEqual(exported["shifts"][SHIFT], {"cash_register_id": REGISTER, "business_date": "2026-12-09",
                                                     "opened_at": "2026-12-09T02:00:00.000000+00:00"})
        self.assertEqual(recovery.export_plan(self.drafts, CUTOFF, include_pending=False)["operations"][-1]
                         ["operation_id"], late)

    def test_export_includes_sale_that_confirms_between_its_queries(self):
        pending = self.sale("2026-12-09T03:20:00+00:00", "pending")
        connect = self.drafts.connect
        with closing(connect()) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode=WAL").fetchone(), ("wal",))
        with closing(connect()) as writer, writer:
            switched = False

            def observe(reader):
                def transition(sql):
                    nonlocal switched
                    if not switched and "state = 'pending'" in sql:
                        switched = True
                        writer.execute("UPDATE sale_outbox SET state = 'confirmed', received_at = ? WHERE operation_id = ?",
                                       ("2026-12-09T03:20:01.000000+00:00", pending))
                        writer.commit()
                reader.set_trace_callback(transition)
                return reader

            self.drafts.connect = lambda: observe(connect())
            exported = recovery.export_plan(self.drafts, CUTOFF)
        self.assertTrue(switched)
        self.assertEqual([op["operation_id"] for op in exported["operations"]], [pending])

    def test_cutoff_requires_a_timezone(self):
        with self.assertRaises(ValueError):
            recovery.normalize_cutoff("2026-12-09T03:00:00")

    def test_replay_checks_before_sending_and_never_repeats(self):
        sale = self.sale("2026-12-09T03:10:00+00:00", "confirmed", "2026-12-09T03:10:01.000000+00:00")
        plan = recovery.build_plan(self.drafts, CUTOFF)
        transport = Mock()
        transport.request.side_effect = [
            ArcaError(ArcaProblem.RESPONSE, status=404, code="not_found"),
            {"operation_type": "sale", "operation_id": sale, "resource_id": sale,
             "received_at": "2026-12-09T04:00:00Z"},
        ]
        self.assertEqual(recovery.replay(transport, "token", plan), {"present": 0, "restored": 1})
        self.assertEqual([call.args[:2] for call in transport.request.call_args_list],
                         [("GET", f"/api/mostral/pos/v1/operations/{sale}"), ("POST", "/api/mostral/pos/v1/sales")])


if __name__ == "__main__":
    unittest.main()
