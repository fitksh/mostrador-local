"""Ensayo del instalador NSIS compilado en Windows, con perfiles desechables."""

import argparse
import ctypes
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tkinter as tk
from contextlib import closing, contextmanager
from ctypes import wintypes
from datetime import date
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from mostrador.arca import StationStore
from mostrador.catalog import DATABASE_VERSION, Catalog, make_snapshot
from mostrador.checkout import CheckoutStore, SaleContext
from mostrador.drafts import OPERATIONS_VERSION, DraftCart, DraftStore
from mostrador import install_update as updater
from mostrador.release_signing import sign_release
from mostrador.ui import CounterWindow
from mostrador.updates import UPDATE_LOG_NAME, UpdateChannel, UpdateError


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def signed_channel(installer, directory, channel_dir, commit, version):
    directory.mkdir()
    package = directory / installer.name
    shutil.copyfile(installer, package)
    manifest = directory / "manifest.json"
    manifest.write_text(json.dumps({
        "schema": 1, "version": version, "tag": f"v{version}", "commit": commit,
        "platform": "windows-x64", "install_mode": "mostrador-nsis-v1",
        "installer": {"filename": package.name, "size": package.stat().st_size, "sha256": digest(package)},
    }), encoding="utf-8")
    key = Ed25519PrivateKey.generate()
    index = sign_release(manifest, key).read_bytes()
    channel_dir.mkdir()
    (channel_dir / "canal.json").write_text(json.dumps({
        "url": "https://127.0.0.1:1/", "public_key": key.public_key().public_bytes_raw().hex(),
    }), encoding="utf-8")
    channel = UpdateChannel(channel_dir, "0.99.0")
    untrusted = sign_release(manifest, Ed25519PrivateKey.generate()).read_bytes()
    with patch.object(channel, "blocks", return_value=iter([untrusted])):
        try:
            channel.check(refresh=True)
        except UpdateError:
            assert not (channel_dir / "preparadas").exists()
        else:
            raise AssertionError("El canal admitió una firma de otra clave")
    with patch.object(channel, "blocks", return_value=iter([index])):
        release = channel.check(refresh=True)
    with patch.object(channel, "blocks", return_value=iter([package.read_bytes()])):
        prepared = channel.download(release, lambda *_: None)
    assert digest(prepared) == digest(installer)
    return release


def run_installer(installer, root, *options):
    args = subprocess.list2cmdline([str(installer), "/S", *options])
    return subprocess.Popen(f"{args} /D={root}", executable=installer, cwd=root.parent)


def wait_until(condition, detail, timeout=20):
    deadline = monotonic() + timeout
    while monotonic() < deadline:
        if value := condition():
            return value
        sleep(0.1)
    raise AssertionError(detail)


def windows_for(executable):
    user = ctypes.WinDLL("user32")
    kernel = ctypes.WinDLL("kernel32")
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD),
    )
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    user.IsWindowVisible.argtypes = (wintypes.HWND,)
    user.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    result = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def visit(hwnd, _):
        pid = wintypes.DWORD()
        user.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if user.IsWindowVisible(hwnd) and (handle := kernel.OpenProcess(0x1000, False, pid)):
            try:
                path = ctypes.create_unicode_buffer(32768)
                size = wintypes.DWORD(len(path))
                if kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size)):
                    if Path(path.value) == executable:
                        result.append(hwnd)
            finally:
                kernel.CloseHandle(handle)
        return True

    user.EnumWindows(visit, 0)
    return result


def close_windows(executable):
    user = ctypes.WinDLL("user32")
    user.PostMessageW.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    def closed():
        windows = windows_for(executable)
        for hwnd in windows:
            user.PostMessageW(hwnd, 0x10, 0, 0)
        return not windows

    wait_until(closed, f"No se pudieron cerrar las ventanas de {executable.name}")


def wait_for_closed_installation(install):
    def unlocked():
        try:
            handle = updater.open_windows_file(install / "instalacion.lock", updater.GENERIC_WRITE, 0,
                                               updater.OPEN_ALWAYS)
        except OSError:
            return False
        updater.close_handle(handle)
        return True

    wait_until(unlocked, "El ejecutable todavía tiene la instalación abierta")


