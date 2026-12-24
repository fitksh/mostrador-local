"""Operaciones de Fiados y recuperación de confirmaciones."""

import json
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from time import time
from uuid import uuid4

from mostrador.arca import ArcaError, ArcaProblem
from mostrador.cart import CartError
from mostrador.cash import require_unpaused
from mostrador.checkout import ELECTRONIC_METHODS, SaleReceipt, ZERO, save_sale, whole_pesos
from mostrador.credit_accounts import apply_confirmation
from mostrador.recovery_log import remember_person
from mostrador.fiados import CUSTOMERS, Account, FiadosClient
from mostrador.sale_sync import NETWORK_DOWN, OPERATIONS_PATH, SALES_PATH, _receipt_time, _wire_sale, reconciled_sale


SELL_ON_ACCOUNT = "sell_on_account"
COLLECT_CREDIT = "collect_credit"
REJECTIONS = {
    "insufficient_balance": "El abono supera el saldo vigente.",
    "electronic_unverified": "ARCA no pudo verificar la acreditación electrónica.",
    "invalid_request": "ARCA rechazó los datos de la operación.",
    "not_found": "ARCA no encontró la cuenta o el turno de la operación.",
    "shift_conflict": "El turno de la operación está cerrado.",
    "reconciliation_required": "ARCA requiere revisar el turno, la hora o la secuencia de esta operación.",
}


def create_credit_schema(db):
    db.execute("""
        CREATE TABLE credit_operation (
            operation_id TEXT PRIMARY KEY NOT NULL,
            kind TEXT NOT NULL CHECK (kind IN ('sale', 'credit_payment')),
            origin TEXT NOT NULL,
            order_id TEXT UNIQUE REFERENCES draft_order(id),
            command TEXT NOT NULL,
            sale_row TEXT,
            attempts INTEGER NOT NULL DEFAULT 0,
            retry_at REAL NOT NULL DEFAULT 0,
            received_at TEXT
        )
    """)
    db.execute("""
        CREATE UNIQUE INDEX one_pending_collection ON credit_operation(kind)
        WHERE kind = 'credit_payment' AND received_at IS NULL
    """)


@dataclass(frozen=True)
class PendingCredit:
    kind: str
    origin: str
    command: dict
    attempts: int
    retry_at: float
    lookup_only: bool = False

    @property
    def id(self):
        return self.command["operation_id"]

    @property
    def customer_id(self):
        return self.command["customer_id"]


@dataclass(frozen=True)
class CreditResult:
    state: str
    message: str
    account: Account | None = None
    sale: SaleReceipt | None = None
    problem: ArcaProblem | None = None


def collection_payments(amount, electronic):
    cash = amount
    payments = []
    if electronic is not None:
        method, part, reference = electronic
        if (method not in ELECTRONIC_METHODS or not part.is_finite() or not ZERO < part <= amount
                or part != part.quantize(Decimal("0.01"))
                or (method == "mercado_pago" and not reference.strip())
                or len(reference) > 160 or not reference.isprintable()):
            raise CartError("Ingresá el importe electrónico y una referencia de acreditación válida.")
        payments.append(dict(method=method, amount=f"{part:.2f}", status="confirmed", confirmation_reference=reference))
        cash -= part
    if cash:
        payments.append(dict(method="cash", amount=f"{cash:.2f}", tendered=f"{cash:.2f}", change="0.00"))
    return payments


