"""Copia operativa del puesto. No incluir rutas, pedidos ni errores del servidor en avisos."""
import gzip
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from time import monotonic, time
from uuid import UUID

from mostrador.arca import POS_PREFIX, ArcaError, ArcaProblem, _timestamp
from mostrador.branding import OPERATIONS_FILENAME
from mostrador.drafts import OPERATIONS_VERSION, marker

BACKUPS = POS_PREFIX + "backups"
MAX_SIZE = 32 * 1024 * 1024
MAX_SQLITE = 256 * 1024 * 1024
BA = timezone(timedelta(hours=-3), "America/Argentina/Buenos_Aires")


def remember_session(store, session):
    info = session.info
    station = str(info.station_id)
    with closing(store.connect()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        recovery = db.execute("SELECT station_id FROM recovery").fetchone()
        if recovery and recovery[0] and recovery[0] != station:
            raise ValueError("La base recuperada pertenece a otro puesto.")
        if recovery and not recovery[0]:
            db.execute("UPDATE recovery SET station_id=?", (station,))
        db.execute("""INSERT INTO operator_name VALUES (?, ?) ON CONFLICT(id)
                      DO UPDATE SET name=excluded.name WHERE name<>excluded.name""",
                   (str(info.operator_id), session.operator))
        if info.active_cash_shift and info.cash_register_id:
            shift = info.active_cash_shift
            db.execute("INSERT OR IGNORE INTO recovery_shift VALUES (?, ?, ?, ?)",
                       (str(shift.shift_id), str(info.cash_register_id), shift.business_date.isoformat(),
                        shift.opened_at.isoformat()))
        if info.active_cash_shift and info.last_sale_seq is not None:
            db.execute("""INSERT INTO sequence_floor VALUES (?, ?, ?, 1)
                          ON CONFLICT(station_id, shift_id) DO UPDATE SET seq=max(seq,excluded.seq), checked=1
                          WHERE checked=0 OR seq<excluded.seq""",
                       (station, str(info.active_cash_shift.shift_id), info.last_sale_seq))
    if store.path.name == OPERATIONS_FILENAME and marker(store.path).read_text() != station:
        marker(store.path).write_text(station, encoding="ascii")


def sequences(db, station):
    return dict(db.execute("""
        SELECT shift, max(seq) FROM (
            SELECT shift_id AS shift, station_sale_seq AS seq FROM local_sale WHERE station_id=?1
            UNION ALL SELECT shift_id, seq FROM sequence_floor WHERE station_id=?1
            UNION ALL SELECT json_extract(command,'$.shift_id'), json_extract(command,'$.station_sale_seq')
                FROM credit_operation WHERE kind='sale' AND json_extract(command,'$.station_id')=?1
        ) GROUP BY shift
    """, (station,)))


def verify(db, version=OPERATIONS_VERSION):
    db.execute("PRAGMA trusted_schema=OFF")
    if (db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
            or db.execute("PRAGMA foreign_key_check").fetchone()
            or db.execute("PRAGMA user_version").fetchone()[0] != version):
        raise ValueError


def snapshot(store, station):
    with TemporaryDirectory(dir=store.path.parent) as directory:
        path = Path(directory) / "snapshot.db"
        with closing(store.connect()) as source, closing(sqlite3.connect(path)) as copy:
            deadline = monotonic() + 30

            def check_time(*_):
                if monotonic() > deadline:
                    raise TimeoutError

            source.backup(copy, pages=128, progress=check_time)
            if copy.execute("SELECT 1 FROM local_sale WHERE station_id<>? LIMIT 1", (station,)).fetchone():
                raise ValueError
            copy.execute("CREATE TABLE backup_station (id TEXT PRIMARY KEY)")
            copy.execute("INSERT INTO backup_station VALUES (?)", (station,))
            copy.commit()
            verify(copy)
            seq = sequences(copy, station)
        if path.stat().st_size > MAX_SQLITE:
            raise ValueError
        data = gzip.compress(path.read_bytes(), compresslevel=5, mtime=0)
        header = json.dumps(dict(station_id=station, version=OPERATIONS_VERSION, sequences=seq,
                                 gzip_sha256=sha256(data).hexdigest())).encode()
        if len(header) >= 512 * 1024 or len(header) + 1 + len(data) > MAX_SIZE:
            raise ValueError
        return header + b"\n" + data


def _signature(path):
    # También detectar cambios mientras la copia está viajando.
    wal = Path(str(path) + "-wal")
    return [path.stat().st_mtime_ns, path.stat().st_size, wal.stat().st_mtime_ns if wal.exists() else 0]


class BackupWorker:
    def __init__(self, store):
        self.store = store
        self.state = store.path.with_name("operativa.copia.json")
        self.thread = None
        self.next_try = 0
        self.problem = ""
        self.dirty_since = self.last = self.signature = self.saved_at = None
        try:
            record = json.loads(self.state.read_text(encoding="ascii"))
            last = float(record["last"])
            datetime.fromtimestamp(last, BA)
            self.saved_at = float(record["saved_at"])
            self.last = last
            self.signature = record["signature"]
        except (OSError, KeyError, ValueError, TypeError, OverflowError):
            pass

    def tick(self, client, *, closing_app=False):
        if self.thread and self.thread.is_alive():
            if not closing_app:
                return
        elif not closing_app and monotonic() < self.next_try:
            return
        self.next_try = monotonic() + 15
        previous = self.thread

        def run():
            if previous:
                previous.join()
            try:
                self.backup(client, closing_app)
            except ArcaError as error:
                self.problem = ("Actualizá ArcaDyS para guardar copias." if error.problem is ArcaProblem.ROUTE
                                else "Copia pendiente. " + error.problem.value)
                self.next_try = monotonic() + 60
            except (OSError, ValueError, sqlite3.Error, TypeError, KeyError, AttributeError):
                self.problem = "No se pudo verificar o guardar la copia del puesto."
                self.next_try = monotonic() + 60

        self.thread = Thread(target=run, name="mostral-copia", daemon=not closing_app)
        self.thread.start()

    def backup(self, client, force=False):
        path = self.store.path
        signature = _signature(path)
        if signature == self.signature:
            self.dirty_since = None
            return
        now = time()
        if self.dirty_since is None:
            self.dirty_since = min(now, signature[0] / 1e9)
        if not client or (not force and self.saved_at and 0 <= now - self.saved_at < 300):
            return
        station = str(UUID(client.request("GET", BACKUPS, 200)["station_id"]))
        known = marker(path).read_text(encoding="ascii")
        if known and known != station:
            raise ValueError
        if not known:
            marker(path).write_text(station, encoding="ascii")
        data = snapshot(self.store, station)
        receipt = client.request("POST", BACKUPS, 200, body=data, timeout=30)
        if receipt["sha256"] != sha256(data).hexdigest():
            raise ValueError
        last = _timestamp(receipt["received_at"]).timestamp()
        self.saved_at = time()
        self.state.write_text(json.dumps(dict(last=last, saved_at=self.saved_at, signature=signature)), encoding="ascii")
        self.signature, self.last = signature, last
        self.problem = ""
        if _signature(path) == signature:
            self.dirty_since = None

    def status(self):
        label = datetime.fromtimestamp(self.last, BA).strftime("%d/%m %H:%M") if self.last else "sin confirmar"
        overdue = self.dirty_since is not None and time() - self.dirty_since > 1800
        alert = "Copia vencida. Hay cambios sin guardar en ArcaDyS." if overdue else ""
        return f"Última copia {label} {alert} {self.problem}".strip(), overdue
