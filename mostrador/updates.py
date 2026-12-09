"""Consulta y preparación de instaladores firmados para Windows x64."""

import base64
import hashlib
import json
import os
import re
import shutil
import ssl
import sys
from contextlib import contextmanager
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import monotonic, time
from urllib.parse import urlsplit, urlunsplit
from urllib.request import HTTPRedirectHandler, HTTPSHandler, Request, build_opener

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from mostrador.branding import APP_NAME
from mostrador.update_log import describe, record

CONFIG_NAME = "canal.json"
CA_NAME = "canal-ca.crt"
INDEX_NAME = "latest.json"
CACHE_NAME = "ultimo-manifiesto.json"
CACHE_AGE = 60 * 60
PAGES_URL = "https://fitksh.github.io/mostrador-local/"
PRODUCTION_CHANNEL_PATH = "estable"
PRODUCTION_CHANNEL_URL = f"{PAGES_URL}{PRODUCTION_CHANNEL_PATH}/"
PRODUCTION_PUBLIC_KEY = "ce39b36fc549bc9844db5132e87a68a9504b23f0c9636e03ce53008dadb05c60"
MANIFEST_LIMIT = 16 * 1024
INDEX_LIMIT = 32 * 1024
INSTALLER_LIMIT = 128 * 1024 * 1024
INSTALL_MODE = "mostrador-nsis-v1"
BLOCK_SIZE = 256 * 1024
# El prefijo de firma es parte del protocolo de los clientes ya instalados.
SIGNATURE_CONTEXT = b"Mostrador Local Windows update v1\x00"
# Carpeta corta por instalador: la huella completa se sigue verificando, pero la ruta
# no debe acercarse al límite MAX_PATH de Windows en perfiles con rutas largas.
PREPARED_DIR = "preparadas"
PREPARED_ID_LENGTH = 16
STABLE_VERSION = re.compile(r"(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})")


class UpdateError(ValueError):
    """Error en el canal o en el instalador recibido."""


def prepared_path(directory: Path, release: "Release") -> Path:
    return directory / PREPARED_DIR / release.sha256[:PREPARED_ID_LENGTH] / release.filename


def version_key(value: str) -> tuple[int, int, int]:
    match = STABLE_VERSION.fullmatch(value) if isinstance(value, str) else None
    if not match:
        raise UpdateError("El canal requiere una versión estable MAJOR.MINOR.PATCH.")
    major, minor, patch = match.groups()
    return int(major), int(minor), int(patch)


def installed_version() -> str | None:
    if not getattr(sys, "frozen", False):
        return None
    version = Path(__file__).with_name("app-version.txt").read_text(encoding="ascii").strip()
    version_key(version)
    return version


def json_object(data: bytes) -> dict:
    try:
        value = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise UpdateError("El archivo del canal no es un JSON válido.") from exc
    if not isinstance(value, dict):
        raise UpdateError("El archivo del canal debe contener un objeto JSON.")
    return value


@contextmanager
def staged_file(destination: Path, suffix: str):
    temporary = NamedTemporaryFile(dir=destination.parent, suffix=suffix, delete=False)
    staged = Path(temporary.name)
    try:
        with temporary:
            yield temporary
        os.replace(staged, destination)
    finally:
        staged.unlink(missing_ok=True)


