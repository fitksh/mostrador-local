import io
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from mostrador.arca import ArcaClient, ArcaError, ArcaProblem
from mostrador.drafts import DraftStore
from mostrador.sale_billing import BillingClient, BillingStore


class SaleBillingTests(unittest.TestCase):
    def test_pending_reference_survives_reopen_with_operator_and_origin_scope(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "operativa.sqlite3"
            info = SimpleNamespace(station_id=uuid4(), operator_id=uuid4())
            store = BillingStore(DraftStore(path), "https://arca.local", info)
            sale, request = str(uuid4()), str(uuid4())
            store.remember(sale)
            store.record(sale, "unconfirmed", request)
            reopened = DraftStore(path)
            row = BillingStore(reopened, "https://arca.local", info).entries()[sale]
            self.assertEqual((row.state, row.request_id), ("unconfirmed", request))
            self.assertFalse(BillingStore(reopened, "https://otro.local", info).entries())
            other = SimpleNamespace(station_id=info.station_id, operator_id=uuid4())
            self.assertFalse(BillingStore(reopened, "https://arca.local", other).entries())

    def test_invoice_ignores_unrelated_response_and_requires_the_sale_pdf_path(self):
        identifier = str(uuid4())
        transport = Mock()
        client = BillingClient(transport, SimpleNamespace(token="test"), identifier)
        record = dict(sale_id=identifier, state="authorized", request_id=str(uuid4()),
                      total="1500.05", message=None, pdf_path=client.path + "/invoice/pdf")
        transport.request.return_value = record
        self.assertTrue(client.invoice().document_available)
        for changes in ({"sale_id": str(uuid4())}, {"pdf_path": "/other/invoice.pdf"}):
            transport.request.return_value = record | changes
            with self.assertRaises(ArcaError) as error:
                client.invoice()
            self.assertIs(ArcaProblem.RESPONSE, error.exception.problem)
        transport.download_pdf.assert_not_called()

    def test_pdf_decoding_checks_type_signature_and_size(self):
        for media, content, size, valid in (
            ("application/pdf", b"%PDF-1.4", 16, True),
            ("text/html", b"%PDF-1.4", 16, False),
            ("application/pdf", b"<html>", 16, False),
            ("application/pdf", b"%PDF-1.4", 6, False),
        ):
            with self.subTest(media=media, content=content, size=size):
                response = SimpleNamespace(status=200, getheader=lambda *_: media, read=io.BytesIO(content).read)
                if valid:
                    self.assertEqual(ArcaClient._read_response(response, 200, max_response=size, pdf=True), content)
                else:
                    with self.assertRaises(ArcaError):
                        ArcaClient._read_response(response, 200, max_response=size, pdf=True)