def seed_profile(profile, legacy, old_operations):
    data = profile / "datos"
    catalog = Catalog(data / "catalogo.sqlite3")
    product = {"id": 41, "name": "Galletas de prueba", "presentation": "Bolsa", "sale_unit": "unidad",
               "price_ars": 1250, "barcode": "000041", "active": True, "category_active": True}
    if legacy:
        product["plu"] = 41
        snapshot = make_snapshot("aura-local", "2026-12-08T16:00:00-03:00", [product])
    else:
        product.update(internal_code="dys-000041", sale_mode="unit", is_web_visible=False,
                       category={"id": 1, "name": "Prueba"}, legacy_plu_codes=[41], thumbnail_png=None)
        snapshot = make_snapshot(None, "2026-12-08T16:00:00-03:00", [product])
    source = profile / "catalogo-prueba.json"
    source.write_text(json.dumps(snapshot), encoding="utf-8")
    catalog.import_file(source)
    with closing(sqlite3.connect(catalog.path)) as db, db:
        db.execute("INSERT INTO label_queue VALUES (41, 'prueba', 1000, 3)")
        if legacy:
            for table in ("sales_product", "legacy_plu", "cart_favorite", "catalog_application", "label_dispatch"):
                db.execute(f"DROP TABLE {table}")
            db.execute("ALTER TABLE revision DROP COLUMN schema_version")
            db.execute("PRAGMA user_version = 2")
    operations = data / "operativa.sqlite3"
    drafts = DraftStore(operations)
    cart = DraftCart(drafts)
    cart.add_open(1, "Prueba", "1250", "Venta sin transmitir de TechPaez")
    context = SaleContext(*(UUID(int=i) for i in range(1, 5)), date(2026, 12, 8))
    checkout = CheckoutStore(drafts)
    sale = checkout.confirm(cart.order, context, Decimal("1500"), snapshot["revision"],
                            displayed_attempts=checkout.attempts(cart.order.id))
    if old_operations:
        with closing(sqlite3.connect(operations)) as db, db:
            db.execute("DROP TABLE catalog_report")
            db.execute("DROP TABLE IF EXISTS ticket_print")
            db.execute("PRAGMA user_version = 8")
    (profile / "etiquetas.json").write_text('{"encargado":true}', encoding="utf-8")
    (data / "balanza.json").write_text('{"puerto":"SIMULADO"}', encoding="utf-8")
    return catalog, operations, sale.operation_id


def verify_data(catalog, operations, operation_id, *, catalog_schema, operations_schema):
    for path, version in ((catalog.path, catalog_schema), (operations, operations_schema)):
        with closing(sqlite3.connect(path)) as db:
            assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
            assert db.execute("PRAGMA user_version").fetchone() == (version,)
    with closing(sqlite3.connect(catalog.path)) as db:
        assert db.execute("SELECT name, price_ars, barcode FROM product").fetchall() == [
            ("Galletas de prueba", 1250, "000041"),
        ]
        assert db.execute("SELECT product_id, copies FROM label_queue").fetchall() == [(41, 3)]
    with closing(sqlite3.connect(operations)) as db:
        assert db.execute("SELECT operation_id FROM local_sale").fetchall() == [(operation_id,)]
        assert db.execute("SELECT operation_id, state FROM sale_outbox").fetchall() == [(operation_id, "pending")]
    assert (catalog.path.parent.parent / "etiquetas.json").read_text() == '{"encargado":true}'
    assert (catalog.path.parent / "balanza.json").read_text() == '{"puerto":"SIMULADO"}'


def verify_sale_screen(catalog):
    root = tk.Tk()
    try:
        screen = CounterWindow(root, catalog)
        screen.open_cart()
        window = screen.cart_window
        window.query.set("000041")
        window.submit_search()
        assert window.title() == "Carrito · Mostral"
        assert window.cart.order.total == Decimal("1250")
        assert window.checkout_button.cget("text") == "Cobrar · F4"
    finally:
        root.destroy()