@dataclass(frozen=True)
class Release:
    version: str
    filename: str
    size: int
    sha256: str
    notes: str
    install_mode: str | None = None

    @classmethod
    def from_manifest(cls, data: bytes) -> "Release":
        if len(data) > MANIFEST_LIMIT:
            raise UpdateError("El manifiesto supera el límite permitido.")
        manifest = json_object(data)
        version = manifest.get("version")
        version_key(version)
        filenames = (f"{APP_NAME}-{version}-windows-x64.exe", f"MostradorLocal-{version}-windows-x64.exe")
        asset = manifest.get("installer")
        notes = manifest.get("notes", "")
        commit = manifest.get("commit")
        if (
            type(manifest.get("schema")) is not int
            or manifest["schema"] != 1
            or manifest.get("tag") != f"v{version}"
            or manifest.get("platform") != "windows-x64"
            or not isinstance(commit, str)
            or not re.fullmatch("[a-f0-9]{40}", commit)
            or not isinstance(asset, dict)
            or asset.get("filename") not in filenames
            or type(asset.get("size")) is not int
            or not 0 < asset["size"] <= INSTALLER_LIMIT
            or not isinstance(asset.get("sha256"), str)
            or not re.fullmatch("[a-f0-9]{64}", asset["sha256"])
            or not isinstance(notes, str)
            or len(notes) > 2000
        ):
            raise UpdateError("El manifiesto tiene datos incompatibles o incompletos.")
        mode = manifest.get("install_mode")
        return cls(version, asset["filename"], asset["size"], asset["sha256"], notes, mode if mode == INSTALL_MODE else None)

    def matches(self, path: Path) -> bool:
        try:
            with path.open("rb") as binary:
                return os.fstat(binary.fileno()).st_size == self.size and (
                    hashlib.file_digest(binary, "sha256").hexdigest() == self.sha256
                )
        except FileNotFoundError:
            return False


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def verify_signed_index(data: bytes, key: Ed25519PublicKey) -> Release:
    if len(data) > INDEX_LIMIT:
        raise UpdateError("El índice supera el límite permitido.")
    envelope = json_object(data)
    try:
        manifest = base64.b64decode(envelope["manifest"], validate=True)
        signature = base64.b64decode(envelope["signature"], validate=True)
        key.verify(signature, SIGNATURE_CONTEXT + manifest)
    except (KeyError, TypeError, ValueError, InvalidSignature) as exc:
        raise UpdateError("La firma del manifiesto no es válida.") from exc
    return Release.from_manifest(manifest)


