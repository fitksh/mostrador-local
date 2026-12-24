"""Historial local y correcciones confirmadas por ARCA."""

import json
import re
from collections import defaultdict
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from urllib.parse import quote
from uuid import uuid4

from mostrador.arca import ArcaError, ArcaProblem, _timestamp
from mostrador.cart import CartError, money
from mostrador.cash import require_unpaused
from mostrador.checkout import read_amount
from mostrador.sale_billing import sale_id
from mostrador.sale_sync import OPERATIONS_PATH, SALES_PATH, _wire_line

VOID_SALE = "void_sale"
DETAIL_LIMIT = 1024 * 1024
HISTORY_PAGE = 50
CENT = Decimal("0.01")
PESO = Decimal("1")
METHODS = {"cash": "Efectivo", "mercado_pago": "Mercado Pago", "on_account": "Fiado",
           "debit": "Débito", "credit_card": "Crédito", "transfer": "Transferencia"}


def create_correction_schema(db):
    db.execute("""
        CREATE TABLE sale_correction_pending (
            station_id TEXT PRIMARY KEY NOT NULL, origin TEXT NOT NULL,
            command TEXT NOT NULL, rejection TEXT
        )
    """)
    db.execute("CREATE INDEX local_sale_history_date ON local_sale(business_date, occurred_at)")


def quantity(line):
    return line.get("net_grams", line.get("units", 1))


def quantity_label(line, count):
    return f"{count} g" if line["kind"] == "weight" else f"{count} u."


def business_date(value):
    value = value.strip()
    if not value:
        return ""
    try:
        if "/" in value:
            return datetime.strptime(value, "%d/%m/%Y").date().isoformat()
        return date.fromisoformat(value).isoformat()
    except ValueError:
        raise CartError("Ingresá una fecha como DD/MM/AAAA.") from None


def sale_detail(sale):
    lines = ["Dulce y Salado · Detalle de venta",
             f"Fecha {_timestamp(sale['occurred_at']).astimezone():%d/%m/%Y %H:%M}",
             f"Venta {sale['operation_id']}", ""]
    for row in sale["lines"]:
        name = " ".join(row["description"].split())
        lines.append(f"{quantity_label(row, quantity(row))} · {name} · {money(Decimal(row['amount']))}")
    lines.extend(("", f"Total original {money(Decimal(sale['total']))}"))
    return "\n".join(lines)


def whatsapp_url(detail, phone):
    phone = phone.strip()
    if not re.fullmatch(r"(?:\+?[1-9][0-9 ()-]*)?", phone):
        raise CartError("Ingresá el teléfono en formato internacional o dejalo vacío.")
    digits = re.sub(r"[^0-9]", "", phone)
    if phone and not 8 <= len(digits) <= 15:
        raise CartError("Ingresá el teléfono en formato internacional o dejalo vacío.")
    return f"https://wa.me/{digits}?text={quote(detail)}"


def _scope(info):
    return (VOID_SALE in info.permissions, str(info.station_id), str(info.operator_id))


class HistoryStore:
    def __init__(self, drafts):
        self.drafts = drafts

    def search(self, info, *, identifier="", day="", station="", operator="", page=0):
        with closing(self.drafts.connect()) as db:
            return db.execute("""
                SELECT s.operation_id, s.business_date, s.station_id, s.operator_id, s.total, q.state
                FROM local_sale s JOIN sale_outbox q USING (operation_id)
                WHERE (? OR (s.station_id = ? AND s.operator_id = ?))
                  AND instr(s.operation_id, ?) = 1 AND (? = '' OR s.business_date = ?)
                  AND instr(s.station_id, ?) = 1 AND instr(s.operator_id, ?) = 1
                ORDER BY s.business_date DESC, s.occurred_at DESC, s.operation_id DESC
                LIMIT ? OFFSET ?
            """, (*_scope(info), identifier.lower(), day, day, station.lower(), operator.lower(),
                  HISTORY_PAGE + 1, page * HISTORY_PAGE)).fetchall()

    def snapshot(self, info, identifier):
        with closing(self.drafts.connect()) as db:
            row = db.execute("""
                SELECT operation_id, occurred_at, total, snapshot, station_id, operator_id
                FROM local_sale WHERE operation_id = ? AND (? OR (station_id = ? AND operator_id = ?))
            """, (identifier, *_scope(info))).fetchone()
        if row is None:
            return None
        identifier, occurred_at, total, snapshot, station, operator = row
        saved = json.loads(snapshot)
        lines = [_wire_line(line) for line in saved["lines"]]
        return _sale(dict(operation_id=identifier, occurred_at=occurred_at, total=total,
                          station_id=station, operator_id=operator, currency="ARS", lines=lines,
                          payments=saved.get("payments", [])), identifier)