class CreditCheckout:
    def __init__(self, drafts):
        self.drafts = drafts

    def pending(self, order_id=None, *, customer_id=None, origin=None, station_id=None):
        with closing(self.drafts.connect()) as db:
            row = db.execute("""
                SELECT kind, origin, command, attempts, retry_at, lookup_only FROM credit_operation
                WHERE received_at IS NULL AND (
                    (kind='sale' AND (order_id=?1 OR replace(operation_id, '-', '')=?1)) OR
                    (?1 IS NULL AND kind='credit_payment' AND json_extract(command, '$.offline') IS NOT 1
                     AND (?2 IS NULL OR json_extract(command, '$.customer_id')=?2)
                     AND (?3 IS NULL OR origin=?3) AND (?4 IS NULL OR json_extract(command, '$.station_id')=?4)))
                ORDER BY rowid LIMIT 1
            """, (order_id, customer_id, origin, station_id)).fetchone()
        return PendingCredit(*row[:2], json.loads(row[2]), *row[3:]) if row else None

    def next_offline(self, origin, session):
        # El primer movimiento pendiente de cada cuenta mantiene el orden,
        # incluso si lo tiene que consultar otro operador o está en revisión.
        permissions = session.info.permissions
        with closing(self.drafts.connect()) as db:
            row = db.execute("""
                SELECT kind, origin, command, attempts, retry_at, lookup_only FROM credit_operation
                WHERE rowid IN (
                    SELECT MIN(rowid) FROM credit_operation
                    WHERE origin=? AND json_extract(command, '$.station_id')=? AND received_at IS NULL
                    GROUP BY json_extract(command, '$.customer_id')
                )
                  AND json_extract(command, '$.operator_id')=? AND retry_at <= ?
                  AND json_type(command, '$.customer_id')='integer' AND (review IS NULL OR lookup_only)
                  AND ((kind='sale' AND ?) OR (kind='credit_payment' AND ?))
                  AND (json_extract(command, '$.offline')=1 OR
                       order_id IN (SELECT id FROM draft_order WHERE state='paused'))
                ORDER BY retry_at, rowid LIMIT 1
            """, (origin, str(session.info.station_id), str(session.info.operator_id), time(),
                  SELL_ON_ACCOUNT in permissions and "sell" in permissions, COLLECT_CREDIT in permissions)).fetchone()
        return PendingCredit(*row[:2], json.loads(row[2]), *row[3:]) if row else None

    @staticmethod
    def _check_account(db, origin, command):
        if not command.get("offline") and db.execute("""
            SELECT 1 FROM credit_operation WHERE origin=? AND received_at IS NULL
              AND json_extract(command, '$.station_id')=? AND json_extract(command, '$.customer_id')=?
        """, (origin, command["station_id"], command["customer_id"])).fetchone():
            raise CartError("Hay una compra o un abono sin confirmar en esta cuenta. Revisá Envío de ventas.")

    def stage_sale(self, origin, db, row, order_id, account=None):
        operation_id, _, station, operator, shift, _, _, occurred, sequence, total, _, _, snapshot = row
        command = _wire_sale((operation_id, station, operator, shift, occurred, sequence, total, snapshot))
        self._check_account(db, origin, command)
        remember_person(db, origin, command, account)
        db.execute("""
            INSERT INTO credit_operation (operation_id, kind, origin, order_id, command, sale_row)
            VALUES (?, 'sale', ?, ?, ?, ?)
        """, (operation_id, origin, None if command.get("offline") else order_id, json.dumps(command), json.dumps(row)))
        if command.get("offline"):
            db.execute("DELETE FROM draft_order WHERE id = ?", (order_id,))

    def stage_collection(self, origin, session, shift_id, account, amount, electronic=None, *, offline=False):
        whole_pesos(amount, account.balance)
        if offline and electronic:
            raise CartError("Sin conexión solo podés cobrar abonos en efectivo.")
        payments = collection_payments(amount, electronic)
        command = dict(operation_id=str(uuid4()), station_id=str(session.info.station_id),
                       operator_id=str(session.info.operator_id), shift_id=str(shift_id),
                       occurred_at=datetime.now(timezone.utc).isoformat(), customer_id=account.customer_id,
                       amount=f"{amount:.2f}", payments=payments)
        if offline:
            command["offline"] = True
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            require_unpaused(db, session.info.station_id, shift_id)
            self._check_account(db, origin, command)
            remember_person(db, origin, command, account)
            active = getattr(session.info, "active_cash_shift", None)
            register = getattr(session.info, "cash_register_id", None)
            if active and register and str(active.shift_id) == str(shift_id):
                db.execute("INSERT OR IGNORE INTO recovery_shift VALUES (?, ?, ?, ?)",
                           (str(shift_id), str(register), active.business_date.isoformat(), active.opened_at.isoformat()))
            db.execute("""
                INSERT INTO credit_operation (operation_id, kind, origin, command)
                VALUES (?, 'credit_payment', ?, ?)
            """, (command["operation_id"], origin, json.dumps(command)))
        return PendingCredit("credit_payment", origin, command, 0, 0)

    def _finish(self, pending, command_attempt, received_at):
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT order_id, sale_row FROM credit_operation
                WHERE operation_id = ? AND attempts = ? AND received_at IS NULL
            """, (pending.id, command_attempt)).fetchone()
            if row is None:
                raise CartError("La operación cambió. Volvé a consultar su resultado.")
            order_id, serialized = row
            if received_at:
                apply_confirmation(db, pending.origin, pending.command)
            if serialized is not None and received_at:
                sale = json.loads(serialized)
                if pending.command.get("offline"):
                    snapshot = json.loads(sale[12])
                    snapshot["customer_id"] = pending.customer_id
                    sale[12] = json.dumps(snapshot, ensure_ascii=False)
                save_sale(db, sale)
                db.execute("""
                    INSERT INTO sale_outbox (operation_id, state, attempts, command, received_at)
                    VALUES (?, 'confirmed', ?, ?, ?)
                """, (pending.id, command_attempt, json.dumps(pending.command), received_at))
                db.execute("DELETE FROM credit_operation WHERE operation_id = ?", (pending.id,))
                db.execute("DELETE FROM draft_order WHERE id = ?", (order_id,))
                return SaleReceipt(pending.id, Decimal(sale[9]), Decimal(sale[11]))
            if received_at:
                db.execute("UPDATE credit_operation SET received_at = ? WHERE operation_id = ?", (received_at, pending.id))
            else:
                db.execute("DELETE FROM credit_operation WHERE operation_id = ?", (pending.id,))
            return None

    def _review(self, pending, attempt, reason, *, lookup=False):
        with closing(self.drafts.connect()) as db, db:
            db.execute("""UPDATE credit_operation SET review=?, lookup_only=?, retry_at=?
                          WHERE operation_id=? AND attempts=? AND received_at IS NULL""",
                       (reason, lookup, time() + 30, pending.id, attempt))
        return CreditResult("review", f"{pending.id} · {reason}")

    def _lookup_error(self, pending, error):
        if error.code == "operation_id_conflict":
            return self._review(pending, pending.attempts, "ARCA tiene otro contenido para este ID.")
        if error.status == 403 or error.problem is ArcaProblem.FORBIDDEN:
            return self._review(pending, pending.attempts, "Falta permiso para consultar la operación.")
        with closing(self.drafts.connect()) as db, db:
            db.execute("""UPDATE credit_operation SET retry_at=MAX(retry_at, ?)
                          WHERE operation_id=? AND attempts=? AND received_at IS NULL""",
                       (time() + 30, pending.id, pending.attempts))
        return self._uncertain(pending, error)

    def deliver(self, transport, session, pending):
        if (pending.origin, pending.command["station_id"], pending.command["operator_id"]) != (
            transport.station.origin, str(session.info.station_id), str(session.info.operator_id)
        ):
            raise CartError("Consultá la operación desde el servidor, puesto y operador originales.")
        options = dict(operator_token=session.token, error_details=True)
        api = FiadosClient(transport, session)
        if pending.attempts:
            try:
                receipt = transport.request("GET", f"{OPERATIONS_PATH}/{pending.id}", 200, **options)
            except ArcaError as error:
                if pending.lookup_only or (error.status, error.code) != (404, "not_found"):
                    return self._lookup_error(pending, error)
            else:
                try:
                    received_at = (reconciled_sale(transport, pending.command, receipt, options)
                                   if pending.kind == "sale" else _receipt_time(receipt, pending.id, pending.kind))
                except ArcaError as error:
                    return self._lookup_error(pending, error)
                return self._confirmed(api, pending, pending.attempts, received_at)
        now = time()
        if pending.retry_at > now:
            return CreditResult("pending", f"ARCA todavía no informó el resultado de {pending.id}. "
                                "Volvé a consultar en unos segundos.")
        attempt = pending.attempts + 1
        delay = min(300, 5 * 2 ** min(attempt - 1, 6))
        with closing(self.drafts.connect()) as db, db:
            claimed = db.execute("""
                UPDATE credit_operation SET attempts = ?, retry_at = ?
                WHERE operation_id = ? AND attempts = ? AND received_at IS NULL AND review IS NULL
                  AND rowid = (
                      SELECT MIN(rowid) FROM credit_operation WHERE origin=? AND received_at IS NULL
                        AND json_extract(command, '$.station_id')=? AND json_extract(command, '$.customer_id')=?
                  )
            """, (attempt, now + delay, pending.id, pending.attempts, pending.origin,
                  pending.command["station_id"], pending.customer_id)).rowcount
        if not claimed:
            raise CartError("La operación cambió. Volvé a consultar su resultado.")
        path = SALES_PATH if pending.kind == "sale" else f"{CUSTOMERS}/{pending.customer_id}/payments"
        try:
            receipt = transport.request("POST", path, (201, 200), body=pending.command, **options)
            received_at = _receipt_time(receipt, pending.id, pending.kind)
        except ArcaError as error:
            if error.code == "operation_id_conflict":
                return self._review(pending, attempt, "ARCA tiene otro contenido para este ID.")
            if error.status == 403 or error.problem is ArcaProblem.FORBIDDEN:
                return self._review(pending, attempt, "Falta permiso para enviar la operación.")
            if error.status in (404, 409, 422) and error.code in REJECTIONS:
                if error.code == "reconciliation_required" and pending.kind == "sale":
                    return self._review(pending, attempt, REJECTIONS[error.code], lookup=True)
                with closing(self.drafts.connect()) as db:
                    parked = db.execute("""SELECT 1 FROM credit_operation c JOIN draft_order d ON d.id=c.order_id
                                           WHERE c.operation_id=? AND d.state='paused'""", (pending.id,)).fetchone()
                if pending.command.get("offline") or parked:
                    return self._review(pending, attempt, REJECTIONS[error.code])
                self._finish(pending, attempt, None)
                account, problem = self._balance(api, pending.customer_id)
                message = REJECTIONS[error.code]
                if error.code == "invalid_request" and error.detail == "La compra supera el límite de crédito de la cuenta.":
                    message = error.detail
                return CreditResult("rejected", message, account, problem=problem)
            return self._uncertain(pending, error)
        return self._confirmed(api, pending, attempt, received_at)

    @staticmethod
    def _balance(api, customer_id):
        try:
            return api.account(customer_id), None
        except ArcaError as error:
            return None, error.problem

    @staticmethod
    def _uncertain(pending, error):
        message = f"Resultado sin confirmar · {pending.id}. Consultá el resultado de esta misma operación."
        problem = error.problem if error.problem in NETWORK_DOWN or error.problem is ArcaProblem.AUTH else None
        return CreditResult("pending", message, problem=problem)

    def _confirmed(self, api, pending, attempt, received_at):
        sale = self._finish(pending, attempt, received_at)
        if pending.command.get("offline"):
            return CreditResult("confirmed", f"Confirmado en ARCA · {pending.id}", sale=sale)
        account, problem = self._balance(api, pending.customer_id)
        return CreditResult("confirmed", f"Confirmado en ARCA · {pending.id}", account, sale, problem)