@contextmanager
def fixture(installer, root, previous, *, legacy, old_operations=True):
    data = root / "local"
    data.mkdir(parents=True)
    roaming = root / "roaming"
    roaming.mkdir()
    install = root / "instalacion"
    (root / "mostral-piloto.txt").touch()
    prefix = "Mostrador Local" if legacy else "Mostral"
    profile = data / prefix
    app = install / "app"
    with patch.dict(os.environ, {"LOCALAPPDATA": str(data), "APPDATA": str(roaming),
                                "MOSTRAL_PILOT_ROOT": str(root), "NO_PROXY": "127.0.0.1"}):
        assert run_installer(installer, install).wait(timeout=45) == 0
        assert app.resolve().is_relative_to(root.resolve()) and not app.is_junction()
        shutil.rmtree(app)
        shutil.copytree(previous, app)
        try:
            yield install, profile, seed_profile(profile, legacy, old_operations)
        finally:
            for exe in ("Mostral.exe", "MostradorLocal.exe"):
                close_windows(app / exe)
            wait_for_closed_installation(install)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installer", type=Path, required=True)
    parser.add_argument("--legacy", type=Path, required=True)
    parser.add_argument("--previous", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--commit", required=True)
    parser.add_argument("--version", default="0.99.1")
    args = parser.parse_args()
    if StationStore().read() is not None:
        raise SystemExit("Usá una cuenta de prueba sin credenciales de puesto ARCA.")
    installer = args.installer.resolve(strict=True)
    with TemporaryDirectory(prefix="most29-", dir=args.work.resolve(strict=True)) as directory:
        work = Path(directory)
        with fixture(installer, work / "legacy", args.legacy, legacy=True) as (install, profile, seeded):
            release = signed_channel(installer, work / "firma", profile / "actualizaciones", args.commit, args.version)
            print("Firma rechazada con clave ajena y paquete descargado con la clave de ensayo.", flush=True)
            processes = []
            real_launch = updater.start_external_process

            def capture(*args, **kwargs):
                process = real_launch(*args, **kwargs)
                processes.append(process)
                return process

            with patch.object(updater, "start_external_process", side_effect=capture):
                updater.launch_update(install, seeded[0], profile / "actualizaciones", release, "0.5.3")
            assert processes[0].wait(timeout=55) == 0, (install / "actualizacion.log").read_bytes()
            wait_until(lambda: windows_for(install / "app/Mostral.exe"), "No abrió Mostral desde el instalador")
            assert (install / "app/MostradorLocal.exe").is_file()
            verify_data(*seeded, catalog_schema=DATABASE_VERSION, operations_schema=OPERATIONS_VERSION)
            log = (profile / "actualizaciones" / UPDATE_LOG_NAME).read_text(encoding="utf-8")
            assert f"Descarga de {args.version} verificada" in log
            assert f"El instalador de {args.version} confirmó que recibió el control" in log
            print(f"Mostrador Local 0.5.3 a piloto: catálogo 2 a {DATABASE_VERSION}, "
                  f"operativa 8 a {OPERATIONS_VERSION}, venta y 3 etiquetas intactas.")

        for mode in ("modern", "cut", "failed"):
            with fixture(installer, work / mode, args.previous, legacy=False,
                         old_operations=mode != "failed") as (install, profile, seeded):
                channel = profile / "actualizaciones"
                channel.mkdir()
                (channel / "canal.json").write_text('{"url":"https://127.0.0.1:1/","public_key":"' + "00" * 32 + '"}')
                app = install / "app/Mostral.exe"
                before = [digest(path) for path in (app, seeded[0].path, seeded[1])]
                pause = install / "pausar-antes-del-reinicio"
                if mode != "modern":
                    pause.touch()
                process = run_installer(installer, install)
                if mode == "modern":
                    assert process.wait(timeout=55) == 0, (install / "actualizacion.log").read_bytes()
                    wait_until(lambda: windows_for(app), "No abrió el binario piloto")
                    verify_data(*seeded, catalog_schema=DATABASE_VERSION, operations_schema=OPERATIONS_VERSION)
                    close_windows(app)
                    wait_for_closed_installation(install)
                    verify_sale_screen(seeded[0])
                    print("Perfil Mostral: actualización y arranque del binario. En Tk, Carrito, escaneo y Cobrar visibles.")
                    app.parent.rename(install / "app-piloto-archivada")
                    (install / "actualizacion-confirmada/anterior").rename(app.parent)
                    previous = subprocess.Popen([app], cwd=install)
                    try:
                        wait_until(lambda: windows_for(app), "La versión anterior no abre los datos posteriores al piloto")
                        verify_data(*seeded, catalog_schema=DATABASE_VERSION, operations_schema=OPERATIONS_VERSION)
                        assert DraftStore(seeded[1]).active().total == Decimal("1250")
                    finally:
                        close_windows(app)
                        previous.wait(timeout=10)
                    print("Reversión compatible: versión anterior con bases vigentes y borrador posterior al piloto.")
                    continue
                pending = install / "actualizacion-pendiente"
                wait_until(lambda: (pending / "anterior/Mostral.exe").is_file() and app.is_file(),
                           "El instalador no llegó al reemplazo", timeout=45)
                if mode == "cut":
                    process.kill()
                    process.wait(timeout=10)
                    pause.unlink()
                    assert run_installer(installer, install, "/MOSTRADOR-RECOVER").wait(timeout=45) == 0
                    assert run_installer(installer, install, "/MOSTRADOR-RECOVER").wait(timeout=45) == 0
                else:
                    with closing(sqlite3.connect(seeded[1])) as db, db:
                        db.execute("PRAGMA user_version = 999")
                    assert process.wait(timeout=70) == 2, (install / "actualizacion.log").read_bytes()
                    wait_until(lambda: windows_for(app), "No volvió a abrir el binario anterior")
                    close_windows(app)
                    wait_for_closed_installation(install)
                assert not pending.exists()
                assert [digest(path) for path in (app, seeded[0].path, seeded[1])] == before
                verify_data(*seeded, catalog_schema=DATABASE_VERSION,
                            operations_schema=OPERATIONS_VERSION if mode == "failed" else 8)
                if mode == "cut":
                    previous = subprocess.Popen([app], cwd=install)
                    try:
                        wait_until(lambda: windows_for(app), "El binario anterior no abre la base restaurada")
                    finally:
                        close_windows(app)
                        previous.wait(timeout=10)
                print(f"{mode}: binario y dos bases repuestos con hashes idénticos, cola y etiquetas intactas.")
    print(f"{installer.name} SHA-256 {digest(installer)}")


if __name__ == "__main__":
    if sys.platform != "win32":
        raise SystemExit("El ensayo requiere Windows.")
    main()
