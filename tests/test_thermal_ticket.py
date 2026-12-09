import json
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from mostrador.checkout import save_sale
from mostrador.drafts import DraftStore
from mostrador.sale_history import HistoryStore
from mostrador.thermal_ticket import (
    CONFIG_NAME, FilePrinter, PaperOut, TicketConfig, TicketError, TicketPrinter, encode, escpos, load_config,
    preview, ticket_lines,
)
from mostrador.windows_ticket import JOB_DONE, JOB_PAPER_OUT, PAPER_OUT, WindowsRawPrinter

STATION, OPERATOR, SHIFT, REGISTER = (str(uuid4()) for _ in range(4))
LINES = [
    {"product": {"id": 12}, "description": "Chocolate semiamargo suelto de almendras tostadas", "category_name": "",
     "amount": "1500.75", "reference_price": "1000.50", "net_grams": 150, "price_base": "100 gr", "quantity": 1},
    {"product": {"id": 30}, "description": "Turrón de maní «Añejo»", "category_name": "", "amount": "2400.00",
     "reference_price": "1200.00", "net_grams": None, "price_base": None, "quantity": 2},
    {"product": None, "description": "", "category_name": "Cotillón", "amount": "99.25"},
]
PAYMENTS = [{"method": "cash", "amount": "4000.00", "tendered": "5000.00", "change": "1000.00"}]


class Session:
    station_id, operator_id, permissions = STATION, OPERATOR, frozenset({"sell"})


class TicketTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.folder = Path(temporary.name)
        self.drafts = DraftStore(self.folder / "operativa.sqlite3")
        self.operation_id = str(uuid4())
        snapshot = {"catalog_revision": "r", "lines": LINES, "payments": PAYMENTS}
        row = (self.operation_id, 1, STATION, OPERATOR, SHIFT, REGISTER, "2026-12-09", "2026-12-09T13:05:00+00:00",
               1, "4000.00", "4000.00", "0.00", json.dumps(snapshot))
        with closing(self.drafts.connect()) as db, db:
            save_sale(db, row)
            db.execute("INSERT INTO sale_outbox (operation_id, state) VALUES (?, 'confirmed')", (self.operation_id,))
        self.sale = HistoryStore(self.drafts).snapshot(Session, self.operation_id)
        self.config = TicketConfig(f"archivo:{self.folder / 'virtual'}", 32)

    def sales_state(self):
        with closing(self.drafts.connect()) as db:
            return [db.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
                    for table in ("local_sale", "sale_outbox")]

    def jobs(self):
        return sorted((self.folder / "virtual").glob("*.bin")) if (self.folder / "virtual").exists() else []

    def test_ticket_shows_weight_units_amounts_accents_and_total_within_width(self):
        for width in (32, 42, 48):
            lines = [text for _style, text in ticket_lines(self.sale, width)]
            self.assertTrue(all(len(text) <= width for text in lines), width)
        text = preview(self.sale, self.config)
        for expected in ("No válido como factura", "Chocolate semiamargo suelto de", "150 g x $1.000,50/100 g",
                         "$1.500,75", "Turrón de maní «Añejo»", "2 u. x $1.200,00", "$2.400,00", "Cotillón",
                         "$99,25", "Efectivo", "Vuelto", "$1.000,00", self.operation_id[:24]):
            self.assertIn(expected, text)
        self.assertRegex(text, r"TOTAL +\$4\.000,00")
        self.assertIn("Fecha 09/12/2026", text)
        self.assertNotIn("REIMPRESIÓN", text)
        self.assertIn("REIMPRESIÓN 2", preview(self.sale, self.config, copy_number=3))

    def test_escpos_uses_the_codepage_for_accents_and_degrades_unknown_characters(self):
        data = escpos(self.sale, self.config)
        self.assertTrue(data.startswith(b"\x1b@\x1bt\x13"))
        self.assertIn("Turrón de maní".encode("cp858"), data)
        self.assertIn(b"\x1bE\x01TOTAL", data)
        self.assertTrue(data.endswith(b"\x1dV\x42\x00"))
        self.assertFalse(escpos(self.sale, TicketConfig("x", 32, cut=False)).endswith(b"\x1dV\x42\x00"))
        self.assertEqual(encode("Łódź ñ", "cp437"), b"?\xa2dz \xa4")  # ó y ñ existen; ź pierde el acento.
        self.assertEqual(encode("✓", "cp850"), b"?")

    def test_configuration_is_optional_and_validated(self):
        path = self.folder / CONFIG_NAME
        self.assertIsNone(load_config(path))
        path.write_text(json.dumps({"activo": False, "impresora": "POS-58"}), encoding="utf-8")
        self.assertIsNone(load_config(path))
        path.write_text(json.dumps({"activo": True, "impresora": "POS-80", "ancho": 48, "codigo": "cp850"}),
                        encoding="utf-8")
        self.assertEqual(load_config(path), TicketConfig("POS-80", 48, "cp850", True))
        for broken in ('{"activo": true, "impresora": "POS", "ancho": 40}', '{"activo": true}', "{"):
            path.write_text(broken, encoding="utf-8")
            with self.assertRaises(TicketError):
                load_config(path)

    def test_print_only_on_request_with_paper_out_retry_and_reprint_without_touching_the_sale(self):
        before = self.sales_state()
        printer = TicketPrinter(self.drafts, self.config)
        self.assertEqual(self.jobs(), [])  # Nada sale sin pedirlo, ni siquiera con la vista previa.
        self.assertNotIn("REIMPRESIÓN", printer.preview(self.sale))
        (self.folder / "virtual").mkdir()
        (self.folder / "virtual" / "SIN-PAPEL").touch()
        with self.assertRaises(PaperOut):
            printer.print(self.sale)
        self.assertEqual((self.jobs(), printer.copies(self.operation_id)), ([], 0))
        with closing(self.drafts.connect()) as db:
            self.assertIn("papel", db.execute("SELECT last_error FROM ticket_print").fetchone()[0])
        (self.folder / "virtual" / "SIN-PAPEL").unlink()
        self.assertEqual(printer.print(self.sale), 1)
        self.assertEqual(len(self.jobs()), 1)
        self.assertIn("REIMPRESIÓN 1", printer.preview(self.sale))
        self.assertEqual(printer.print(self.sale), 2)
        jobs = self.jobs()
        self.assertEqual(len(jobs), 2)
        self.assertNotIn("REIMPRESIÓN".encode("cp858"), jobs[0].read_bytes())
        self.assertIn("REIMPRESIÓN 1".encode("cp858"), jobs[1].read_bytes())
        with closing(self.drafts.connect()) as db:
            self.assertEqual(db.execute("SELECT copies, last_error FROM ticket_print").fetchone(), (2, None))
        self.assertEqual(self.sales_state(), before)

    def test_unwritable_virtual_printer_reports_an_error(self):
        (self.folder / "virtual").write_text("no es una carpeta", encoding="utf-8")
        with self.assertRaises(TicketError):
            TicketPrinter(self.drafts, self.config).print(self.sale)
        self.assertEqual(TicketPrinter(self.drafts, self.config).copies(self.operation_id), 0)


