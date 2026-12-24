"""Cola de ventas confirmadas localmente y conciliación con ARCA."""

import json
from contextlib import closing
from dataclasses import dataclass
from datetime import timezone
from time import time

from mostrador.arca import POS_PREFIX, ArcaError, ArcaProblem, _timestamp
from mostrador.cart import WEIGHT_BASE_GRAMS


NETWORK_DOWN = frozenset((ArcaProblem.CONNECTION, ArcaProblem.TIMEOUT))
SALES_PATH = POS_PREFIX + "sales"
OPERATIONS_PATH = POS_PREFIX + "operations"
SALE_DETAIL_LIMIT = 512 * 1024
REVIEW_MESSAGES = {
    "operation_id_conflict": "ARCA registró otro contenido para este ID.",
    "reconciliation_required": "ARCA requiere conciliar el turno, la hora o la secuencia de esta venta.",
    "mp_rejected": "ARCA rechazó la venta con Mercado Pago. Revisá el pago antes de volver a enviar.",
    "electronic_unverified": "ARCA no pudo verificar la acreditación electrónica.",
    "offline_cash_window": "ARCA no pudo validar la autorización para efectivo de origen.",
    "invalid_local_sale": "Los datos guardados no se pueden enviar al contrato de ventas.",
    "forbidden": "ARCA denegó esta operación al puesto u operador.",
    "invalid_request": "ARCA rechazó los datos del comprobante local.",
    "rejected": "ARCA rechazó la venta. Revisá su ID en ARCA.",
}


def migrate_outbox(db):
    for column in (
        "attempts INTEGER NOT NULL DEFAULT 0", "retry_at REAL NOT NULL DEFAULT 0", "command TEXT",
        "problem TEXT", "received_at TEXT",
    ):
        db.execute(f"ALTER TABLE sale_outbox ADD COLUMN {column}")
    db.execute("""
        CREATE INDEX sale_outbox_due ON sale_outbox(retry_at, operation_id) WHERE state = 'pending'
    """)
    db.execute("CREATE INDEX local_sale_origin ON local_sale(station_id, operator_id)")


def _wire_line(line):
    product = line["product"]
    result = {"description": line["description"] or line["category_name"], "amount": line["amount"]}
    if product is None:
        return dict(result, kind="open", category=line["category_name"])
    result.update(presentation_id=str(product["id"]), reference_price=line["reference_price"])
    if line["net_grams"] is not None:
        return dict(result, kind="weight", net_grams=line["net_grams"],
                    price_basis_grams=WEIGHT_BASE_GRAMS[line["price_base"]])
    return dict(result, kind="unit", units=line["quantity"])


def _wire_sale(row):
    operation_id, station_id, operator_id, shift_id, occurred_at, sequence, total, serialized = row
    snapshot = json.loads(serialized)
    revision = snapshot["catalog_revision"]
    if not isinstance(revision, str) or not 1 <= len(revision) <= 160:
        raise ValueError("Falta la revisión de catálogo")
    command = dict(operation_id=operation_id, station_id=station_id, operator_id=operator_id, shift_id=shift_id,
                   occurred_at=occurred_at, station_sale_seq=sequence, catalog_revision=revision, currency="ARS",
                   total=total, lines=[_wire_line(line) for line in snapshot["lines"]], payments=snapshot["payments"])
    if snapshot.get("supports_sale_origin"):
        command["offline_authorization_id"] = snapshot["offline_authorization_id"]
    if "customer_id" in snapshot:
        command["customer_id"] = snapshot["customer_id"]
        if snapshot.get("offline"):
            command["offline"] = True
    return command


@dataclass(frozen=True)
class Delivery:
    operation_id: str
    attempts: int
    command: dict
    lookup_only: bool = False


@dataclass(frozen=True)
class StationSales:
    station_id: str
    pending: int
    review: int
    last_confirmation: str | None


def retry_delay(attempts):
    return min(300, 5 * 2 ** min(attempts - 1, 6))


