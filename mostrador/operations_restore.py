"""Recuperación al arrancar, antes de abrir ventanas o iniciar envíos."""
import gzip
import json
import sqlite3
import zlib
from contextlib import closing
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from tkinter import filedialog, messagebox
from uuid import UUID, uuid4

from mostrador.arca import ARCA_CA_FILENAME, ArcaClient, StationStore
from mostrador.credentials import CredentialError
from mostrador.drafts import DraftStore, DraftError, OPERATIONS_VERSION, RecoveryRequired, marker
from mostrador.operations_backup import BACKUPS, MAX_SIZE, MAX_SQLITE, sequences, verify

TITLE = "Recuperar la base operativa"
REQUEST = "restaurar.al.iniciar"


def _schema(db):
    objects = db.execute("""SELECT type, name, sql FROM sqlite_schema
                            WHERE name NOT LIKE 'sqlite_%' AND name <> 'backup_station'""").fetchall()
    result = {}
    for kind, name, sql in objects:
        if kind == "table":
            # Las columnas agregadas por migración pueden tener otro orden físico.
            sql = set(db.execute("SELECT name,type,pk FROM pragma_table_info(?)", (name,)))
        result[kind, name] = sql
    return result


def _unpack(source, candidate, station):
    with source.open("rb") as stream:
        header = json.loads(stream.readline(512 * 1024))
        data = stream.read(MAX_SIZE + 1)
    if (not station or header["station_id"] != station or header["version"] not in (12, 13, OPERATIONS_VERSION)
            or len(data) > MAX_SIZE or sha256(data).hexdigest() != header["gzip_sha256"]):
        raise ValueError
    with gzip.GzipFile(fileobj=BytesIO(data)) as stream, candidate.open("xb") as output:
        while block := stream.read(1024 * 1024):
            if output.tell() + len(block) > MAX_SQLITE:
                raise ValueError
            output.write(block)
    reference = DraftStore(candidate.with_name("reference.db"))
    with closing(reference.connect()) as clean, closing(sqlite3.connect(candidate)) as db, db:
        verify(db, header["version"])
        expected = _schema(clean)
        if header["version"] < 14:
            del expected["table", "qr_attempt"]
        if header["version"] == 12:
            del expected["table", "recovery_shift"]
            del expected["table", "recovery_command"], expected["table", "recovery_person"]
            expected["table", "credit_account"].remove(("creation_id", "TEXT", 0))
        if (_schema(db) != expected
                or db.execute("SELECT id FROM backup_station").fetchall() != [(station,)]
                or db.execute("SELECT 1 FROM local_sale WHERE station_id<>? LIMIT 1", (station,)).fetchone()
                or sequences(db, station) != header["sequences"]):
            raise ValueError
        db.execute("DROP TABLE backup_station")
        # Aun un pendiente sin intentos en esta foto pudo haberse enviado después.
        # El sincronizador debe consultar primero, con el UUID y contenido originales.
        db.execute("UPDATE sale_outbox SET attempts=1 WHERE state='pending' AND attempts=0")
        db.execute("UPDATE credit_operation SET attempts=1 WHERE received_at IS NULL AND attempts=0 "
                   "AND json_type(command,'$.customer_id')='integer'")


def replace_operations(path, source, station):
    if station:
        station = str(UUID(station))
    with TemporaryDirectory(dir=path.parent) as directory:
        candidate = Path(directory) / "candidate.db"
        if source is not None:
            _unpack(source, candidate, station)
        fresh = DraftStore(candidate)
        local = {}
        if station and path.exists():
            try:
                with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)) as old:
                    local = sequences(old, station)
            except sqlite3.DatabaseError:
                pass  # La base dañada se conserva completa.
        with closing(fresh.connect()) as db, db:
            db.execute("INSERT OR REPLACE INTO recovery VALUES (1, ?)", (station,))
            db.execute("UPDATE sequence_floor SET checked=0")
            db.executemany("""INSERT INTO sequence_floor VALUES (?, ?, ?, 0)
                              ON CONFLICT(station_id, shift_id) DO UPDATE SET seq=max(seq,excluded.seq)""",
                           [(station, shift, seq) for shift, seq in local.items()])
        archive = path.with_name("operativa-anterior-" + uuid4().hex)
        archive.mkdir()
        marker(path).write_text(station or "", encoding="ascii")
        moved = []
        try:
            for file in (path, *(Path(str(path) + ext) for ext in ("-wal", "-shm", "-journal")),
                         path.with_name("operativa.copia.json")):
                if file.exists():
                    file.rename(archive / file.name)
                    moved.append(file)
            candidate.rename(path)
        except OSError:
            for file in reversed(moved):
                (archive / file.name).rename(file)
            raise
        return archive


def open_operations(root, path, *, checking=False):
    request = path.with_name(REQUEST)
    try:
        store = DraftStore(path)
    except (RecoveryRequired, sqlite3.DatabaseError) as error:
        if getattr(error, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED,
                                                       sqlite3.SQLITE_READONLY, sqlite3.SQLITE_FULL):
            raise
        store = None
    if checking or (store and not request.exists()):
        return store
    request.unlink(missing_ok=True)
    if store:
        restore = True
    else:
        restore = messagebox.askyesnocancel(TITLE,
            "Falta la base operativa o está dañada. Se conservará el archivo anterior si existe.\n\n"
            "Sí para restaurar una copia de ArcaDyS. No para empezar de nuevo. Cancelar para salir.",
            parent=root)
        if restore is None:
            return None
    source = None
    if restore:
        selected = filedialog.askopenfilename(parent=root, title=TITLE, filetypes=[("Copia de Mostral", "*.mostral")])
        if not selected:
            return store
        source = Path(selected)
    action = "restaurar la copia" if restore else "empezar de nuevo sin los pedidos anteriores"
    if not messagebox.askyesno(TITLE,
            f"¿Confirmás {action}? Los cambios que falten se deben conciliar antes de cobrar. "
            "No vuelvas a cargar ventas ni cobros. Vas a necesitar conexión para verificar la numeración.",
            default=messagebox.NO, parent=root):
        return store
    try:
        station = marker(path).read_text(encoding="ascii") if marker(path).exists() else ""
        if restore and not station:
            configured = StationStore().read()
            if configured is None:
                raise ValueError
            client = ArcaClient(configured, path.parent.parent / ARCA_CA_FILENAME)
            station = client.request("GET", BACKUPS, 200)["station_id"]
        archive = replace_operations(path, source, station)
    except (ValueError, OSError, KeyError, TypeError, AttributeError, EOFError, RecursionError,
            CredentialError, DraftError, sqlite3.Error, zlib.error):
        messagebox.showerror(TITLE, "No se pudo recuperar. Revisá el archivo, la versión de Mostral, "
                             "el puesto configurado y la conexión con ArcaDyS.", parent=root)
        return None
    messagebox.showinfo(TITLE, f"Revisá las operaciones antes de cobrar. Archivos anteriores en {archive}", parent=root)
    return DraftStore(path)