class FakeSpool:
    def __init__(self, status=0, attributes=0, job_states=(JOB_DONE,)):
        self.status, self.attributes, self.job_states = status, attributes, list(job_states)
        self.written, self.cancelled, self.closed = [], [], 0

    def open(self, name):
        return name

    def close(self, handle):
        self.closed += 1

    def printer_state(self, handle):
        return self.status, self.attributes

    def write_raw(self, handle, document, data):
        self.written.append((document, data))
        return 7

    def job_status(self, handle, job):
        return self.job_states.pop(0) if len(self.job_states) > 1 else self.job_states[0]

    def cancel(self, handle, job):
        self.cancelled.append(job)


class WindowsQueueTests(unittest.TestCase):
    def printer(self, spool, ticks=None):
        ticks = iter(ticks or range(100))
        return WindowsRawPrinter("POS-58", spool=spool, clock=lambda: next(ticks), pause=lambda _seconds: None)

    def test_paper_out_before_sending_writes_nothing(self):
        spool = FakeSpool(status=PAPER_OUT)
        with self.assertRaises(PaperOut):
            self.printer(spool).send("Ticket", b"datos")
        self.assertEqual((spool.written, spool.closed), ([], 1))

    def test_offline_queue_is_reported(self):
        spool = FakeSpool(attributes=0x400)
        with self.assertRaises(TicketError):
            self.printer(spool).send("Ticket", b"datos")
        self.assertEqual(spool.written, [])

    def test_job_that_runs_out_of_paper_is_cancelled_so_a_retry_does_not_duplicate(self):
        spool = FakeSpool(job_states=(0, JOB_PAPER_OUT))
        with self.assertRaises(PaperOut):
            self.printer(spool).send("Ticket", b"datos")
        self.assertEqual((len(spool.written), spool.cancelled, spool.closed), (1, [7], 1))

    def test_stuck_job_is_cancelled_after_waiting(self):
        spool = FakeSpool(job_states=(0,))
        with self.assertRaises(TicketError):
            self.printer(spool, ticks=[0, 1, 20]).send("Ticket", b"datos")
        self.assertEqual(spool.cancelled, [7])

    def test_completed_or_released_job_succeeds(self):
        for states in ((0, JOB_DONE), (None,)):
            spool = FakeSpool(job_states=states)
            self.assertEqual(self.printer(spool).send("Ticket", b"datos"), 7)
            self.assertEqual((spool.cancelled, spool.closed), ([], 1))


if __name__ == "__main__":
    unittest.main()
