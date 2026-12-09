import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from mostrador.arca import ArcaError, ArcaProblem
from mostrador.catalog import Catalog
from mostrador.catalog_reporting import CATALOG_STATUS_PATH, HEARTBEAT, CatalogReporter
from mostrador.drafts import DraftStore
from mostrador.sale_sync import SaleOutbox


class CatalogReportingTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.drafts = DraftStore(root / "operativa.sqlite3")
        self.catalog = Catalog(root / "catalogo.sqlite3")
        self.outbox = SaleOutbox(self.drafts)
        self.client = Mock(station=SimpleNamespace(origin="https://arca.example"))
        self.session = SimpleNamespace(info=SimpleNamespace(station_id="puesto-prueba"), token="session")

    def test_restored_counter_and_heartbeat(self):
        reporter = CatalogReporter(self.catalog, self.outbox)
        self.client.request.side_effect = [{"report_seq": 10}, {"report_seq": 11}, {"report_seq": 12}]
        reporter.send(self.client, self.session)
        reporter.send(self.client, self.session)
        self.assertEqual(self.client.request.call_count, 2)
        first = self.client.request.call_args.kwargs["body"]
        self.assertEqual(first["report_seq"], 11)
        self.assertIsNone(first["catalog_revision"])
        self.assertIsNone(first["applied_at"])
        self.assertEqual((first["pending_labels"], first["pending_sales"]), (0, 0))

        later = datetime.fromisoformat(first["observed_at"]) + HEARTBEAT + timedelta(seconds=1)
        with patch("mostrador.catalog_reporting.datetime", wraps=datetime) as clock:
            clock.now.return_value = later
            reporter.send(self.client, self.session)
        new = self.client.request.call_args.kwargs["body"]
        self.assertEqual(new, dict(first, report_seq=12, observed_at=later.astimezone(timezone.utc).isoformat()))

    def test_response_loss_retries_persisted_observation_before_reporting_new_state(self):
        first_start = CatalogReporter(self.catalog, self.outbox)
        self.client.request.side_effect = [None, ArcaError(ArcaProblem.CONNECTION)]
        with self.assertRaises(ArcaError):
            first_start.send(self.client, self.session)
        lost = self.client.request.call_args.kwargs["body"]
        self.client.request.side_effect = [{"report_seq": 1}, {"report_seq": 1}, {"report_seq": 2}]
        restarted = CatalogReporter(self.catalog, SaleOutbox(DraftStore(self.drafts.path)))
        applied_at = datetime.now(timezone.utc).isoformat()
        with patch.object(self.catalog, "applied_status", return_value=("f" * 64, applied_at, 4)):
            restarted.send(self.client, self.session)
            self.client.request.assert_called_with("PUT", CATALOG_STATUS_PATH, 200, operator_token="session",
                                                   body=lost, error_details=True)
            restarted.send(self.client, self.session)
        report = self.client.request.call_args.kwargs["body"]
        self.assertEqual(report["report_seq"], 2)
        self.assertEqual((report["catalog_revision"], report["applied_at"], report["pending_labels"]),
                         ("f" * 64, applied_at, 4))
        with closing(self.drafts.connect()) as db:
            self.assertEqual(db.execute("SELECT report_seq, pending FROM catalog_report").fetchone(), (2, 0))