class UpdateChannel:
    def __init__(self, directory: Path, current_version: str):
        self.directory = directory
        self.current_version = version_key(current_version)
        try:
            with (directory / CONFIG_NAME).open("rb") as config_file:
                data = config_file.read(8193)
        except FileNotFoundError:
            config = {"url": PRODUCTION_CHANNEL_URL, "public_key": PRODUCTION_PUBLIC_KEY}
        else:
            if len(data) > 8192:
                raise UpdateError("El archivo canal.json supera el límite permitido.")
            config = json_object(data)
        try:
            url = config["url"]
            location = urlsplit(url)
            if (
                not isinstance(url, str)
                or not url.isascii()
                or any(char.isspace() for char in url)
                or location.scheme != "https"
                or not location.hostname
                or location.username is not None
                or location.query
                or location.fragment
                or "\\" in url
            ):
                raise ValueError("Se requiere una URL HTTPS directa.")
            self.base_url = urlunsplit(("https", location.netloc, location.path.rstrip("/") + "/", "", ""))
            official = self.base_url in (PAGES_URL, PRODUCTION_CHANNEL_URL)
            if official:
                self.base_url = PRODUCTION_CHANNEL_URL
            public_key = PRODUCTION_PUBLIC_KEY if official else config["public_key"]
            self.key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key))
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise UpdateError("Revisá el archivo canal.json y la clave pública del canal.") from exc

        ca = directory / CA_NAME
        context = ssl.create_default_context(cafile=str(ca) if not official and ca.is_file() else None)
        self.opener = build_opener(HTTPSHandler(context=context), NoRedirect())

    def verify_index(self, data: bytes) -> Release:
        return verify_signed_index(data, self.key)

    def blocks(self, name: str, limit: int, seconds: int):
        deadline = monotonic() + seconds
        received = 0
        headers = {"Accept-Encoding": "identity"}
        if name == INDEX_NAME:
            headers["Cache-Control"] = "no-cache"
        request = Request(self.base_url + name, headers=headers)
        with self.opener.open(request, timeout=5) as response:
            if response.status != 200:
                raise UpdateError("El servidor devolvió una respuesta inesperada.")
            while block := response.read1(min(BLOCK_SIZE, limit - received + 1)):
                received += len(block)
                if received > limit:
                    raise UpdateError("La descarga supera el tamaño permitido.")
                if monotonic() > deadline:
                    raise TimeoutError("La descarga excedió el tiempo disponible.")
                yield block

    def check(self, *, refresh: bool = False) -> Release | None:
        cache = self.directory / CACHE_NAME
        try:
            fresh = 0 <= time() - cache.stat().st_mtime < CACHE_AGE
            with cache.open("rb") as file:
                previous = self.verify_index(file.read(INDEX_LIMIT + 1))
        except (OSError, UpdateError):
            previous = None
            fresh = False

        if previous and fresh and not refresh:
            return previous if version_key(previous.version) > self.current_version else None

        for attempt in range(2):
            try:
                data = b"".join(self.blocks(INDEX_NAME, INDEX_LIMIT, 12))
                break
            except (OSError, HTTPException) as exc:
                if attempt == 1:
                    record(self.directory, f"consulta fallida: {type(exc).__name__}: {exc}")
                    raise UpdateError("No se pudo consultar el canal de actualizaciones.") from exc
        release = self.verify_index(data)
        version = version_key(release.version)
        if previous and (version < version_key(previous.version) or (
            version == version_key(previous.version) and release != previous
        )):
            record(self.directory, f"canal rechazado: ofrece {release.version} y antes ofrecía {previous.version}")
            raise UpdateError("El canal devolvió una versión anterior o cambió un lanzamiento publicado.")
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            with staged_file(cache, ".tmp") as temporary:
                temporary.write(data)
        except OSError:
            # The authenticated response is usable even when Windows cannot save the cache.
            pass
        installed = ".".join(map(str, self.current_version))
        if version > self.current_version:
            record(self.directory, f"consulta: instalada {installed}, disponible {release.version}")
            return release
        record(self.directory, f"consulta: instalada {installed}, al día ({release.version} en el canal)")
        return None

    def download(self, release: Release, progress) -> Path:
        if version_key(release.version) <= self.current_version:
            raise UpdateError("Solo se puede preparar una versión superior a la instalada.")
        destination = prepared_path(self.directory, release)
        folder = destination.parent
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            record(self.directory, f"descarga {release.version}: no se pudo crear {folder}: {describe(exc)}")
            raise UpdateError("No se pudo preparar la carpeta del instalador.") from exc
        if release.matches(destination):
            record(self.directory, f"descarga {release.version}: ya estaba preparada y verificada")
            return destination
        if shutil.disk_usage(folder).free < release.size:
            record(self.directory, f"descarga {release.version}: sin espacio para {release.size} bytes")
            raise UpdateError("No hay espacio suficiente para descargar el instalador.")
        record(self.directory, f"descarga {release.version}: inicio, {release.size} bytes en {destination}")

        received = 0
        checksum = hashlib.sha256()
        try:
            with staged_file(destination, ".part") as temporary:
                for block in self.blocks(f"v{release.version}/{release.filename}", release.size, 180):
                    temporary.write(block)
                    checksum.update(block)
                    received += len(block)
                    progress(received, release.size)
                if received != release.size or checksum.hexdigest() != release.sha256:
                    record(self.directory, f"descarga {release.version}: {received} bytes recibidos, "
                                           "tamaño o huella distintos del manifiesto")
                    raise UpdateError("El tamaño o la huella del instalador no coincide con el manifiesto.")
        except (OSError, HTTPException) as exc:
            record(self.directory, f"descarga {release.version}: fallida tras {received} bytes: {describe(exc)}")
            raise UpdateError("No se pudo guardar el instalador completo.") from exc
        record(self.directory, f"descarga {release.version}: verificada SHA-256 {release.sha256}")
        return destination