def _sale(sale, identifier):
    if sale["operation_id"] != identifier or sale["currency"] != "ARS":
        raise ValueError
    _timestamp(sale["occurred_at"])
    read_amount(sale["total"])
    lines = sale["lines"]
    if not isinstance(lines, list) or not 1 <= len(lines) <= 200:
        raise ValueError
    for line in lines:
        if (line["kind"] not in ("unit", "weight", "open") or not isinstance(line["description"], str)
                or type(quantity(line)) is not int or quantity(line) < 1):
            raise ValueError
        read_amount(line["amount"])
        if line["kind"] == "weight":
            read_amount(line["reference_price"])
            if line["price_basis_grams"] not in (100, 1000):
                raise ValueError
    return sale


@dataclass(frozen=True)
class CorrectionOptions:
    sale: dict
    lines: dict
    payments: dict
    can_void: bool

    def amount(self, number, count):
        line = self.sale["lines"][number - 1]
        if line["kind"] == "weight":
            value_per_gram = Decimal(line["reference_price"]) / line["price_basis_grams"]
            previous = quantity(line) - self.lines[number]
            # Las pesadas en pesos enteros se devuelven en pesos enteros; las anteriores conservan centavos.
            full = Decimal(line["amount"])
            step = PESO if full == int(full) else CENT
            left = (value_per_gram * previous).quantize(step, ROUND_HALF_UP)
            right = (value_per_gram * (previous + count)).quantize(step, ROUND_HALF_UP)
            if previous + count == quantity(line):
                right = full
            return right - left
        return (Decimal(line["amount"]) * count / quantity(line)).quantize(CENT)

    def correction(self, kind, reason, line_inputs, payment_inputs):
        if kind not in ("void", "return"):
            raise CartError("Elegí el tipo de corrección.")
        reason = " ".join(reason.split())
        if not 1 <= len(reason) <= 200 or not reason.isprintable():
            raise CartError("Ingresá un motivo de hasta 200 caracteres.")
        lines = []
        for number, text in line_inputs.items():
            value = text.strip() or "0"
            if not re.fullmatch(r"[0-9]{1,9}", value) or int(value) > self.lines[number]:
                raise CartError(f"Revisá la cantidad de la línea {number}.")
            if int(value):
                lines.append(dict(line_no=number, quantity=int(value)))
        if not lines:
            raise CartError("Indicá al menos una línea para corregir.")
        if kind == "void" and (not self.can_void or {row["line_no"]: row["quantity"] for row in lines} != self.lines):
            raise CartError("La anulación requiere la venta completa sin ajustes previos.")
        total = sum((self.amount(row["line_no"], row["quantity"]) for row in lines), Decimal(0))
        allocations, used, identities = [], defaultdict(Decimal), set()
        for number, text, credit_reference in payment_inputs:
            text, credit_reference = text.strip(), credit_reference.strip()
            amount = read_amount(text) if text else Decimal(0)
            if not amount and not credit_reference:
                continue
            method = self.sale["payments"][number - 1]["method"]
            if method not in ("cash", "mercado_pago", "on_account"):
                raise CartError(f"El medio del cobro {number} requiere conciliación.")
            if not amount or (method == "on_account" and amount != amount.to_integral_value()):
                raise CartError(f"Revisá el importe del cobro {number}. Los ajustes de Fiados son en pesos enteros.")
            if credit_reference and method != "on_account":
                raise CartError("El ID de un abono en efectivo corresponde a una parte fiada.")
            credit_id = sale_id(credit_reference) if credit_reference else None
            key = number, credit_id
            used[number] += amount
            if key in identities or used[number] > self.payments[number]:
                raise CartError(f"Revisá los abonos y el saldo disponible del cobro {number}.")
            identities.add(key)
            allocations.append(dict(payment_no=number, amount=f"{amount:.2f}", credit_payment_id=credit_id))
        if len(allocations) > 40:
            raise CartError("La corrección admite hasta 40 asignaciones.")
        if sum(used.values()) != total:
            raise CartError(f"El reparto de los cobros debe sumar {money(total)}.")
        return dict(kind=kind, reason=reason, lines=lines, allocations=allocations), total


@dataclass(frozen=True)
class PendingCorrection:
    origin: str
    command: dict
    rejection: str | None

    @property
    def id(self):
        return self.command["operation_id"]


