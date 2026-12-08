"""Durable cash coordination for the ARCA POS v1 contract."""

import json
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from uuid import uuid4

from mostrador.arca import POS_PREFIX, ArcaError, ArcaProblem, _timestamp
from mostrador.cart import CartError
from mostrador.sale_sync import OPERATIONS_PATH

CASH_SHIFTS = POS_PREFIX + "cash-shifts"
PATHS = {"cash_movement": "movements", "cash_checkpoint": "checkpoints",
         "cancel": "checkpoints", "close_shift": "close"}
REJECTIONS = {
    "reconciliation_required": "ARCA requiere conciliar el turno, sus puestos o la hora de la operación.",
    "shift_conflict": "El turno cambió en ARCA. Revisá su estado antes de continuar.",
    "invalid_request": "ARCA rechazó los datos de caja.",
    "not_found": "ARCA no encontró el turno para este puesto.",
}


def create_cash_schema(db):
    db.execute("""
        CREATE TABLE cash_pause (
            station_id TEXT NOT NULL, shift_id TEXT NOT NULL, close_id TEXT,
            PRIMARY KEY (station_id, shift_id)
        )
    """)
    db.execute("""
        CREATE TABLE cash_operation (
            station_id TEXT PRIMARY KEY NOT NULL, origin TEXT NOT NULL,
            kind TEXT NOT NULL, command TEXT NOT NULL
        )
    """)


def require_unpaused(db, station_id, shift_id):
    if db.execute("SELECT 1 FROM cash_pause WHERE station_id = ? AND shift_id = ?",
                  (str(station_id), str(shift_id))).fetchone():
        raise CartError("El puesto está pausado para el cierre de este turno. Revisá Caja.")


@dataclass(frozen=True)
class CashProgress:
    last_sale_seq: int
    pending: int
    paused: bool
    close_id: str | None


@dataclass(frozen=True)
class CashOperation:
    origin: str
    kind: str
    command: dict

    @property
    def id(self):
        return self.command["operation_id"]


class CashStore:
    def __init__(self, drafts):
        self.drafts = drafts

    def check_unpaused(self, station_id, shift_id):
        with closing(self.drafts.connect()) as db:
            require_unpaused(db, station_id, shift_id)

    def last_paused_shift(self, station_id):
        with closing(self.drafts.connect()) as db:
            row = db.execute("""
                SELECT shift_id FROM cash_pause WHERE station_id = ? ORDER BY rowid DESC LIMIT 1
            """, (str(station_id),)).fetchone()
        return row[0] if row else None

    def pending(self, station_id):
        with closing(self.drafts.connect()) as db:
            return self._pending(db, str(station_id))

    @staticmethod
    def _pending(db, station_id):
        row = db.execute("SELECT origin, kind, command FROM cash_operation WHERE station_id = ?",
                         (station_id,)).fetchone()
        return CashOperation(row[0], row[1], json.loads(row[2])) if row else None

    def progress(self, station_id, shift_id):
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN")
            return self._progress(db, str(station_id), str(shift_id))

    @staticmethod
    def _progress(db, station_id, shift_id):
        scope = (station_id, shift_id)
        last_seq, sales = db.execute("""
            SELECT COALESCE(MAX(s.station_sale_seq), 0),
                   COUNT(*) FILTER (WHERE q.state IS NULL OR q.state != 'confirmed')
            FROM local_sale s LEFT JOIN sale_outbox q USING (operation_id)
            WHERE s.station_id = ? AND s.shift_id = ?
        """, scope).fetchone()
        credit_seq, credits = db.execute("""
            SELECT COALESCE(MAX(json_extract(command, '$.station_sale_seq')), 0), COUNT(*)
            FROM credit_operation WHERE received_at IS NULL AND json_extract(command, '$.station_id') = ?
                  AND json_extract(command, '$.shift_id') = ?
        """, scope).fetchone()
        corrections, = db.execute("""
            SELECT COUNT(*) FROM sale_correction_pending
            WHERE station_id = ? AND json_extract(command, '$.shift_id') = ? AND rejection IS NULL
        """, scope).fetchone()
        pause = db.execute("SELECT close_id FROM cash_pause WHERE station_id = ? AND shift_id = ?", scope).fetchone()
        return CashProgress(max(last_seq, credit_seq), sales + credits + corrections, pause is not None,
                            pause[0] if pause else None)

    def freeze(self, station_id, shift_id):
        scope = (str(station_id), str(shift_id))
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("""
                SELECT 1 FROM electronic_attempt e JOIN draft_order d ON d.id = e.order_id
                WHERE e.station_id = ? AND e.shift_id = ? LIMIT 1
            """, scope).fetchone():
                raise CartError("Resolvé los cobros electrónicos de los pedidos de este turno antes de pausarlo.")
            db.execute("INSERT OR IGNORE INTO cash_pause (station_id, shift_id) VALUES (?, ?)", scope)

    def stage(self, origin, info, action, *, shift_id=None, **fields):
        station_id = str(info.station_id)
        command = dict(operation_id=str(uuid4()), station_id=station_id, operator_id=str(info.operator_id), **fields)
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self._pending(db, station_id):
                raise CartError("Consultá el resultado de la operación de caja guardada antes de iniciar otra.")
            if shift_id is not None:
                command["shift_id"] = str(shift_id)
                if action == "cash_movement":
                    require_unpaused(db, station_id, shift_id)
                else:
                    progress = self._progress(db, station_id, str(shift_id))
                    if not progress.paused or progress.close_id:
                        raise CartError("El puesto debe estar pausado para coordinar el cierre.")
                    if action == "close_shift":
                        own = next((item for item in fields["stations"] if item["station_id"] == station_id), None)
                        if own is None or progress.pending or own["last_sale_seq"] != progress.last_sale_seq:
                            raise CartError("Cambió la cola local. Actualizá la preparación y revisá el arqueo.")
                    else:
                        # A cancellation withdraws this station's readiness before local sales can resume.
                        command.update(last_sale_seq=progress.last_sale_seq,
                                       pending_operations=progress.pending + (action == "cancel"))
            command["occurred_at"] = datetime.now(timezone.utc).isoformat()
            db.execute("INSERT INTO cash_operation VALUES (?, ?, ?, ?)",
                       (station_id, origin, action, json.dumps(command)))
        return CashOperation(origin, action, command)

    def finish(self, operation, *, confirmed):
        command = operation.command
        station_id = command["station_id"]
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self._pending(db, station_id) != operation:
                raise CartError("Cambió la operación de caja guardada. Volvé a consultarla.")
            db.execute("DELETE FROM cash_operation WHERE station_id = ?", (station_id,))
            if confirmed and operation.kind == "cancel":
                db.execute("DELETE FROM cash_pause WHERE station_id = ? AND shift_id = ?",
                           (station_id, command["shift_id"]))
            if confirmed and operation.kind == "close_shift":
                db.execute("UPDATE cash_pause SET close_id = ? WHERE station_id = ? AND shift_id = ?",
                           (operation.id, station_id, command["shift_id"]))


