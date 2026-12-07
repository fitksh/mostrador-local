import json
import subprocess
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

from mostrador.aura_catalog import AuraError, AuraProduct, CommercialProduct, make_plan, read_links
from mostrador.aura_jdatagate import JDataGate, read_inventory
from mostrador.aura_sync import AuraSync
from mostrador.catalog import Catalog, make_snapshot
from mostrador.sync import SyncResult


def product(i, name="Ajo Granulado", price=16000, unit="kg", active=True):
    return CommercialProduct(i, name, unit, price, i, active)


def row(record, device=1):
    return (f"H{device:02d}0501{record.plu:06d}{record.name:16}{record.kind}{record.code}"
            f"{record.amount:06d}{record.tare}{record.expiry}")


def raw_log(*rows, device=1):
    return "\n".join(f"2026-12-06 INFO Comunicacion - Respuesta: {frame}79"
                     for frame in (*rows, f"H{device:02d}0540"))


class CatalogPlans(unittest.TestCase):
    def test_adopt_alias_and_update_price_including_conversion_and_extended_format(self):
        item = product(607, price=1600, unit="100 gr")
        observed = AuraProduct(607, "AJO GRANULADO", "B", "006070", 160000, "0015", "005")
        stored = {607: observed}
        base = make_plan("base", [item], stored, None)
        self.assertEqual(base.changes, ())
        modified = make_plan("changed", [replace(item, price_ars=2400)], stored, base.links)
        expected = replace(observed, amount=240000)
        self.assertEqual(modified.changes[0].after, expected)
        self.assertEqual(modified.changes[0].command(1), "H012005000607AJO GRANULADO   000607B2400000015005")

    def test_add_rename_and_retire_without_overwriting_an_unrelated_plu(self):
        first = product(607, price=1000, unit="unidad")
        second = product(608, "Orégano", price=3500)
        matched = AuraProduct(607, "AJO GDO", "N", "006070", 100000)
        unrelated = AuraProduct(601, "OTRO", "N", "123456", 100000)
        inventory = {601: unrelated, 607: matched}
        base = make_plan("base", [first], inventory, None)
        self.assertEqual(len(base.review), 1)
        renamed = make_plan("r2", [replace(first, name="Ajo en polvo"), second], inventory, base.links)
        self.assertEqual([(c.plu, c.action, c.after.name) for c in renamed.changes],
                         [(607, "Cambio", "AJO EN POLVO"), (608, "Alta", "OREGANO")])
        retired = make_plan("r3", [replace(first, active=False)], inventory, base.links)
        self.assertEqual([c.command(1) for c in retired.changes], ["H013005000607"])
        self.assertEqual(retired.review[0][0], 601)

    def test_ask_for_review_on_unsupported_price_unit_unassigned_and_on_reused_plu(self):
        valid = product(607)
        matched = AuraProduct(607, "AJO GDO", "B", "006070", 160000)
        inventory = {607: matched}
        base = make_plan("base", [valid], inventory, None)
        review = make_plan("next", [
            replace(valid, id=500),
            product(608, price=100000),
            product(609, price=None),
            product(610, unit="metro"),
            replace(product(611), plu=None),
        ], inventory, base.links)
        self.assertEqual(review.changes, ())
        self.assertEqual({plu for plu, _, _ in review.review}, {607, 608, 609, 610, None})


