import gzip
import json
import sqlite3
import ssl
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import uuid4

from mostrador.arca import ArcaClient, ArcaError, ArcaProblem, CashShift, LoginSession, OfflineCash, SessionInfo
from mostrador.arca_panel import ArcaPanel
from mostrador.cart import CartError
from mostrador.cash import CashStore
from mostrador.cash_panel import CashWindow
from mostrador.checkout import CheckoutStore
from mostrador.credit_checkout import CreditCheckout
from mostrador.drafts import DraftCart, DraftStore, RecoveryRequired, marker
from mostrador.operations_backup import BackupWorker, remember_session, snapshot
from mostrador.operations_restore import open_operations, replace_operations
from mostrador.sale_sync import SaleOutbox, sync_next
from mostrador.station_notices import queue_text, queues, session_notices
from test_checkout import CONTEXT


class Continuity(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "operativa.sqlite3"
        self.store = DraftStore(self.path)
        self.now = datetime.now(timezone.utc)
        self.station = str(CONTEXT.station_id)
        grant = OfflineCash(uuid4(), self.now - timedelta(hours=3.5), self.now + timedelta(minutes=30))
        shift = CashShift(CONTEXT.shift_id, self.now, CONTEXT.business_date)
        self.info = SessionInfo(CONTEXT.station_id, CONTEXT.operator_id, frozenset({"sell"}),
                                self.now + timedelta(hours=8), CONTEXT.cash_register_id, shift, grant,
                                self.now + timedelta(days=14), self.now, 0)
        self.session = LoginSession("ana", self.info, "simulado")
        self.client = Mock(station=SimpleNamespace(origin="https://prueba.test"))
        self.client.request.side_effect = self.reply
        remember_session(self.store, self.session)

    def reply(self, method, path, status, **options):
        if method == "GET":
            return dict(station_id=self.station)
        return dict(sha256=sha256(options["body"]).hexdigest(), received_at=self.now.isoformat())

    def sell(self):
        cart = DraftCart(self.store)
        if cart.order is None:
            cart.add_open(1, "Prueba", "100", "Pan")
        return CheckoutStore(self.store).confirm(cart.order, CONTEXT, Decimal(100), "rev", displayed_attempts=[])

    def test_snapshot_recovery_behind_central_and_lookup_before_resend(self):
        first = self.sell()
        source = self.path.with_suffix(".mostral")
        source.write_bytes(snapshot(self.store, self.station))
        self.sell()
        archive = replace_operations(self.path, source, self.station)
        self.assertTrue((archive / self.path.name).exists())
        self.store = DraftStore(self.path)
        self.assertEqual(CashStore(self.store).progress(CONTEXT.station_id, CONTEXT.shift_id).last_sale_seq, 2)
        with self.assertRaisesRegex(CartError, "numeración"):
            self.sell()
        remember_session(self.store, replace(self.session, info=replace(self.info, last_sale_seq=8)))
        self.sell()
        self.assertEqual(CashStore(self.store).progress(CONTEXT.station_id, CONTEXT.shift_id).last_sale_seq, 9)
        self.client.request.side_effect = ArcaError(ArcaProblem.CONNECTION)
        sync_next(SaleOutbox(self.store), self.client, self.session)
        self.assertEqual(self.client.request.call_args.args[0], "GET")
        self.assertIn(first.operation_id, self.client.request.call_args.args[1])

    def test_no_silent_recreation_and_restart_without_maximum(self):
        self.path.unlink()
        with self.assertRaises(RecoveryRequired):
            DraftStore(self.path)
        self.assertFalse(self.path.exists())
        self.path.write_bytes(b"base rota")
        with patch("mostrador.operations_restore.messagebox.askyesnocancel", return_value=None):
            self.assertIsNone(open_operations(None, self.path))
        archive = replace_operations(self.path, None, self.station)
        self.assertEqual((archive / self.path.name).read_bytes(), b"base rota")
        self.store = DraftStore(self.path)
        remember_session(self.store, replace(self.session, info=replace(self.info, last_sale_seq=None)))
        with self.assertRaisesRegex(CartError, "numeración"):
            self.sell()
        remember_session(self.store, replace(self.session, info=replace(self.info, last_sale_seq=41)))
        self.sell()
        self.assertEqual(CashStore(self.store).progress(CONTEXT.station_id, CONTEXT.shift_id).last_sale_seq, 42)

    def test_restore_previous_version_before_recovery_history(self):
        sale = self.sell()
        self.restore_legacy(12)
        with closing(DraftStore(self.path).connect()) as db:
            self.assertEqual(db.execute("SELECT operation_id FROM local_sale").fetchone(), (sale.operation_id,))
            self.assertEqual(db.execute("SELECT count(*) FROM recovery_command").fetchone(), (0,))

    def test_restore_version_13_preserves_pending_manual_payment(self):
        cart = DraftCart(self.store)
        cart.add_open(1, "Prueba", "300", "Compra")
        checkout = CheckoutStore(self.store)
        checkout.start_attempt(cart.order, CONTEXT, "mercado_pago", Decimal("300"))
        original = checkout.attempts(cart.order.id)
        self.restore_legacy(13)
        checkout = CheckoutStore(DraftStore(self.path))
        self.assertEqual(checkout.attempts(cart.order.id), original)
        checkout.resolve_attempt(cart.order, CONTEXT, original[0].id, "123")
        self.assertEqual(checkout.attempts(cart.order.id)[0].reference, "123")

    def restore_legacy(self, version):
        source = self.path.with_suffix(".mostral")
        header, compressed = snapshot(self.store, self.station).split(b"\n", 1)
        raw = self.path.with_suffix(".old")
        raw.write_bytes(gzip.decompress(compressed))
        with closing(sqlite3.connect(raw)) as db, db:
            db.execute("DROP TABLE qr_attempt")
            if version == 12:
                db.execute("DROP TABLE recovery_command")
                db.execute("DROP TABLE recovery_person")
                db.execute("DROP TABLE recovery_shift")
                db.execute("ALTER TABLE credit_account DROP COLUMN creation_id")
            db.execute(f"PRAGMA user_version={version}")
        compressed = gzip.compress(raw.read_bytes())
        header = dict(json.loads(header), version=version, gzip_sha256=sha256(compressed).hexdigest())
        source.write_bytes(json.dumps(header).encode() + b"\n" + compressed)
        replace_operations(self.path, source, self.station)

    def test_wrong_station_bad_schema_or_hash_leaves_file_intact(self):
        self.sell()
        before = self.path.read_bytes()
        source = self.path.with_suffix(".mostral")
        data = snapshot(self.store, self.station)
        source.write_bytes(data)
        with self.assertRaises(ValueError):
            replace_operations(self.path, source, str(uuid4()))
        source.write_bytes(data[:-1])
        with self.assertRaises(ValueError):
            replace_operations(self.path, source, self.station)
        raw = self.path.with_suffix(".invalid")
        header, compressed = data.split(b"\n", 1)
        raw.write_bytes(gzip.decompress(compressed))
        with closing(sqlite3.connect(raw)) as db, db:
            db.execute("DROP TABLE operator_name")
        compressed = gzip.compress(raw.read_bytes())
        header = dict(json.loads(header), gzip_sha256=sha256(compressed).hexdigest())
        source.write_bytes(json.dumps(header).encode() + b"\n" + compressed)
        with self.assertRaises(ValueError):
            replace_operations(self.path, source, self.station)
        self.assertEqual(self.path.read_bytes(), before)

    def test_backup_interval_dirty_and_final_copy(self):
        worker = BackupWorker(self.store)
        worker.backup(self.client)
        self.assertEqual(self.client.request.call_count, 2)
        worker.backup(self.client)
        self.sell()
        worker.backup(self.client)
        self.assertEqual(self.client.request.call_count, 2)
        worker.saved_at -= 301
        worker.backup(self.client)
        self.assertEqual(self.client.request.call_count, 4)
        self.sell()
        worker.tick(self.client, closing_app=True)
        worker.thread.join(5)
        self.assertEqual(self.client.request.call_count, 6)
        self.assertIn("Última copia", worker.status()[0])

    def test_legacy_and_missing_marker(self):
        marker(self.path).unlink()
        with closing(self.store.connect()) as db, db:
            db.execute("PRAGMA user_version=11")
            db.execute("DROP TABLE recovery")
        self.store = DraftStore(self.path)
        self.assertTrue(marker(self.path).exists())
        self.client.request.side_effect = ArcaError(ArcaProblem.ROUTE, status=404)
        worker = BackupWorker(self.store)
        worker.tick(self.client)
        worker.thread.join(5)
        self.assertIn("Actualizá", worker.status()[0])
        worker.dirty_since -= 1801
        self.assertTrue(worker.status()[1])
        self.sell()

    def test_offline_credit_reserves_its_sequence_in_the_snapshot(self):
        cart = DraftCart(self.store)
        cart.add_open(1, "Prueba", "100", "Pan")
        context = replace(CONTEXT, offline=True, offline_cash=self.info.offline_cash)
        credit = CreditCheckout(self.store)
        CheckoutStore(self.store).confirm(cart.order, context, Decimal(0), "rev", displayed_attempts=[],
            credit=(7, Decimal(100)), stage=lambda db, row, key: credit.stage_sale("prueba", db, row, key))
        header = json.loads(snapshot(self.store, self.station).split(b"\n", 1)[0])
        self.assertEqual(header["sequences"], {str(CONTEXT.shift_id): 1})
        self.assertEqual(queues(self.store)[0][1:], ("ana", 1, 0))
        self.sell()
        self.assertEqual(CashStore(self.store).progress(self.station, CONTEXT.shift_id).last_sale_seq, 2)

    def test_real_transport_502_html_and_certificate(self):
        client = ArcaClient(SimpleNamespace(origin="https://prueba.test", token="simulado"), self.path.parent / "ca")
        with (patch("mostrador.arca.ssl.create_default_context") as tls,
              patch("mostrador.arca.http.client.HTTPSConnection") as connect,
              patch("mostrador.arca.Timer")):
            connection = connect.return_value
            response = connection.getresponse.return_value.__enter__.return_value
            response.status = 502
            response.read.return_value = b"<html>Bad gateway</html>"
            with self.assertRaises(ArcaError) as failure:
                client.refresh(self.session)
            self.assertEqual(failure.exception.problem, ArcaProblem.SESSION_DOWN)
            self.assertIs(connect.call_args.kwargs["context"], tls.return_value)
            connection.connect.side_effect = ssl.SSLCertVerificationError("prueba")
            with self.assertRaises(ArcaError) as failure:
                client.refresh(self.session)
            self.assertEqual(failure.exception.problem, ArcaProblem.CERTIFICATE)
            self.assertTrue(failure.exception.unsent)
            self.assertEqual(connection.request.call_count, 1)

    def test_alerts_and_logout_include_original_operator(self):
        messages, strong = session_notices(self.info, self.now, 120)
        self.assertFalse(strong)
        self.assertIn("Por vencer", " ".join(messages))
        self.assertIn("Renová", " ".join(messages))
        self.assertIn("adelantado", " ".join(messages))
        self.assertTrue(session_notices(self.info, self.now, -121)[1])
        self.assertNotIn("reloj", " ".join(session_notices(self.info, self.now, 60)[0]))
        self.sell()
        self.sell()
        with closing(self.store.connect()) as db, db:
            db.execute("UPDATE sale_outbox SET state='review' WHERE rowid=1")
        self.assertIn("Ingresá con ana", queue_text(queues(self.store)))
        panel = SimpleNamespace(session=self.session, outbox=SaleOutbox(self.store), job=None,
                                dialog=None, logout_pending=False)
        with patch("mostrador.arca_panel.messagebox.askyesno", return_value=False) as confirm:
            ArcaPanel.logout(panel)
            self.assertIn("1 pendiente · 1 para revisar", confirm.call_args.args[1])
        self.assertFalse(panel.logout_pending)

    def test_prepare_before_and_after_possible_send(self):
        store = CashStore(self.store)
        shift = str(CONTEXT.shift_id)
        window = Mock()
        window._run.side_effect = lambda task, _: task(self.client, self.session, store, SaleOutbox(self.store))
        self.client.refresh.side_effect = ArcaError(ArcaProblem.TIMEOUT)
        with self.assertRaises(ArcaError):
            CashWindow._submit(window, "cash_checkpoint", shift_id=shift)
        store.check_unpaused(self.station, shift)
        self.client.refresh.side_effect = None
        self.client.refresh.return_value = self.session
        self.client.request.side_effect = ArcaError(ArcaProblem.CONNECTION, unsent=True)
        with self.assertRaises(ArcaError):
            CashWindow._submit(window, "cash_checkpoint", shift_id=shift)
        store.check_unpaused(self.station, shift)
        self.assertIsNone(store.pending(self.station))
        self.client.request.side_effect = ArcaError(ArcaProblem.TIMEOUT)
        with self.assertRaises(ArcaError):
            CashWindow._submit(window, "cash_checkpoint", shift_id=shift)
        self.assertIsNotNone(store.pending(self.station))
        with self.assertRaisesRegex(CartError, "pausado"):
            store.check_unpaused(self.station, shift)

    def test_only_session_outages_and_current_grant_enable_offline(self):
        panel = SimpleNamespace(session=self.session, logout_pending=False, cash_store=CashStore(self.store))
        for status in (500, 502, 503, 504, 501, 403, None):
            problem = ArcaProblem.CERTIFICATE if status is None else (
                ArcaProblem.FORBIDDEN if status == 403 else ArcaProblem.SERVICE)
            self.client.request.side_effect = ArcaError(problem, status=status)
            with self.assertRaises(ArcaError) as failure:
                ArcaClient.refresh(self.client, self.session)
            ArcaPanel.connection_lost(panel, failure.exception.problem)
            if status in (500, 502, 503, 504):
                self.assertTrue(ArcaPanel.sale_context(panel).offline)
            else:
                with self.assertRaises(CartError):
                    ArcaPanel.sale_context(panel)
        ArcaPanel.connection_lost(panel, ArcaProblem.SESSION_DOWN)
        self.assertFalse(panel.offline)  # TLS sigue bloqueando hasta verificar la sesión.
        panel.tls_failed = False
        ArcaPanel.connection_lost(panel, ArcaProblem.SESSION_DOWN)
        panel.session = replace(self.session, info=replace(self.info, offline_cash=None))
        with self.assertRaises(CartError):
            ArcaPanel.sale_context(panel)