class CashClient:
    def __init__(self, transport, session):
        self.transport = transport
        self.session = session
        self.options = dict(operator_token=session.token, error_details=True)

    def read(self, shift_id):
        path = f"{CASH_SHIFTS}/{shift_id}"
        if "close_cash" in self.session.info.permissions:
            report = self.transport.request("GET", path + "/report", 200, **self.options)
            if report.get("shift", {}).get("shift_id") != str(shift_id) or not isinstance(report.get("stations"), list):
                raise ArcaError(ArcaProblem.RESPONSE)
            return report
        shift = self.transport.request("GET", path, 200, **self.options)
        if shift.get("shift_id") != str(shift_id):
            raise ArcaError(ArcaProblem.RESPONSE)
        return {"shift": shift}

    def deliver(self, store, operation, *, recover=False):
        command, kind = operation.command, operation.kind
        info = self.session.info
        if (operation.origin, command["station_id"], command["operator_id"]) != (
            self.transport.station.origin, str(info.station_id), str(info.operator_id)
        ):
            raise CartError("Recuperá la operación con el servidor, el puesto y el operador originales.")
        path = CASH_SHIFTS if kind == "open_shift" else f"{CASH_SHIFTS}/{command['shift_id']}/{PATHS[kind]}"
        receipt = None
        if recover:
            try:
                receipt = self.transport.request("GET", f"{OPERATIONS_PATH}/{operation.id}", 200, **self.options)
            except ArcaError as error:
                if (error.status, error.code) != (404, "not_found"):
                    raise
        if receipt is None:
            try:
                receipt = self.transport.request("POST", path, (200, 201), body=command, **self.options)
            except ArcaError as error:
                if (error.status, error.code) in ((409, "shift_conflict"), (409, "reconciliation_required"),
                                                  (422, "invalid_request"), (404, "not_found")):
                    store.finish(operation, confirmed=False)
                    raise CartError(REJECTIONS[error.code]) from None
                raise
        resource_id = operation.id if kind in ("open_shift", "cash_movement") else command["shift_id"]
        receipt_kind = "cash_checkpoint" if kind == "cancel" else kind
        try:
            if (receipt["operation_id"], receipt["operation_type"], receipt["resource_id"]) != (
                operation.id, receipt_kind, resource_id
            ):
                raise ValueError
            _timestamp(receipt["received_at"])
        except (KeyError, TypeError, AttributeError, ValueError):
            raise ArcaError(ArcaProblem.RESPONSE) from None
        store.finish(operation, confirmed=True)
        return resource_id


def ready_stations(report):
    rows = report.get("stations")
    if not rows or report["shift"]["status"] != "open":
        return None
    if any(row["pending_operations"] != 0 or row["sequence_has_gaps"]
           or row["confirmed_sale_seq"] != row["last_sale_seq"] for row in rows):
        return None
    return [{"station_id": row["station_id"], "last_sale_seq": row["confirmed_sale_seq"]} for row in rows]