class JDataGateReads(unittest.TestCase):
    def test_reads_spaces_and_checks_complete_ordered_inventory(self):
        expected = AuraProduct(608, "AJI MOLIDO SUAVE", "P", "006080", 500000)
        frame = row(expected)
        log = raw_log(frame)
        self.assertEqual(read_inventory(frame + "\r\n\r\n", log, 1), {608: expected})
        for invalid in (("", log), (frame, log.splitlines()[0]), (frame, raw_log(frame, device=2))):
            with self.subTest(invalid=invalid), self.assertRaises(AuraError):
                read_inventory(*invalid, 1)
        self.assertEqual(read_inventory("", raw_log(), 1), {})

    def test_uses_private_working_directory_and_rejects_timeout(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name) / "iTegra"
            for path in (root / "jreK/bin/java.exe", root / "kSolutions/DataGate/DataGate.jar"):
                path.parent.mkdir(parents=True)
                path.touch()
            transport = JDataGate(root, "COM5", 1, Path(name) / "balanzas")
            record = AuraProduct(608, "AJI MOLIDO SUAVE", "P", "006080", 500000)
            frame = row(record)

            def invoke(args, *, cwd, stdout, **options):
                self.assertEqual((cwd / "COM.JDG").read_bytes(), b'"01","H","1","COM","5","9600"\r\n')
                self.assertEqual((cwd / "INFO.JDG").read_bytes(), b"H015005000000\r\n")
                (cwd / "EXT.JDG").write_bytes((frame + "\r\n").encode("ascii"))
                stdout.write(raw_log(frame).encode("ascii"))
                process = MagicMock()
                process.__enter__.return_value = process
                process.wait.return_value = 0
                return process

            with patch("mostrador.aura_jdatagate.start_external_process", side_effect=invoke):
                self.assertEqual(transport.read(), {608: record})
            with patch("mostrador.aura_jdatagate.start_external_process") as launch:
                process = launch.return_value.__enter__.return_value
                process.wait.side_effect = subprocess.TimeoutExpired("java", 900)
                with self.assertRaisesRegex(AuraError, "tiempo máximo"):
                    transport.read()
                process.kill.assert_called_once()


class Synchronization(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.catalog = Catalog(self.root / "catalogo.sqlite3")
        self.transport = MagicMock()
        self.transport.directory = self.root / "Aura-1"
        self.inventory = {607: AuraProduct(607, "AJO GDO", "B", "006070", 160000)}
        self.transport.read.side_effect = lambda: dict(self.inventory)
        self.sync = AuraSync(self.catalog, self.root / "ca.crt", self.transport)
        mock = patch("mostrador.aura_sync.sync_catalog", return_value=SyncResult.CURRENT)
        mock.start()
        self.addCleanup(mock.stop)

    def import_products(self, second=0, first_price=16000, add=False):
        entries = [
            {"id": 607, "name": "Ajo Granulado", "presentation": "", "sale_unit": "kg",
             "price_ars": first_price, "barcode": "", "plu": 607, "active": True,
             "category_active": True, "thumbnail_png": None},
        ]
        if add:
            entries.append({**entries[0], "id": 608, "plu": 608, "name": "Aji", "price_ars": 3200})
        path = self.root / "catalogo.json"
        path.write_text(json.dumps(make_snapshot("aura-local", f"2026-12-06T12:00:0{second}-03:00", entries)),
                        encoding="utf-8")
        self.catalog.import_file(path)

    def test_changed_price_and_new_product_retry_after_partial_write_then_repeat_empty(self):
        self.import_products()
        self.assertEqual(self.sync.prepare().plan.changes, ())
        self.import_products(second=1, first_price=17000, add=True)
        preview = self.sync.prepare()
        self.assertEqual([item.plu for item in preview.plan.changes], [607, 608])

        def interrupted(changes):
            self.inventory[607] = changes[0].after
            raise AuraError("Cable desconectado durante el envío")

        self.transport.write.side_effect = interrupted
        result = self.sync.apply(preview, {607, 608})
        self.assertEqual((result.verified, result.pending), (1, [608]))
        self.assertEqual({607}, set(read_links(self.sync.links_path)))

        def finish(changes):
            self.assertEqual([change.plu for change in changes], [608])
            self.inventory[608] = changes[0].after

        self.transport.write.side_effect = finish
        self.assertEqual(self.sync.apply(self.sync.prepare(), {608}).verified, 1)
        self.assertEqual(self.sync.prepare().plan.changes, ())
        self.assertEqual(self.transport.write.call_count, 2)

    def test_refuses_to_write_after_device_or_catalog_changes(self):
        self.import_products(first_price=17000)
        preview = self.sync.prepare()
        self.inventory[607] = replace(self.inventory[607], tare="0005")
        with self.assertRaisesRegex(AuraError, "memoria"):
            self.sync.apply(preview, {607})
        preview = self.sync.prepare()
        self.import_products(second=1, first_price=17500)
        with self.assertRaisesRegex(AuraError, "catálogo"):
            self.sync.apply(preview, {607})
        self.transport.write.assert_not_called()

    def test_cannot_prepare_or_save_a_baseline_from_incomplete_read(self):
        self.import_products()
        self.transport.read.side_effect = AuraError("Fin de lectura ausente")
        with self.assertRaisesRegex(AuraError, "Fin de lectura"):
            self.sync.prepare()
        self.transport.write.assert_not_called()
        self.assertFalse(self.sync.links_path.exists())
