"""Entrega de un instalador verificado al actualizador de Windows."""

import ctypes
import hashlib
import os
import sqlite3
import subprocess
import sys
import time
from ctypes import wintypes
from pathlib import Path
from tempfile import mkdtemp
from uuid import uuid4

from mostrador.branding import APP_EXE, LEGACY_EXE
from mostrador.catalog import Catalog, CatalogError
from mostrador.updates import INSTALL_MODE, Release, UpdateError, log_update, update_error_code, version_key
from mostrador.windows_process import start_external_process


GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
FILE_SHARE_READ = 1
OPEN_EXISTING, OPEN_ALWAYS = 3, 4
PENDING_UPDATE = "actualizacion-pendiente"


def installation_root() -> Path | None:
    if sys.platform != "win32" or not getattr(sys, "frozen", False):
        return None
    executable = Path(sys.executable).resolve()
    root = executable.parent.parent
    if executable.name in (APP_EXE, LEGACY_EXE) and executable.parent.name == "app" and (root / "Uninstall.exe").is_file():
        return root
    return None


def open_windows_file(path: Path, access: int, share: int, disposition: int):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create_file = kernel.CreateFileW
    create_file.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    create_file.restype = wintypes.HANDLE
    handle = create_file(str(path), access, share, None, disposition, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def hold_installation(root: Path, *, checking_startup: bool = False) -> None:
    guard = None if checking_startup else open_windows_file(
        root / "actualizar.lock", GENERIC_READ | GENERIC_WRITE, 0, OPEN_ALWAYS,
    )
    try:
        if not checking_startup and (root / PENDING_UPDATE).exists():
            raise UpdateError("Hay una actualización interrumpida. Usá el instalador con /MOSTRADOR-RECOVER para reponer el puesto.")
        # Windows closes this handle at process exit, after Tk and worker threads stop.
        open_windows_file(root / "instalacion.lock", GENERIC_READ | GENERIC_WRITE, 0, OPEN_ALWAYS)
    finally:
        if guard is not None:
            close_handle(guard)


def wait_for_update_commit(root: Path) -> None:
    deadline = time.monotonic() + 15
    while True:
        try:
            guard = open_windows_file(root / "actualizar.lock", GENERIC_READ | GENERIC_WRITE, 0, OPEN_ALWAYS)
        except OSError as exc:
            if exc.winerror != 32 or time.monotonic() >= deadline:
                raise
            time.sleep(0.1)
        else:
            close_handle(guard)
            if (root / PENDING_UPDATE).exists():
                raise UpdateError("El instalador no confirmó la actualización.")
            return


def close_handle(handle) -> None:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle(handle)


def open_startup_event(name: str):
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.OpenEventW.restype = wintypes.HANDLE
    handle = kernel.OpenEventW(2, False, name)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    return handle


def signal_startup(handle) -> None:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.SetEvent.argtypes = [wintypes.HANDLE]
    if not kernel.SetEvent(handle):
        raise ctypes.WinError(ctypes.get_last_error())


def handoff(root: Path, installer: Path) -> None:
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateEventW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.BOOL, wintypes.LPCWSTR]
    kernel.CreateEventW.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    name = f"Local\\Mostral-actualizacion-{uuid4().hex}"
    event = kernel.CreateEventW(None, True, False, name)
    if not event:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # NSIS requires an unquoted /D argument at the end, including paths with spaces.
        args = subprocess.list2cmdline([str(installer), "/S", "/MOSTRADOR-UPDATE", f"/HANDOFF={name}"])
        environment = {**os.environ, "PYINSTALLER_RESET_ENVIRONMENT": "1"}
        start_external_process(f"{args} /D={root}", executable=installer, cwd=root, env=environment)
        if kernel.WaitForSingleObject(event, 5000) != 0:
            raise UpdateError("El instalador no confirmó el inicio. Mostral sigue abierto.")
    finally:
        kernel.CloseHandle(event)


def launch_update(root: Path, catalog: Catalog, directory: Path, release: Release, version: str) -> None:
    if release.install_mode != INSTALL_MODE or version_key(release.version) <= version_key(version):
        raise UpdateError("El paquete no admite la instalación desde Mostral.")
    log_update(directory, "Instalación solicitada: %s a %s.", version, release.version)
    try:
        _launch_verified_installer(root, catalog, directory, release, version)
    except UpdateError as exc:
        log_update(directory, "Instalación de %s detenida: %s (%s).",
                   release.version, str(exc), update_error_code(exc))
        raise
    log_update(directory, "El instalador de %s confirmó que recibió el control.", release.version)


def _launch_verified_installer(root: Path, catalog: Catalog, directory: Path, release: Release, version: str) -> None:
    import msvcrt

    path = release.prepared_path(directory)
    # Read sharing prevents writes or replacement until Windows opens the verified file.
    try:
        handle = open_windows_file(path, GENERIC_READ, FILE_SHARE_READ, OPEN_EXISTING)
        try:
            descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
        except OSError:
            close_handle(handle)
            raise
    except OSError as exc:
        raise UpdateError("No se pudo abrir el instalador preparado. Volvé a descargarlo.") from exc
    with os.fdopen(descriptor, "rb") as binary:
        try:
            matches = os.fstat(binary.fileno()).st_size == release.size and (
                hashlib.file_digest(binary, "sha256").hexdigest() == release.sha256
            )
        except OSError as exc:
            raise UpdateError("No se pudo leer el instalador preparado. Volvé a descargarlo.") from exc
        if not matches:
            raise UpdateError("El instalador cambió desde la descarga. Volvé a descargarlo.")

        try:
            backups = directory / "respaldos"
            backups.mkdir(exist_ok=True)
            backup = Path(mkdtemp(prefix=f"{version}-a-{release.version}-", dir=backups))
            catalog.backup(backup / "catalogo.sqlite3", verify=True)
        except (CatalogError, OSError, sqlite3.Error) as exc:
            raise UpdateError("No se pudo verificar el respaldo del catálogo.") from exc

        try:
            handoff(root, path)
        except OSError as exc:
            raise UpdateError("No se pudo iniciar el instalador.") from exc
