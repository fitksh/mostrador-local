import io
import tempfile
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from PIL import Image

from mostrador import large_photo, sync
from mostrador.cart_window import SalePanel
from mostrador.photos import FIT_ZOOM, PhotoWindow


def webp(size=(800, 400)):
    output = io.BytesIO()
    Image.new("RGB", size, "red").save(output, "WEBP")
    return output.getvalue()


class LargePhotoTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.tls = self.enterContext(patch.object(sync, "_tls_context"))
        self.enterContext(patch.object(sync, "read_bearer", return_value="prueba"))
        self.client = self.enterContext(patch("http.client.HTTPSConnection"))
        self.conn = self.client.return_value
        self.response = self.conn.getresponse.return_value.__enter__.return_value
        self.data = webp()
        self.respond(200, self.data)

    def respond(self, status, body=b"", **headers):
        self.response.status = status
        self.response.read.return_value = body
        self.response.getheader.side_effect = {
            "Content-Type": "image/webp", "ETag": 'W/"foto"', **headers,
        }.get

    def load(self, thumbnail=b"png"):
        return large_photo.load_photo(self.root, 42, thumbnail, Event())

    def test_private_request_revalidation_and_offline(self):
        self.assertEqual(self.load().size, (800, 400))
        self.tls.assert_called_once_with(self.root / sync.CA_FILENAME)
        self.assertEqual(self.client.call_args.args, (sync.HOST, sync.PORT))
        self.assertIs(self.client.call_args.kwargs["context"], self.tls.return_value)
        headers = {"Accept": "image/webp", "Authorization": "Bearer prueba"}
        url = "/api/internal/mostrador/v2/products/42/photo/"
        self.conn.request.assert_called_once_with("GET", url, headers=headers)
        self.respond(304)
        self.assertEqual(self.load().size, (800, 400))
        self.conn.request.assert_called_with("GET", url, headers={**headers, "If-None-Match": 'W/"foto"'})
        self.conn.connect.side_effect = TimeoutError
        self.assertEqual(self.load().size, (800, 400))
        self.assertIsNone(self.load(b"otra"))

    def test_missing_photo_and_corrupt_cache(self):
        self.load()
        path = next(self.root.glob("fotos/*.foto"))
        path.write_bytes(b'"vieja"\nrota')
        self.respond(304)
        self.assertIsNone(self.load())
        self.assertNotIn("If-None-Match", self.conn.request.call_args.kwargs["headers"])
        self.respond(200, self.data)
        self.load()
        self.respond(404)
        self.assertIsNone(self.load())
        self.assertFalse(path.exists())

    def test_rejects_bad_responses_before_caching(self):
        for body, headers in [
            (b"rota", {}), (webp((1601, 1)), {}),
            (self.data, {"Content-Type": "image/png"}),
            (self.data, {"Content-Length": "999999999"}),
            (self.data, {"Content-Length": str(len(self.data) + 1)}),
        ]:
            with self.subTest(headers=headers, size=len(body)):
                self.respond(200, body, **headers)
                self.assertIsNone(self.load())
        self.respond(200, self.data)
        with patch.object(large_photo, "MAX_BYTES", len(self.data) - 1):
            self.assertIsNone(self.load())
            self.response.read.assert_called_with(len(self.data))
        self.assertFalse((self.root / "fotos").exists())

    def test_cache_budget_and_failed_replace(self):
        with patch.object(large_photo, "CACHE_BYTES", len(self.data) + 32):
            self.load()
            self.load(b"otra")
        files = list(self.root.glob("fotos/*.foto"))
        self.assertEqual(len(files), 1)
        original = files[0].read_bytes()
        self.respond(200, webp((500, 500)))
        with patch.object(Path, "replace", side_effect=PermissionError):
            self.assertEqual(self.load(b"otra").size, (500, 500))
        self.assertEqual(files[0].read_bytes(), original)
        self.assertEqual(list(files[0].parent.iterdir()), files)

    def test_closed_window_cannot_overwrite_cache(self):
        self.load()
        cancelled = Event()
        self.respond(200, webp((500, 500)))
        self.response.read.side_effect = lambda limit: cancelled.set() or webp((500, 500))
        self.assertIsNone(large_photo.load_photo(self.root, 42, b"png", cancelled))
        self.conn.connect.side_effect = OSError
        self.assertEqual(self.load().size, (800, 400))


class PhotoWindowTest(unittest.TestCase):
    def setUp(self):
        self.window = window = Mock(spec=PhotoWindow)
        window.cancelled = Event()
        window.source = Image.new("RGB", (320, 160))
        window.zoom = FIT_ZOOM
        window.canvas = Mock()
        window.canvas.winfo_width.return_value = 600
        window.canvas.winfo_height.return_value = 500
        window.canvas.xview.return_value = window.canvas.yview.return_value = (0, 1)
        window.zoom_in, window.zoom_out, window.zoom_label = Mock(), Mock(), Mock()
        window.image_item = 1

    def test_cart_replaces_previous_window_and_only_requests_v2(self):
        cart = Mock(photo_window=None)
        cart.catalog.path = Path("datos/catalogo.sqlite3")
        png = io.BytesIO()
        self.window.source.save(png, "PNG")
        cart.catalog.thumbnail.return_value = png.getvalue()
        previous, current = Mock(), Mock()
        with patch("mostrador.cart_window.PhotoWindow", side_effect=[previous, current]):
            SalePanel.show_photo(cart, {"id": 1, "name": "Pan", "internal_code": None})
            previous.request_photo.assert_not_called()
            SalePanel.show_photo(cart, {"id": 2, "name": "Sal", "internal_code": "DYS-000002"})
            previous.destroy.assert_called_once()
            current.request_photo.assert_called_once_with(Path("datos"), 2, png.getvalue())

    def test_delayed_result_and_close(self):
        window = self.window
        with patch("mostrador.photos.Thread") as thread, patch("mostrador.photos.load_photo"):
            PhotoWindow.request_photo(window, Path("."), 42, b"png")
            poll = window.after.call_args.args[1]
            poll()
            self.assertEqual(window.source.width, 320)
            with patch("tkinter.Toplevel.destroy"):
                PhotoWindow.destroy(window)
            window.after_cancel.assert_called_once_with(window.after.return_value)
            thread.call_args.kwargs["target"]()
            poll()
            window.render.assert_not_called()

    def test_replaces_same_display_size_and_keeps_zoom(self):
        window = self.window
        window.photo = Mock()
        window.photo.width.return_value = 600
        window.photo.height.return_value = 300
        window.render.side_effect = lambda: PhotoWindow.render(window)
        with patch("mostrador.photos.Thread") as thread, patch("mostrador.photos.load_photo") as load, \
                patch("mostrador.photos.ImageTk.PhotoImage") as photo:
            load.return_value = Image.new("RGB", (800, 400))
            PhotoWindow.request_photo(window, Path("."), 42, b"png")
            thread.call_args.kwargs["target"]()
            window.render.assert_not_called()
            window.after.call_args.args[1]()
            self.assertEqual(photo.call_args.args[0].size, (600, 300))
            PhotoWindow.change_zoom(window, 1)
            self.assertEqual(photo.call_args.args[0].size, (900, 450))
            window.zoom_in.configure.assert_called_with(state="normal")
