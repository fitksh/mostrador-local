"""Descarga privada y actualización del catálogo local."""

import errno
import hashlib
import http.client
import re
import socket
import ssl
import sys
import tempfile
from contextlib import closing, contextmanager
from enum import Enum, auto
from pathlib import Path
from threading import Event, Timer

from mostrador.catalog import MAX_FILE_BYTES, Catalog
from mostrador.credentials import read_bearer


HOST = "192.168.0.80"
PORT = 8444
PROFILE = "aura-local"
TEST_PROFILE = "aura-dulce-y-salado"
RESOURCE = f"/api/internal/mostrador/v1/catalog/{PROFILE}/"
CA_FILENAME = "mostrador-ca.crt"
CA_SHA256 = "2a803552e68a8cb0f2ed4c9675aad70a2e608d90fe7201d0c0e72fb081388451"
SOCKET_TIMEOUT = 15
TRANSFER_TIMEOUT = 50
SYNC_INTERVAL_MS = 10 * 60 * 1000


class SyncError(ValueError):
    pass


class SyncResult(Enum):
    UPDATED = auto()
    CURRENT = auto()
    OTHER_PROFILE = auto()
    BUSY = auto()


def _tls_context(ca_path: Path) -> ssl.SSLContext:
    try:
        der = ssl.PEM_cert_to_DER_cert(ca_path.read_text(encoding="ascii").strip())
    except (OSError, ValueError):
        raise SyncError(f"No se pudo cargar {CA_FILENAME}.") from None
    if hashlib.sha256(der).hexdigest() != CA_SHA256:
        raise SyncError("La CA de Mostrador no coincide con la huella configurada.")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_verify_locations(cadata=der)
    return context


def _interrupt_transfer(sock, expired: Event) -> None:
    expired.set()
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def _download(ca_path: Path, etag: str | None, destination: Path) -> str | None:
    context = _tls_context(ca_path)
    headers = {"Accept": "application/json", "Authorization": f"Bearer {read_bearer()}"}
    if etag is not None:
        headers["If-None-Match"] = etag

    # A direct connection has no proxy or redirect handling.
    with closing(http.client.HTTPSConnection(HOST, PORT, timeout=SOCKET_TIMEOUT, context=context)) as connection:
        try:
            connection.connect()
            expired = Event()
            deadline = Timer(TRANSFER_TIMEOUT, _interrupt_transfer, args=(connection.sock, expired))
            deadline.daemon = True
            deadline.start()
            try:
                connection.request("GET", RESOURCE, headers=headers)
                with connection.getresponse() as response:
                    if response.status == 304:
                        if etag is None or response.getheader("ETag") != etag:
                            raise SyncError("El servidor devolvió 304 sin confirmar la revisión local.")
                        revision = None
                    elif response.status == 401:
                        raise SyncError("El servidor rechazó la credencial del puesto (401).")
                    elif response.status == 200:
                        revision = _save_snapshot(response, destination)
                    else:
                        raise SyncError(f"El servidor devolvió HTTP {response.status}.")
            finally:
                deadline.cancel()
            if expired.is_set():
                raise SyncError("Se agotó el tiempo para descargar el catálogo.")
            return revision
        except ssl.SSLError:
            raise SyncError("Falló la verificación TLS de Mostrador.") from None
        except (OSError, http.client.HTTPException):
            raise SyncError("No se pudo completar la descarga del catálogo.") from None


def _save_snapshot(response, destination: Path) -> str:
    tag = re.fullmatch(r'W/"([0-9a-f]{64})"', response.getheader("ETag", ""))
    if tag is None:
        raise SyncError("El servidor no entregó un ETag de catálogo válido.")
    media_type = response.getheader("Content-Type", "").partition(";")[0].strip().lower()
    if media_type != "application/json" or response.getheader("Content-Encoding", "identity").lower() != "identity":
        raise SyncError("El servidor no entregó el catálogo en el formato esperado.")
    length = response.getheader("Content-Length")
    if length is not None:
        if not re.fullmatch(r"[0-9]{1,10}", length) or int(length) > MAX_FILE_BYTES:
            raise SyncError("La descarga supera los 32 MiB o tiene un tamaño inválido.")
        length = int(length)

    received = 0
    with destination.open("wb") as output:
        while chunk := response.read1(min(64 * 1024, MAX_FILE_BYTES + 1 - received)):
            received += len(chunk)
            if received > MAX_FILE_BYTES:
                raise SyncError("La descarga supera los 32 MiB.")
            output.write(chunk)
    if length is not None and received != length:
        raise SyncError("La descarga del catálogo quedó incompleta.")
    return tag[1]


@contextmanager
def _sync_lock(directory: Path):
    if sys.platform != "win32":
        yield True
        return

    import msvcrt

    # Windows releases the lock when the handle closes, including after a process exit.
    with (directory / "sincronizacion.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno != errno.EACCES:
                raise
            yield False
        else:
            yield True


def sync_catalog(catalog: Catalog, ca_path: Path) -> SyncResult:
    with _sync_lock(catalog.path.parent) as acquired:
        if not acquired:
            return SyncResult.BUSY
        current = catalog.revision()
        if current is not None and current.profile != PROFILE:
            return SyncResult.OTHER_PROFILE
        etag = f'W/"{current.revision}"' if current is not None else None
        with tempfile.TemporaryDirectory(prefix="mostrador-catalogo-", ignore_cleanup_errors=True) as directory:
            path = Path(directory) / "catalogo.json"
            revision = _download(ca_path, etag, path)
            if revision is None:
                return SyncResult.CURRENT
            catalog.import_file(path, expected_profile=PROFILE, expected_revision=revision)
        # import_file returns after its transaction closes, even for identical content.
        return SyncResult.UPDATED


def prepare_transition(catalog: Catalog, ca_path: Path, backup_path: Path) -> Path:
    current = catalog.revision()
    if current is None or current.profile != TEST_PROFILE:
        raise SyncError(f"El cambio de perfil requiere una base {TEST_PROFILE}.")
    catalog.backup(backup_path, verify=True)
    with tempfile.NamedTemporaryFile(
        prefix="catalogo-aura-local-", suffix=".sqlite3", dir=catalog.path.parent, delete=False,
    ) as file:
        path = Path(file.name)
    try:
        if sync_catalog(Catalog(path), ca_path) is not SyncResult.UPDATED:
            raise SyncError("No se pudo preparar la base nueva. Volvé a intentar.")
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path
