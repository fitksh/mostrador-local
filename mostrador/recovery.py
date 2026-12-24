"""Recuperación por operación. Exportar para la consola de ARCA sin modificar las colas."""

import json
from contextlib import closing
from dataclasses import dataclass, field
from datetime import timezone

from mostrador.arca import ArcaError, _timestamp
from mostrador.cash import CASH_SHIFTS
from mostrador.sale_sync import OPERATIONS_PATH, SALES_PATH, _receipt_time, _wire_sale, reconciled_sale


def normalize_cutoff(value):
    """Hora de la copia restaurada en el mismo formato con el que el puesto guarda received_at."""
    moment = _timestamp(value) if isinstance(value, str) else value
    if moment.tzinfo is None:
        raise ValueError("La hora de la copia debe indicar la zona horaria")
    return moment.astimezone(timezone.utc).isoformat(timespec="microseconds")


@dataclass(frozen=True)
class Operation:
    occurred_at: str
    kind: str  # "sale" o "credit_payment"
    operation_id: str
    shift_id: str
    command: dict = field(repr=False)


@dataclass
class RecoveryPlan:
    cutoff: str
    operations: list[Operation]
    pending_sales: int
    shifts: dict  # shift_id -> (cash_register_id, business_date, primera hora vista)

    def summary(self):
        kinds = {kind: sum(op.kind == kind for op in self.operations) for kind in ("sale", "credit_payment")}
        return dict(cutoff=self.cutoff, sales_to_replay=kinds["sale"], payments_to_replay=kinds["credit_payment"],
                    pending_sales=self.pending_sales, shifts=sorted(self.shifts))


def build_plan(drafts, cutoff):
    """Lista, sin modificar nada, lo que ARCA confirmó después de la copia restaurada."""
    with closing(drafts.connect()) as db:
        db.execute("BEGIN")
        plan, _ = _build_plan(db, normalize_cutoff(cutoff))
    return plan


def _build_plan(db, cutoff):
    sales = db.execute("""
        SELECT s.occurred_at, s.operation_id, s.shift_id, q.command
        FROM local_sale s JOIN sale_outbox q USING (operation_id)
        WHERE q.state = 'confirmed' AND q.received_at >= ? AND q.command IS NOT NULL
    """, (cutoff,)).fetchall()
    payments = db.execute("""
        SELECT operation_id, command FROM credit_operation
        WHERE kind = 'credit_payment' AND received_at >= ?
    """, (cutoff,)).fetchall()
    pending = db.execute("SELECT count(*) FROM sale_outbox WHERE state = 'pending'").fetchone()[0]
    known = db.execute("""
        SELECT shift_id, cash_register_id, business_date, min(occurred_at) FROM local_sale GROUP BY shift_id
    """).fetchall()
    operations, shifts = [], {}
    registers = {shift: (register, business_date, first) for shift, register, business_date, first in known}
    for occurred, operation_id, shift_id, command in sales:
        operations.append(Operation(normalize_cutoff(occurred), "sale", operation_id, shift_id, json.loads(command)))
        shifts[shift_id] = registers[shift_id]
    for operation_id, serialized in payments:
        command = json.loads(serialized)
        operations.append(Operation(normalize_cutoff(command["occurred_at"]), "credit_payment", operation_id,
                                    command["shift_id"], command))
        shifts.setdefault(command["shift_id"], registers.get(command["shift_id"]))
    operations.sort(key=lambda op: (op.occurred_at, op.operation_id))
    return RecoveryPlan(cutoff, operations, pending, shifts), registers


PLAN_FORMAT = "mostral-recovery/1"


def export_plan(drafts, cutoff, *, include_pending=True):
    """Una sola instantánea de los comandos y de la evidencia que los acompaña."""
    with closing(drafts.connect()) as db:
        db.execute("BEGIN")
        return _export(db, normalize_cutoff(cutoff), include_pending)


