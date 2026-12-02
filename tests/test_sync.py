import base64
import io
import json
import sqlite3
import ssl
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image

from mostrador.catalog import Catalog, CatalogError, make_snapshot
from mostrador.sync import (
    HOST, PORT, PROFILE, RESOURCE, SOCKET_TIMEOUT, TEST_PROFILE, SyncError, SyncResult, sync_catalog, prepare_transition,
)
from test_catalog import product


def png(color):
    output = io.BytesIO()
    Image.new("RGB", (2, 2), color).save(output, "PNG")
    return output.getvalue()


def photo(data):
    return base64.b64encode(data).decode("ascii")


def tag(snapshot):
    return f'W/"{snapshot["revision"]}"'


class SyncTest(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        self.db = Catalog(self.root / "catalogo.sqlite3")
        self.ca = self.root / "mostrador-ca.crt"
        self.context = self.enterContext(patch("mostrador.sync._tls_context")).return_value
        self.enterContext(patch("mostrador.sync.read_bearer", return_value="A" * 43))
        client = self.enterContext(patch("mostrador.sync.http.client.HTTPSConnection"))
        self.client = client
        self.connection = client.return_value

    def snapshot(self, *rows, hour=20, profile=PROFILE):
        return make_snapshot(profile, f"2026-11-30T{hour:02}:00:00-03:00", list(rows))

    def respond(self, status, *, snapshot=None, body=b"", headers=None, revision_tag=None, length=True):
        if snapshot is not None:
            body = json.dumps(snapshot, ensure_ascii=False).encode("utf-8")
            revision_tag = tag(snapshot) if revision_tag is None else revision_tag
        response_headers = {"Content-Type": "application/json; charset=utf-8"}
        if length:
            response_headers["Content-Length"] = str(len(body))
        if revision_tag is not None:
            response_headers["ETag"] = revision_tag
        response_headers.update(headers or {})
        header_bytes = "".join(f"{key}: {value}\r\n" for key, value in response_headers.items()).encode("ascii")
        wire = io.BytesIO(f"HTTP/1.1 {status} Test\r\n".encode("ascii") + header_bytes + b"\r\n" + body)
        from http.client import HTTPResponse

        response = HTTPResponse(SimpleNamespace(makefile=lambda _: wire))
        response.begin()
        self.connection.getresponse.return_value = response

    def sync(self):
        return sync_catalog(self.db, self.ca)

    def test_first_boot_200_restart_and_304_use_the_committed_revision(self):
        image = png("red")
        first = self.snapshot(product(42, thumbnail_png=photo(image)))
        self.respond(200, snapshot=first)
        self.assertIs(self.sync(), SyncResult.UPDATED)
        self.client.assert_called_once_with(HOST, PORT, timeout=SOCKET_TIMEOUT, context=self.context)
        self.connection.request.assert_called_once_with(
            "GET", RESOURCE, headers={"Accept": "application/json", "Authorization": "Bearer " + "A" * 43},
        )

        self.db = Catalog(self.db.path)
        self.assertEqual(self.db.search("000123")[0]["id"], 42)
        self.assertEqual(self.db.thumbnail(42), image)
        self.assertFalse(self.db.labels())
        self.db.add_label(42)
        before = self.db.path.read_bytes()
        self.respond(304, revision_tag=tag(first))
        self.assertIs(self.sync(), SyncResult.CURRENT)
        self.assertEqual(self.connection.request.call_args.kwargs["headers"]["If-None-Match"], tag(first))
        self.assertEqual(self.db.path.read_bytes(), before)

    def test_changed_prices_additions_removals_and_photos_update_the_queue(self):
        old_photo, new_photo = png("red"), png("blue")
        first = self.snapshot(product(42), product(43), product(44, thumbnail_png=photo(old_photo)), product(45))
        self.respond(200, snapshot=first)
        self.sync()
        for item in (42, 43, 45):
            self.db.add_label(item)
        self.db.set_label_copies(42, 3)

        second = self.snapshot(
            product(42, price_ars=1700), product(44, thumbnail_png=photo(new_photo)),
            product(45, category_active=False), product(46), hour=21,
        )
        self.connection.connect.side_effect = ConnectionError("red desconectada")
        with self.assertRaises(SyncError):
            self.sync()
        self.assertEqual(self.db.thumbnail(44), old_photo)
        self.connection.connect.side_effect = None
        self.respond(200, snapshot=second)
        self.assertIs(self.sync(), SyncResult.UPDATED)
        self.assertEqual(self.db.revision().revision, second["revision"])
        self.assertEqual(self.db.thumbnail(44), new_photo)
        self.assertFalse(self.db.search("43"))
        self.assertFalse(self.db.search("45")[0]["active"])
        queue = {row["id"]: row for row in self.db.labels()}
        self.assertEqual(queue.keys(), {42, 46})
        self.assertEqual((queue[42]["price_ars"], queue[42]["previous_price_ars"], queue[42]["copies"]), (1700, 1250, 3))
        self.assertEqual(queue[46]["reason"], "Alta o reactivación")

    def test_http_tls_and_invalid_snapshots_preserve_sqlite(self):
        first = self.snapshot(product(42, thumbnail_png=photo(png("red"))))
        self.respond(200, snapshot=first)
        self.sync()
        self.db.add_label(42)
        before = self.db.path.read_bytes()
        changed = self.snapshot(product(42, price_ars=1700), hour=21)
        wrong_profile = self.snapshot(product(42), hour=21, profile=TEST_PROFILE)
        cases = [
            (401, {"body": b"unauthorized"}, SyncError),
            (302, {"headers": {"Location": "https://example.invalid/"}}, SyncError),
            (304, {"revision_tag": tag(changed)}, SyncError),
            (200, {"body": b"{", "revision_tag": tag(changed)}, CatalogError),
            (200, {"snapshot": changed, "revision_tag": tag(first)}, CatalogError),
            (200, {"snapshot": changed, "revision_tag": changed["revision"]}, SyncError),
            (200, {"snapshot": {**changed, "count": 2}}, CatalogError),
            (200, {"snapshot": {**changed, "schema_version": True}}, CatalogError),
            (200, {"snapshot": {**changed, "revision": first["revision"]}}, CatalogError),
            (200, {"snapshot": changed, "headers": {"Content-Length": "4000"}}, SyncError),
            (200, {"snapshot": changed, "headers": {"Content-Length": str(32 * 1024 * 1024 + 1)}}, SyncError),
            (200, {"snapshot": wrong_profile}, CatalogError),
            (200, {"snapshot": self.snapshot(product(42, price_ars=1700), hour=19)}, CatalogError),
        ]
        for status, values, error in cases:
            with self.subTest(status=status, values=values.keys()):
                self.respond(status, **values)
                requests = self.connection.request.call_count
                with self.assertRaises(error):
                    self.sync()
                self.assertEqual(self.connection.request.call_count, requests + 1)
                self.assertEqual(self.db.path.read_bytes(), before)

        for error in (TimeoutError, ssl.SSLCertVerificationError):
            with self.subTest(error=error):
                self.connection.connect.side_effect = error("sensitive detail")
                with self.assertRaises(SyncError) as raised:
                    self.sync()
                self.assertNotIn("sensitive detail", str(raised.exception))
                self.assertEqual(self.db.path.read_bytes(), before)

    def test_streaming_limit_and_unsolicited_304_leave_first_boot_empty(self):
        self.respond(200, body=b"x" * 21, revision_tag=tag(self.snapshot(product(42))), length=False)
        with patch("mostrador.sync.MAX_FILE_BYTES", 20):
            with self.assertRaisesRegex(SyncError, "32 MiB"):
                self.sync()
        self.respond(304, revision_tag=tag(self.snapshot(product(42))))
        with self.assertRaises(SyncError):
            self.sync()
        self.respond(200, snapshot=self.snapshot(product(42), profile=TEST_PROFILE))
        with self.assertRaises(CatalogError):
            self.sync()
        self.assertIsNone(self.db.revision())

    def test_sqlite_failure_keeps_the_etag_sent_on_retry(self):
        first = self.snapshot(product(42))
        self.respond(200, snapshot=first)
        self.sync()
        with closing(self.db.connect()) as db, db:
            db.executescript("""
                CREATE TRIGGER fail_import BEFORE INSERT ON label_queue
                BEGIN SELECT RAISE(ABORT, 'label write failed'); END;
            """)
        before = self.db.path.read_bytes()
        self.respond(200, snapshot=self.snapshot(product(42, price_ars=1700), hour=21))
        with self.assertRaises(sqlite3.IntegrityError):
            self.sync()
        self.assertEqual(self.db.path.read_bytes(), before)
        self.respond(304, revision_tag=tag(first))
        self.assertIs(self.sync(), SyncResult.CURRENT)
        self.assertEqual(self.connection.request.call_args.kwargs["headers"]["If-None-Match"], tag(first))

    def test_explicit_transition_separates_profiles_and_can_be_reverted(self):
        legacy = self.snapshot(product(42), profile=TEST_PROFILE)
        manual = self.root / "legacy.json"
        manual.write_text(json.dumps(legacy), encoding="utf-8")
        self.db.import_file(manual)
        self.db.add_label(42)
        self.db.set_label_copies(42, 5)
        before = self.db.path.read_bytes()
        self.assertIs(self.sync(), SyncResult.OTHER_PROFILE)
        self.client.assert_not_called()

        backup_path = self.root / "respaldo.sqlite3"
        image = png("red")
        production = self.snapshot(product(12, barcode="000987", thumbnail_png=photo(image)))
        self.respond(200, snapshot=production)
        staged = prepare_transition(self.db, self.ca, backup_path)
        self.assertEqual(self.db.path.read_bytes(), before)
        self.assertEqual(Catalog(backup_path).revision().revision, legacy["revision"])
        self.assertEqual(Catalog(backup_path).labels()[0]["copies"], 5)

        self.db.path.rename(self.root / "archivo-prueba.sqlite3")
        staged.rename(self.db.path)
        reopened = Catalog(self.db.path)
        self.assertEqual(reopened.revision().profile, PROFILE)
        self.assertEqual(reopened.search("000987")[0]["id"], 12)
        self.assertEqual(reopened.thumbnail(12), image)
        self.assertFalse(reopened.labels())

        self.db.path.rename(self.root / "archivo-produccion.sqlite3")
        backup_path.rename(self.db.path)
        restored = Catalog(self.db.path)
        self.assertEqual(restored.revision().revision, legacy["revision"])
        self.assertEqual(restored.labels()[0]["copies"], 5)

    @unittest.skipUnless(sys.platform == "win32", "Bloqueo de archivo de Windows")
    def test_second_attempt_in_the_same_data_directory_is_skipped(self):
        first = self.snapshot(product(42))
        self.respond(200, snapshot=first)
        response = self.connection.getresponse.return_value

        def overlapping_request():
            self.assertIs(sync_catalog(Catalog(self.db.path), self.ca), SyncResult.BUSY)
            return response

        self.connection.getresponse.side_effect = overlapping_request
        self.assertIs(self.sync(), SyncResult.UPDATED)
        self.connection.request.assert_called_once()


if __name__ == "__main__":
    unittest.main()