class SaleOutbox:
    def __init__(self, drafts, *, clock=time):
        self.drafts = drafts
        self.clock = clock

    @staticmethod
    def _due(db, info, now, fields, shift_id):
        return db.execute(f"""
            SELECT {fields}
            FROM local_sale s JOIN sale_outbox q USING (operation_id)
            WHERE s.station_id = ? AND s.operator_id = ? AND q.retry_at <= ?
                AND (q.state = 'pending' OR (q.state = 'review' AND q.problem = 'reconciliation_required'))
                AND (? IS NULL OR s.shift_id = ?)
            ORDER BY q.retry_at, s.occurred_at, s.station_sale_seq LIMIT 1
        """, (str(info.station_id), str(info.operator_id), now, shift_id, shift_id)).fetchone()

    def has_due(self, info, *, shift_id=None):
        with closing(self.drafts.connect()) as db:
            return self._due(db, info, self.clock(), "1", shift_id) is not None

    def claim(self, info, *, shift_id=None):
        now = self.clock()
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = self._due(db, info, now, """
                s.operation_id, s.station_id, s.operator_id, s.shift_id, s.occurred_at,
                s.station_sale_seq, s.total, s.snapshot, q.attempts, q.command, q.state
            """, shift_id)
            if row is None:
                return None
            operation_id, attempts, serialized, state = row[0], row[-3] + 1, row[-2], row[-1]
            try:
                command = json.loads(serialized) if serialized is not None else _wire_sale(row[:-3])
            except (KeyError, TypeError, ValueError):
                db.execute("UPDATE sale_outbox SET state = 'review', problem = ? WHERE operation_id = ?",
                           ("invalid_local_sale", operation_id))
                return None
            # Persist the exact command and an uncertainty marker before any HTTP request.
            # A process interruption leaves the next attempt starting with a lookup.
            delay = retry_delay(attempts)
            db.execute("""
                UPDATE sale_outbox SET attempts = ?, retry_at = ?, command = ? WHERE operation_id = ?
            """, (attempts, now + delay, json.dumps(command, ensure_ascii=False), operation_id))
        return Delivery(operation_id, attempts, command, state == "review")

    def finish(self, delivery, *, problem=None, received_at=None, review=False):
        state = "review" if review else "confirmed" if received_at else "pending"
        with closing(self.drafts.connect()) as db, db:
            db.execute("""
                UPDATE sale_outbox SET state = ?, problem = ?, received_at = ?
                WHERE operation_id = ? AND attempts = ? AND state = ?
            """, (state, problem, received_at, delivery.operation_id, delivery.attempts,
                  "review" if delivery.lookup_only else "pending"))

    def resend(self, info, operation_id):
        # Conservar intentos y comando para consultar primero el ID original.
        if "sell" not in info.permissions:
            return False
        with closing(self.drafts.connect()) as db, db:
            return db.execute("""
                UPDATE sale_outbox SET state = 'pending', problem = NULL, retry_at = 0
                WHERE operation_id = ? AND state = 'review' AND command IS NOT NULL
                  AND operation_id IN (SELECT operation_id FROM local_sale WHERE station_id = ? AND operator_id = ?)
                  AND (problem IN ('reconciliation_required', 'mp_rejected') OR
                       (problem = 'electronic_unverified' AND EXISTS (
                          SELECT 1 FROM json_each(command, '$.payments')
                          WHERE json_extract(value, '$.method') IN ('transfer', 'debit', 'credit_card', 'mercado_pago'))))
            """, (operation_id, str(info.station_id), str(info.operator_id))).rowcount == 1

    def stations(self):
        with closing(self.drafts.connect()) as db:
            return [StationSales(*row) for row in db.execute("""
                SELECT s.station_id, SUM(q.state = 'pending'), SUM(q.state = 'review'), MAX(q.received_at)
                FROM local_sale s JOIN sale_outbox q USING (operation_id) GROUP BY s.station_id
            """)]

    @staticmethod
    def pending_count(db, station_id):
        return db.execute("""
            SELECT count(*) FROM local_sale s JOIN sale_outbox q USING (operation_id)
            WHERE s.station_id = ? AND q.state = 'pending'
        """, (station_id,)).fetchone()[0]

    def problems(self, limit=20):
        with closing(self.drafts.connect()) as db:
            return db.execute("""
                SELECT s.station_id, s.operation_id, q.problem
                FROM local_sale s JOIN sale_outbox q USING (operation_id)
                WHERE q.problem IS NOT NULL ORDER BY (q.state = 'review') DESC, s.occurred_at DESC LIMIT ?
            """, (limit,)).fetchall()


