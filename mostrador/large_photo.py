"""Fotos ampliadas del catálogo v2 y caché privada del puesto."""

import hashlib
import http.client
import io
import re
from contextlib import closing, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Lock, Timer

from PIL import Image

from mostrador import sync
from mostrador.credentials import CredentialError


MAX_BYTES = 8 * 1024 * 1024
CACHE_BYTES = 128 * 1024 * 1024
CACHE_FILES = 256
MAX_SIDE = 1600
_cache_lock = Lock()


def _decode(data: bytes) -> Image.Image:
    if len(data) > MAX_BYTES:
        raise ValueError
    with Image.open(io.BytesIO(data), formats=["WEBP"]) as image:
        if max(image.size) > MAX_SIDE or image.is_animated:
            raise ValueError
        return image.convert("RGBA")


def _etag(value: str) -> str:
    return value if re.fullmatch(r'(?:W/)?"[!#-~]{0,256}"', value) else ""


def _cached(path: Path):
    try:
        with path.open("rb") as source:
            header = source.readline(264)
            if not header.endswith(b"\n"):
                return None, ""
            return _decode(source.read(MAX_BYTES + 1)), _etag(header[:-1].decode("ascii"))
    except (OSError, ValueError, Image.DecompressionBombError):
        return None, ""


def _save(path: Path, data: bytes, tag: str):
    # La etiqueta y la imagen se reemplazan juntas.
    path.parent.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=path.parent) as directory:
        temp = Path(directory) / path.name
        temp.write_bytes(tag.encode("ascii") + b"\n" + data)
        temp.replace(path)

    others = (entry for entry in path.parent.glob("*.foto") if entry != path)
    entries = sorted(others, key=lambda p: p.stat().st_mtime_ns, reverse=True)
    total = path.stat().st_size
    for index, entry in enumerate(entries, start=2):
        total += entry.stat().st_size
        if index > CACHE_FILES or total > CACHE_BYTES:
            entry.unlink()


def _download(directory: Path, product_id: int, tag: str):
    context = sync._tls_context(directory / sync.CA_FILENAME)
    headers = {"Accept": "image/webp", "Authorization": f"Bearer {sync.read_bearer()}"}
    if tag:
        headers["If-None-Match"] = tag
    resource = f"/api/internal/mostrador/v2/products/{product_id}/photo/"
    with closing(http.client.HTTPSConnection(sync.HOST, sync.PORT, timeout=4, context=context)) as conn:
        conn.connect()
        expired = Event()
        timer = Timer(10, sync._interrupt_transfer, args=(conn.sock, expired))
        timer.start()
        try:
            conn.request("GET", resource, headers=headers)
            with conn.getresponse() as response:
                if response.status == 304 and response.getheader("ETag", tag) != tag:
                    raise ValueError
                if response.status in (304, 404):
                    return response.status, b"", ""
                media = response.getheader("Content-Type", "").partition(";")[0].strip().lower()
                length = response.getheader("Content-Length")
                if response.status != 200 or media != "image/webp":
                    raise ValueError
                if length is not None and not 0 < int(length) <= MAX_BYTES:
                    raise ValueError
                data = response.read(MAX_BYTES + 1)
                if expired.is_set() or (length is not None and len(data) != int(length)):
                    raise ValueError
                return 200, data, _etag(response.getheader("ETag", ""))
        finally:
            timer.cancel()


def load_photo(directory: Path, product_id: int, thumbnail: bytes, cancelled: Event):
    digest = hashlib.sha256(thumbnail).hexdigest()
    path = directory / "fotos" / f"{product_id}-{digest}.foto"
    cached, tag = _cached(path)
    if cancelled.is_set():
        return None
    try:
        status, data, new_tag = _download(directory, product_id, tag)
    except (OSError, http.client.HTTPException, sync.SyncError, CredentialError):
        return cached
    except ValueError:
        return None
    if cancelled.is_set():
        return None
    if status == 304:
        return cached if tag else None
    if status == 404:
        with _cache_lock, suppress(OSError):
            if not cancelled.is_set():
                path.unlink(missing_ok=True)
        return None
    try:
        image = _decode(data)
    except (OSError, ValueError, Image.DecompressionBombError):
        return None
    with _cache_lock, suppress(OSError):
        if not cancelled.is_set():
            _save(path, data, new_tag)
    return image
