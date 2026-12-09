"""Recuperación por operación después de restaurar ARCA desde una copia anterior (RPI-23).

El puesto conserva el comando exacto de cada venta (también las fiadas) y de cada abono
confirmado. Si ARCA vuelve con una copia anterior, estas funciones reenvían en orden
cronológico lo que ARCA confirmó después del corte. Antes de cada envío consultan la
operación: si ARCA ya la tiene, sólo se verifica la huella y no se repite.

Las operaciones de caja (apertura, movimientos, arqueos y cierre) no quedan guardadas en
el puesto. Un turno abierto después de la copia se reabre con su mismo ID y el fondo que
declare la persona responsable. Movimientos y cierre se vuelven a registrar a mano.
"""

import json
from contextlib import closing
from dataclasses import dataclass, field
from datetime import timezone

from mostrador.arca import ArcaError, _timestamp
from mostrador.cash import CASH_SHIFTS
from mostrador.fiados import CUSTOMERS
from mostrador.sale_sync import OPERATIONS_PATH, SALES_PATH, _receipt_time, reconciled_sale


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
    cutoff = normalize_cutoff(cutoff)
    with closing(drafts.connect()) as db:
        sales = db.execute("""
            SELECT s.occurred_at, s.operation_id, s.shift_id, s.cash_register_id, s.business_date, q.command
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
    for occurred, operation_id, shift_id, register, business_date, command in sales:
        operations.append(Operation(normalize_cutoff(occurred), "sale", operation_id, shift_id, json.loads(command)))
        shifts[shift_id] = registers[shift_id]
    for operation_id, serialized in payments:
        command = json.loads(serialized)
        operations.append(Operation(normalize_cutoff(command["occurred_at"]), "credit_payment", operation_id,
                                    command["shift_id"], command))
        shifts.setdefault(command["shift_id"], registers.get(command["shift_id"]))
    operations.sort(key=lambda op: (op.occurred_at, op.operation_id))
    return RecoveryPlan(cutoff, operations, pending, shifts)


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
        path = SALES_PATH if op.kind == "sale" else f"{CUSTOMERS}/{op.command['customer_id']}/payments"
        receipt = transport.request("POST", path, (201, 200), body=op.command, **options)
        _receipt_time(receipt, op.operation_id, op.kind)
        result["restored"] += 1
    return result