def _export(db, cutoff, include_pending):
    operations, decisions, shifts = [], [], {}
    known = {key: (register, day, first) for key, register, day, first in db.execute("""
        SELECT shift_id, cash_register_id, business_date, min(occurred_at)
        FROM local_sale GROUP BY shift_id""")}
    known.update({key: (register, day, opened) for key, register, day, opened in db.execute(
        "SELECT id, register_id, business_date, opened_at FROM recovery_shift")})

    def add(kind, command, state, received=None, *, identifier=None, customer_id=None):
        if state != "confirmed" and not include_pending:
            return
        if state == "confirmed" and received and normalize_cutoff(received) < cutoff:
            return
        key = identifier or command["operation_id"]
        item = dict(kind=kind, operation_id=key, command=command, state=state)
        if received:
            item["received_at"] = normalize_cutoff(received)
        if customer_id is not None:
            item["customer_id"] = customer_id
        if command.get("customer_id") is not None:
            person = db.execute("SELECT creation_id, name, phone FROM recovery_person WHERE operation_id=?",
                                (key,)).fetchone()
            if person:
                item["customer"] = dict(creation_id=person[0], name=person[1], phone=person[2])
        shift = command.get("shift_id")
        if shift:
            register, day, opened = known.get(shift, (None, None, None))
            shifts[shift] = dict(cash_register_id=register, business_date=day,
                                 opened_at=normalize_cutoff(opened) if opened else None)
        operations.append(item)

    for kind, raw, received, customer in db.execute(
            "SELECT kind, command, received_at, customer_id FROM recovery_command"):
        add(kind, json.loads(raw), "confirmed" if received or customer else "review", received, customer_id=customer)
    for raw, review in db.execute("SELECT creation, creation_review FROM credit_account WHERE creation IS NOT NULL"):
        add("create_customer", json.loads(raw), "review" if review else "pending")
    for key, kind, raw, received, review, sale in db.execute("""
            SELECT operation_id, kind, command, received_at, review, sale_row FROM credit_operation"""):
        command = json.loads(raw)
        if sale:
            row = json.loads(sale)
            known.setdefault(row[4], (row[5], row[6], row[7]))
        state = "confirmed" if received else "review" if review else "pending"
        add(kind, command, state, received, identifier=key)
    for row in db.execute("""
            SELECT s.operation_id, s.station_id, s.operator_id, s.shift_id, s.occurred_at,
                   s.station_sale_seq, s.total, s.snapshot, q.command, q.state, q.received_at
            FROM local_sale s JOIN sale_outbox q USING (operation_id)
            WHERE q.state = 'pending' OR q.state IN ('review','confirmed')"""):
        try:
            command = json.loads(row[8]) if row[8] else _wire_sale(row[:8])
        except (KeyError, TypeError, ValueError):
            decisions.append(dict(operation_id=row[0], reason="No se pudo reconstruir el comando de la venta."))
            continue
        add("sale", command, row[9], row[10], identifier=row[0])
    for kind, raw in db.execute("SELECT kind, command FROM cash_operation"):
        add("cash_checkpoint" if kind == "cancel" else kind, json.loads(raw), "pending")
    for raw, rejected in db.execute("SELECT command, rejection FROM sale_correction_pending"):
        add("sale_correction", json.loads(raw), "review" if rejected else "pending")
    for key, kind, raw, state, receipt in db.execute("""
            SELECT id, kind, command, state, receipt FROM supplier_outbox WHERE state != 'discarded'"""):
        add(kind, json.loads(raw), state, json.loads(receipt)["received_at"] if receipt else None, identifier=key)

    closed = {item["operation_id"] for item in operations if item["kind"] == "close_shift"}
    for shift, key in db.execute("SELECT shift_id, close_id FROM cash_pause WHERE close_id IS NOT NULL"):
        if key not in closed and not db.execute("SELECT 1 FROM recovery_command WHERE id=?", (key,)).fetchone():
            decisions.append(dict(operation_id=key, reason=f"Turno {shift}: falta el conteo y el detalle del cierre."))
    for key, state, updated in db.execute("SELECT sale_id, state, updated_at FROM sale_billing"):
        if normalize_cutoff(updated) >= cutoff:
            decisions.append(dict(operation_id=key, reason=f"Facturación {state}. Consultá el comprobante sin reemitir."))
    def order(item):
        try:
            return normalize_cutoff(item["command"]["occurred_at"])
        except (KeyError, TypeError, ValueError):
            return ""  # El importador informará el ID y el comando inválido.

    operations.sort(key=order)
    return dict(format=PLAN_FORMAT, cutoff=cutoff, shifts=shifts, operations=operations, decisions=decisions,
                limitations=["Las bases anteriores a la versión 13 no conservan altas confirmadas, movimientos "
                             "de caja, preparaciones, conteos, cierres ni correcciones de venta ya retirados de la cola.",
                             "El plan no reconstruye comprobantes fiscales ni acreditaciones o devoluciones externas."])


