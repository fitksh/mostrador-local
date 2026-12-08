import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

from mostrador.cart import CartError
from mostrador.drafts import DraftStore
from mostrador.intake import RESTOCK_PATH, DysIntake, IntakeStore, RestockClient, product_fields, restock_fields


class IntakeTests(unittest.TestCase):
    def test_product_and_shortage_inputs_preserve_codes_and_decimal_quantities(self):
        product = product_fields("3 · Golosinas", " Pastilla ", "", "000012", "unit", "unidad", "0")
        self.assertEqual((product["category_id"], product["barcode"], product["price_ars"]), (3, "000012", 0))
        self.assertEqual(restock_fields("0,005", "")["quantity"], "0.005")
        with self.assertRaisesRegex(CartError, "por peso"):
            product_fields("3", "Pastilla", "", "", "weight", "unidad", "100")
        with self.assertRaisesRegex(CartError, "tres decimales"):
            restock_fields("1.1234", "")

    def test_pending_intake_is_scoped_and_keeps_the_same_command_after_restart(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "operativa.sqlite3"
            scope = ("create", "https://dys.test", str(uuid4()), str(uuid4()), "")
            first = IntakeStore(DraftStore(path), scope)
            fields = product_fields("3", "Pastilla", "Envase", "000012", "unit", "unidad", "100")
            operation = first.stage(fields)
            reopened = IntakeStore(DraftStore(path), scope)
            self.assertEqual(reopened.latest(), operation)
            with self.assertRaisesRegex(CartError, "pendiente"):
                reopened.stage(fields)
            other = IntakeStore(reopened.drafts, (*scope[:3], str(uuid4()), ""))
            self.assertIsNone(other.latest())
            reopened.finish(operation, {"status": "duplicate", "matches": []})
            self.assertEqual(reopened.latest().result["status"], "duplicate")

    def test_duplicate_response_requires_the_original_request_id(self):
        identifier = str(uuid4())
        item = dict(id=42, internal_code="DYS-000042", name="Pastilla", presentation="", barcode="000012", active=True)
        body = {"request_id": identifier, "error": {"code": "duplicate_product", "matches": [item]}}
        self.assertEqual(DysIntake.result(409, body, identifier)["matches"][0]["barcode"], "000012")
        with self.assertRaises(ValueError):
            DysIntake.result(409, body, str(uuid4()))

    def test_restock_recovery_queries_the_same_notice_without_posting(self):
        identifier = str(uuid4())
        operation = SimpleNamespace(id=identifier, command={"presentation_id": "42"}, result=None)
        transport = Mock()
        transport.request.return_value = dict(
            receipt=dict(operation_id=identifier, operation_type="restock_notice", resource_id=12,
                         received_at="2026-12-08T14:00:00+00:00"),
            presentation_id="42", status="ordered", has_supplier=True, product_available=True,
            order_id=19, quantity="0.125",
        )
        result = RestockClient(transport, SimpleNamespace(token="test")).send(operation, recover=True)
        self.assertEqual((result["status"], result["order_id"]), ("ordered", 19))
        transport.request.assert_called_once_with("GET", f"{RESTOCK_PATH}/{identifier}", 200,
                                                  operator_token="test", error_details=True)