def _receipt_time(receipt, operation_id, operation_type="sale", *, expected_resource=None):
    try:
        kind, origin, resource = (receipt[key] for key in ("operation_type", "operation_id", "resource_id"))
        received_at = _timestamp(receipt["received_at"])
    except (KeyError, TypeError, AttributeError, ValueError):
        raise ArcaError(ArcaProblem.RESPONSE) from None
    if origin != operation_id:
        raise ArcaError(ArcaProblem.RESPONSE)
    if operation_type == "sale":
        expected_resource = operation_id
    valid_resource = (resource == expected_resource if expected_resource is not None
                      else type(resource) is int and 1 <= resource <= 2_147_483_647)
    if kind != operation_type or not valid_resource:
        raise ArcaError(ArcaProblem.RESPONSE, code="operation_id_conflict")
    return received_at.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _canonical(command):
    # ARCA adds the optional null customer and serializes UTC as Z.
    try:
        return {"customer_id": None, "offline_authorization_id": None, **command,
                "occurred_at": _timestamp(command["occurred_at"])}
    except (AttributeError, KeyError, TypeError, ValueError):
        raise ArcaError(ArcaProblem.RESPONSE) from None


def _deliver(transport, delivery, token):
    options = {"operator_token": token, "error_details": True}
    operation_id = delivery.operation_id
    if delivery.lookup_only or delivery.attempts > 1:
        try:
            receipt = transport.request("GET", f"{OPERATIONS_PATH}/{operation_id}", 200, **options)
        except ArcaError as error:
            if delivery.lookup_only or (error.status, error.code) != (404, "not_found"):
                raise
        else:
            return reconciled_sale(transport, delivery.command, receipt, options)
    receipt = transport.request("POST", SALES_PATH, (201, 200), body=delivery.command, **options)
    return _receipt_time(receipt, operation_id)


def reconciled_sale(transport, command, receipt, options):
    operation_id = command["operation_id"]
    received_at = _receipt_time(receipt, operation_id)
    detail = transport.request("GET", f"{SALES_PATH}/{operation_id}", 200,
                               max_response=SALE_DETAIL_LIMIT, **options)
    if _canonical(detail.get("sale")) != _canonical(command):
        raise ArcaError(ArcaProblem.RESPONSE, code="operation_id_conflict")
    return received_at


def sync_next(outbox, transport, session, *, shift_id=None):
    if "sell" not in session.info.permissions:
        return None
    delivery = outbox.claim(session.info, shift_id=shift_id)
    if delivery is None:
        return None
    try:
        received_at = _deliver(transport, delivery, session.token)
    except ArcaError as error:
        if delivery.lookup_only and error.code != "operation_id_conflict":
            # Sigue en revisión. Solo la acción explícita permite un nuevo POST.
            return error.problem
        retry = (error.code == "operation_in_progress" or error.status in (401, 408, 425, 429)
                 or (error.status is not None and error.status >= 500)
                 or (error.status is None and error.code is None))
        problem = (error.code if error.code in REVIEW_MESSAGES else "rejected") if not retry else error.problem.name
        if (error.status == 422 and error.code != "electronic_unverified"
                and any(p["method"] == "mercado_pago" for p in delivery.command["payments"])):
            problem = "mp_rejected"
        outbox.finish(delivery, problem=problem, review=not retry)
        return error.problem
    outbox.finish(delivery, received_at=received_at)
    return None