def missing_shifts(transport, token, plan):
    missing = []
    for shift_id in sorted(plan.shifts):
        try:
            transport.request("GET", f"{CASH_SHIFTS}/{shift_id}", 200, operator_token=token, error_details=True)
        except ArcaError as error:
            if error.status != 404:
                raise
            missing.append(shift_id)
    return missing


def reopen_shift(transport, token, *, shift_id, station_id, operator_id, cash_register_id, opening_cash, occurred_at):
    """Reabre un turno perdido con su mismo ID. El fondo lo declara la persona responsable."""
    command = dict(operation_id=shift_id, station_id=station_id, operator_id=operator_id,
                   occurred_at=normalize_cutoff(occurred_at), cash_register_id=cash_register_id,
                   opening_cash=f"{opening_cash:.2f}")
    return transport.request("POST", CASH_SHIFTS, (201, 200), body=command, operator_token=token, error_details=True)


def replay(transport, token, plan):
    """Reenvía en orden. Devuelve cuántas ya estaban en ARCA y cuántas se recuperaron."""
    options = dict(operator_token=token, error_details=True)
    result = {"present": 0, "restored": 0}
    for op in plan.operations:
        try:
            receipt = transport.request("GET", f"{OPERATIONS_PATH}/{op.operation_id}", 200, **options)
        except ArcaError as error:
            if (error.status, error.code) != (404, "not_found"):
                raise
        else:
            if op.kind == "sale":
                reconciled_sale(transport, op.command, receipt, options)
            else:
                _receipt_time(receipt, op.operation_id, op.kind)
            result["present"] += 1
            continue
        if op.kind != "sale" or op.command.get("customer_id") is not None:
            raise ValueError("Para recuperar Fiados, usá import-recovery y verificá la identidad de la cuenta.")
        path = SALES_PATH
        receipt = transport.request("POST", path, (201, 200), body=op.command, **options)
        _receipt_time(receipt, op.operation_id, op.kind)
        result["restored"] += 1
    return result



def export_file(source, cutoff, destination):
    """Migrar sólo una copia temporal, incluso al exportar desde Mostral anterior."""
    import sqlite3
    from pathlib import Path
    from tempfile import TemporaryDirectory

    from mostrador.drafts import DraftStore

    with TemporaryDirectory() as directory:
        copy = Path(directory) / "copia.db"
        with closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as original:
            if not original.execute("PRAGMA user_version").fetchone()[0]:
                raise ValueError("Elegí una base de operaciones de Mostral.")
            with closing(sqlite3.connect(copy)) as target:
                original.backup(target)
        plan = export_plan(DraftStore(copy), cutoff)
    with destination.open("x", encoding="utf8") as output:
        json.dump(plan, output, ensure_ascii=False, indent=2)


if __name__ == "__main__":
    import argparse
    from pathlib import Path

    parser = argparse.ArgumentParser(description="Exportá una recuperación sin cambiar las colas del puesto.")
    parser.add_argument("base", type=Path, help="Ruta a operativa.sqlite3")
    parser.add_argument("corte", help="Hora de la copia central con zona horaria")
    parser.add_argument("destino", type=Path, help="Archivo JSON nuevo")
    args = parser.parse_args()
    export_file(args.base, args.corte, args.destino)
