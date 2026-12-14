import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from mostrador.cart import CartError
from mostrador.cash import CashStore
from mostrador.drafts import DraftStore
from mostrador.sale_history import CorrectionOptions, CorrectionStore, sale_detail, whatsapp_url


def example():
    line = dict(kind="weight", description="Müsli & cacao 🍫", amount="150.02", net_grams=150,
                reference_price="100.01", price_basis_grams=100)
    return dict(operation_id=str(uuid4()), occurred_at="2026-12-08T14:00:00+00:00", total="150.02",
                currency="ARS", lines=[line], customer_id=919,
                payments=[dict(method="cash", amount="150.02", confirmation_reference="referencia-privada")])


class SaleHistoryTests(unittest.TestCase):
    def test_partial_weight_uses_cumulative_rounding_of_the_original_price(self):
        options = CorrectionOptions(example(), {1: 150}, {1: Decimal("150.02")}, True)
        amounts = [replace(options, lines={1: remaining}).amount(1, 50) for remaining in (150, 100, 50)]
        self.assertEqual(amounts, list(map(Decimal, ("50.01", "50.00", "50.01"))))
        adjustment, total = options.correction("return", "  Devolución ", {1: "50"}, [(1, "50,01", "")])
        self.assertEqual(total, amounts[0])
        self.assertEqual(adjustment["lines"], [{"line_no": 1, "quantity": 50}])
        with self.assertRaisesRegex(CartError, "reparto"):
            options.correction("return", "Devolución", {1: "50"}, [(1, "50", "")])
        with self.assertRaisesRegex(CartError, "cantidad"):
            options.correction("return", "Devolución", {1: "151"}, [(1, "150,02", "")])

    def test_partial_weight_of_a_whole_peso_sale_returns_whole_pesos(self):
        sale = example()
        sale["lines"][0].update(amount="150.00")
        sale["total"] = sale["payments"][0]["amount"] = "150.00"
        options = CorrectionOptions(sale, {1: 150}, {1: Decimal("150.00")}, True)
        amounts = [replace(options, lines={1: remaining}).amount(1, 50) for remaining in (150, 100, 50)]
        self.assertEqual(amounts, list(map(Decimal, ("50", "50", "50"))))
        self.assertEqual(sum(amounts), Decimal("150"))

    def test_commercial_preview_excludes_internal_payment_and_customer_data(self):
        sale = example()
        detail = sale_detail(sale)
        self.assertIn("150 g · Müsli & cacao 🍫 · $150\n", detail)
        self.assertIn(sale["operation_id"], detail)
        self.assertNotIn("referencia-privada", detail)
        self.assertNotIn("customer_id", detail)
        link = urlsplit(whatsapp_url(detail, ""))
        self.assertEqual((link.netloc, link.path, parse_qs(link.query)["text"]), ("wa.me", "/", [detail]))
        with self.assertRaisesRegex(CartError, "formato internacional"):
            whatsapp_url(detail, "+00 123456789")

    def test_correction_keeps_cash_mp_debt_and_prior_credit_allocations_separate(self):
        sale = example()
        sale["payments"] = [
            {"method": "cash", "amount": "20.02"},
            {"method": "mercado_pago", "amount": "30.00"},
            {"method": "on_account", "amount": "100.00"},
        ]
        options = CorrectionOptions(sale, {1: 150}, {1: Decimal("20.02"), 2: Decimal(30), 3: Decimal(100)}, True)
        abono = str(uuid4())
        correction, amount = options.correction("void", "Prueba", {1: "150"},
                                                [(1, "20.02", ""), (2, "30", ""), (3, "60", ""), (3, "40", abono)])
        self.assertEqual(amount, Decimal("150.02"))
        self.assertEqual([part["credit_payment_id"] for part in correction["allocations"]],
                         [None, None, None, abono])
        with self.assertRaisesRegex(CartError, "pesos enteros"):
            options.correction("return", "Prueba", {1: "50"}, [(3, "50.01", "")])

    def test_unconfirmed_correction_survives_restart_and_blocks_a_cash_checkpoint(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "operativa.sqlite3"
            shift, station, operator = uuid4(), uuid4(), uuid4()
            info = SimpleNamespace(station_id=station, operator_id=operator,
                                   active_cash_shift=SimpleNamespace(shift_id=shift))
            store = CorrectionStore(DraftStore(path))
            options = CorrectionOptions(example(), {1: 150}, {1: Decimal("150.02")}, True)
            fields, _ = options.correction("return", "Prueba", {1: "50"}, [(1, "50.01", "")])
            operation = store.stage("https://arca.local", info, str(shift), options.sale["operation_id"], fields)
            drafts = DraftStore(path)
            cash = CashStore(drafts)
            reopened = CorrectionStore(drafts)
            self.assertEqual(reopened.pending(station), operation)
            self.assertEqual(cash.progress(station, shift).pending, 1)
            cash.freeze(station, shift)
            stations = [{"station_id": str(station), "last_sale_seq": 0}]
            with self.assertRaisesRegex(CartError, "Cambió la cola"):
                cash.stage("https://arca.local", info, "close_shift", shift_id=shift, stations=stations)
            rejected = reopened.update(operation, rejection="Ajuste rechazado")
            self.assertEqual(cash.progress(station, shift).pending, 0)
            with self.assertRaisesRegex(CartError, "pausado"):
                reopened.update(rejected, resend=True)