class CorrectionStore:
    def __init__(self, drafts):
        self.drafts = drafts

    @staticmethod
    def _pending(db, station):
        row = db.execute("SELECT origin, command, rejection FROM sale_correction_pending WHERE station_id = ?",
                         (str(station),)).fetchone()
        return PendingCorrection(row[0], json.loads(row[1]), row[2]) if row else None

    def pending(self, station):
        with closing(self.drafts.connect()) as db:
            return self._pending(db, station)

    def stage(self, origin, info, shift, identifier, fields):
        if info.active_cash_shift is None or str(info.active_cash_shift.shift_id) != shift:
            raise CartError("Cambió el turno en ARCA. Volvé a revisar la corrección.")
        command = dict(operation_id=str(uuid4()), station_id=str(info.station_id), operator_id=str(info.operator_id),
                       occurred_at=datetime.now(timezone.utc).isoformat(), shift_id=shift, sale_id=identifier, **fields)
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self._pending(db, info.station_id):
                raise CartError("Recuperá el ajuste guardado en este puesto antes de iniciar otro.")
            require_unpaused(db, info.station_id, shift)
            db.execute("INSERT INTO sale_correction_pending VALUES (?, ?, ?, NULL)",
                       (str(info.station_id), origin, json.dumps(command)))
        return PendingCorrection(origin, command, None)

    def update(self, operation, *, remove=False, rejection=None, resend=False, received_at=None):
        station = operation.command["station_id"]
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self._pending(db, station) != operation:
                raise CartError("Cambió el ajuste guardado. Volvé a consultarlo.")
            if resend:
                require_unpaused(db, station, operation.command["shift_id"])
            if received_at:
                from mostrador.recovery_log import archive
                archive(db, "sale_correction", operation.command, received_at)
            if remove:
                db.execute("DELETE FROM sale_correction_pending WHERE station_id = ?", (station,))
            else:
                db.execute("UPDATE sale_correction_pending SET rejection = ? WHERE station_id = ?",
                           (rejection, station))
        return PendingCorrection(operation.origin, operation.command, rejection)


class HistoryClient:
    def __init__(self, transport, session):
        self.transport = transport
        self.session = session
        self.parameters = dict(operator_token=session.token, error_details=True, max_response=DETAIL_LIMIT)

    def read(self, identifier):
        result = self.transport.request("GET", f"{SALES_PATH}/{identifier}/corrections/options", 200, **self.parameters)
        try:
            sale = _sale(result["sale"], identifier)
            payments = sale["payments"]
            lines = {row["line_no"]: row["quantity"] for row in result["remaining_lines"]}
            amounts = {row["payment_no"]: read_amount(row["amount"]) for row in result["remaining_payments"]}
            if (type(result["can_void"]) is not bool or not isinstance(payments, list)
                    or any(not 1 <= number <= len(sale["lines"]) or type(count) is not int
                           or not 1 <= count <= quantity(sale["lines"][number - 1]) for number, count in lines.items())
                    or any(not 1 <= number <= len(payments) or not 0 < amount <= read_amount(payments[number - 1]["amount"])
                           for number, amount in amounts.items())):
                raise ValueError
            return CorrectionOptions(sale, lines, amounts, result["can_void"])
        except (KeyError, AttributeError, TypeError, ValueError):
            raise ArcaError(ArcaProblem.RESPONSE) from None

    def history(self, identifier, cursor=None):
        path = f"{SALES_PATH}/{identifier}/corrections"
        if cursor:
            path += f"?cursor={sale_id(cursor)}"
        result = self.transport.request("GET", path, 200, **self.parameters)
        try:
            items, next_cursor = result["items"], result["next_cursor"]
            if not isinstance(items, list):
                raise ValueError
            if next_cursor:
                next_cursor = sale_id(next_cursor)
            for item in items:
                correction = item["correction"]
                if correction["sale_id"] != identifier or correction["kind"] not in ("void", "return"):
                    raise ValueError
                _timestamp(item["received_at"])
                read_amount(item["total"])
                sale_id(correction["operation_id"])
            return items, next_cursor
        except (KeyError, AttributeError, TypeError, ValueError):
            raise ArcaError(ArcaProblem.RESPONSE) from None

    def deliver(self, store, operation, *, recover=False):
        command, info = operation.command, self.session.info
        if (operation.origin, command["station_id"], command["operator_id"]) != (
                self.transport.station.origin, str(info.station_id), str(info.operator_id)):
            raise CartError("Recuperá el ajuste con el servidor, puesto y operador que lo iniciaron.")
        receipt = None
        if recover:
            try:
                receipt = self.transport.request("GET", f"{OPERATIONS_PATH}/{operation.id}", 200, **self.parameters)
            except ArcaError as error:
                if (error.status, error.code) != (404, "not_found"):
                    raise
            if receipt is None:
                if info.active_cash_shift is None or str(info.active_cash_shift.shift_id) != command["shift_id"]:
                    raise CartError("El turno original ya no está activo. Verificá el ajuste antes de operar en otro turno.")
                operation = store.update(operation, resend=True)
        if receipt is None:
            try:
                receipt = self.transport.request("POST", f"{SALES_PATH}/{command['sale_id']}/corrections",
                                                 (200, 201), body=command, **self.parameters)
            except ArcaError as error:
                if error.status == 422 or (error.status, error.code) in {
                    (409, "shift_conflict"), (409, "reconciliation_required"), (404, "not_found"),
                }:
                    store.update(operation, rejection=error.detail or error.problem.value)
                raise
        try:
            if (receipt["operation_id"], receipt["operation_type"], receipt["resource_id"]) != (
                    operation.id, "sale_correction", operation.id):
                raise ValueError
            _timestamp(receipt["received_at"])
        except (KeyError, AttributeError, TypeError, ValueError):
            raise ArcaError(ArcaProblem.RESPONSE) from None
        store.update(operation, remove=True, received_at=receipt["received_at"])
        return operation.id
