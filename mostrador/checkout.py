"""Cobro local del puesto. La cola comparte la transacción de la venta."""

import json
import re
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from time import time
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from mostrador.arca import OfflineCash
from mostrador.cart import CartError, plain_amount
from mostrador.cash import require_unpaused, sequence_floor

if TYPE_CHECKING:
    from mostrador.drafts import DraftOrder, DraftStore


ELECTRONIC_METHODS = {
    "transfer": "Transferencia",
    "debit": "Débito",
    "credit_card": "Crédito",
    "mercado_pago": "Mercado Pago",
}
ZERO = Decimal("0.00")
MONEY_LIMIT = Decimal("1e16")
MAX_LINES = 200
MAX_PAYMENTS = 20
QR_UNPAID = ("canceled", "expired", "failed")
QR_PENDING = ("creating", "waiting", "verifying", "review")


def create_checkout_schema(db):
    db.execute("""
        CREATE TABLE local_sale (
            operation_id TEXT PRIMARY KEY NOT NULL,
            draft_revision INTEGER NOT NULL,
            station_id TEXT NOT NULL,
            operator_id TEXT NOT NULL,
            shift_id TEXT NOT NULL,
            cash_register_id TEXT NOT NULL,
            business_date TEXT NOT NULL,
            occurred_at TEXT NOT NULL,
            station_sale_seq INTEGER NOT NULL CHECK (station_sale_seq > 0),
            total TEXT NOT NULL,
            cash_received TEXT NOT NULL,
            change TEXT NOT NULL,
            snapshot TEXT NOT NULL,
            UNIQUE (station_id, shift_id, station_sale_seq)
        )
    """)
    for action in ("UPDATE", "DELETE"):
        db.execute(f"""
            CREATE TRIGGER immutable_sale_{action.lower()} BEFORE {action} ON local_sale
            BEGIN SELECT RAISE(ABORT, 'La venta local es inmutable'); END
        """)
    db.execute("""
        CREATE TABLE sale_outbox (
            operation_id TEXT PRIMARY KEY NOT NULL REFERENCES local_sale(operation_id),
            state TEXT NOT NULL DEFAULT 'pending'
        )
    """)
    # The attempt survives conversion of its draft into a sale, including its reference.
    db.execute("""
        CREATE TABLE electronic_attempt (
            id TEXT PRIMARY KEY NOT NULL,
            order_id TEXT NOT NULL,
            station_id TEXT NOT NULL,
            shift_id TEXT NOT NULL,
            method TEXT NOT NULL,
            amount TEXT NOT NULL,
            confirmation_reference TEXT,
            declared_reference TEXT,
            UNIQUE (method, confirmation_reference)
        )
    """)
    db.execute("CREATE INDEX electronic_attempt_order ON electronic_attempt(order_id)")
    create_qr_schema(db)


def create_qr_schema(db):
    # El UUID del intento electrónico es también el request_id de ArcaDyS.
    db.execute("""CREATE TABLE IF NOT EXISTS qr_attempt (
        request_id TEXT PRIMARY KEY NOT NULL REFERENCES electronic_attempt(id) ON DELETE CASCADE,
        started_at INTEGER NOT NULL, state TEXT, manual_reference TEXT)""")


@dataclass(frozen=True)
class SaleContext:
    station_id: UUID
    operator_id: UUID
    shift_id: UUID
    cash_register_id: UUID
    business_date: date
    offline_cash: OfflineCash | None = field(default=None, compare=False)
    offline: bool = field(default=False, compare=False)


@dataclass(frozen=True)
class ElectronicAttempt:
    id: str
    station_id: str
    shift_id: str
    method: str
    amount: Decimal
    reference: str | None
    declared: bool = False
    qr_started_at: int | None = None
    qr_state: str | None = None
    manual_reference: str | None = None


@dataclass(frozen=True)
class SaleReceipt:
    operation_id: str
    total: Decimal
    change: Decimal


def read_amount(text: str) -> Decimal:
    """Lee '1000', '1.000' (con puntos de miles), '1000,50', '1.000,50' o '1000.50'."""
    text = plain_amount(text)
    if not re.fullmatch(r"[0-9]{1,16}(?:[,.][0-9]{1,2})?", text):
        raise CartError("Ingresá un importe válido, por ejemplo 1.500.")
    return Decimal(text.replace(",", ".")).quantize(Decimal("0.01"))


def confirmed_electronic(attempts: list[ElectronicAttempt]) -> Decimal:
    return sum((attempt.amount for attempt in attempts if attempt.reference is not None), ZERO)


def cash_summary(balance: Decimal, received: Decimal) -> tuple[Decimal, Decimal]:
    if not received.is_finite() or not ZERO <= received < MONEY_LIMIT or received != received.quantize(Decimal("0.01")):
        raise CartError("El importe recibido no es válido.")
    if balance == ZERO and received:
        raise CartError("El saldo ya está cubierto. Dejá en cero el efectivo recibido.")
    return max(balance - received, ZERO), max(received - balance, ZERO)


def whole_pesos(amount, limit):
    if not amount.is_finite() or not ZERO < amount <= limit or amount >= MONEY_LIMIT or amount != int(amount):
        raise CartError("Ingresá un importe positivo en pesos enteros que cubra como máximo el saldo.")
    return amount


def save_sale(db, row):
    db.execute("""
        INSERT INTO local_sale (
            operation_id, draft_revision, station_id, operator_id, shift_id, cash_register_id, business_date,
            occurred_at, station_sale_seq, total, cash_received, change, snapshot
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
    """, row)


class CheckoutStore:
    def __init__(self, drafts: "DraftStore"):
        self.drafts = drafts

    @staticmethod
    def _attempts(db, order_id: str) -> list[ElectronicAttempt]:
        rows = db.execute("""
            SELECT id, station_id, shift_id, method, amount, COALESCE(declared_reference, confirmation_reference),
                   declared_reference IS NOT NULL, q.started_at, q.state, q.manual_reference
            FROM electronic_attempt e LEFT JOIN qr_attempt q ON q.request_id = e.id
            WHERE order_id = ? ORDER BY e.rowid
        """, (order_id,))
        return [ElectronicAttempt(id_, station, shift, method, Decimal(amount), reference, bool(declared), *qr)
                for id_, station, shift, method, amount, reference, declared, *qr in rows]

    def attempts(self, order_id: str) -> list[ElectronicAttempt]:
        with closing(self.drafts.connect()) as db:
            return self._attempts(db, order_id)

    @staticmethod
    def check_turn(attempts, context):
        if any((attempt.station_id, attempt.shift_id) != (str(context.station_id), str(context.shift_id))
               for attempt in attempts):
            raise CartError("El pago electrónico pertenece a otro turno o puesto. Revisalo antes de cobrar.")

    @staticmethod
    def _check_order(order):
        if not ZERO < order.total < MONEY_LIMIT:
            raise CartError("El pedido debe tener un total positivo de hasta 16 dígitos enteros.")
        if len(order.lines) > MAX_LINES:
            raise CartError(f"El cobro admite hasta {MAX_LINES} renglones por venta.")

    @staticmethod
    def _check_not_submitted(db, order_id):
        if db.execute("SELECT 1 FROM credit_operation WHERE order_id = ?", (order_id,)).fetchone():
            raise CartError("La compra fiada espera confirmación. Consultá su resultado antes de volver a cobrar.")

    def declare_payment(self, order, context, method, amount, reference=""):
        if method not in ("transfer", "debit", "credit_card"):
            raise CartError("Este medio requiere verificar la acreditación.")
        reference = reference.strip()
        if len(reference) > 160 or not reference.isprintable():
            raise CartError("Usá una referencia de hasta 160 caracteres.")
        self._add_payment(order, context, method, whole_pesos(amount, order.total), reference)

    def start_attempt(self, order: "DraftOrder", context: SaleContext, method: str, amount: Decimal):
        self._add_payment(order, context, method, amount, None)

    def start_qr(self, order, context, amount):
        self._add_payment(order, context, "mercado_pago", amount, None, qr=True)

    def _add_payment(self, order, context, method, amount, declared_reference, *, qr=False):
        if context.offline:
            raise CartError("Verificá la conexión con ARCA para registrar pagos electrónicos.")
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            require_unpaused(db, context.station_id, context.shift_id)
            self._check_not_submitted(db, order.id)
            current = self.drafts.for_checkout(db, order)
            self._check_order(current)
            attempts = self._attempts(db, order.id)
            self.check_turn(attempts, context)
            if any(attempt.reference is None for attempt in attempts):
                raise CartError("Resolvé el intento electrónico pendiente antes de agregar otro.")
            if method not in ELECTRONIC_METHODS:
                raise CartError("Elegí un medio de pago electrónico.")
            balance = current.total - confirmed_electronic(attempts)
            if not amount.is_finite() or not ZERO < amount <= balance or amount != amount.quantize(Decimal("0.01")):
                raise CartError("El importe electrónico debe ser positivo y no superar el saldo.")
            if len(attempts) + 1 + (amount < balance) > MAX_PAYMENTS:
                raise CartError(f"El cobro admite hasta {MAX_PAYMENTS} pagos por venta.")
            attempt_id = str(uuid4()) if qr else uuid4().hex
            db.execute("""
                INSERT INTO electronic_attempt (id, order_id, station_id, shift_id, method, amount, declared_reference)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            """, (attempt_id, order.id, str(context.station_id), str(context.shift_id), method, f"{amount:.2f}",
                  declared_reference))
            if qr:
                db.execute("INSERT INTO qr_attempt (request_id, started_at) VALUES (?, ?)", (attempt_id, int(time())))

    def apply_qr(self, order, context, attempt, result):
        state, reference = result.get("state"), result.get("reference")
        if (attempt.qr_started_at is None or result.get("request_id") != attempt.id
                or result.get("amount") != f"{attempt.amount:.2f}"
                or state not in (*QR_PENDING, *QR_UNPAID, "approved")
                or (state == "approved" and not isinstance(reference, str))):
            raise CartError("La respuesta del QR no coincide con el cobro. Pedí ayuda y no vuelvas a cobrar.")
        if state != attempt.qr_state:
            self._resolve_attempt(order, context, attempt.id, reference if state == "approved" else None,
                                  qr_state=state)
        return state

    def reject_qr_creation(self, order, context, attempt_id):
        self._resolve_attempt(order, context, attempt_id, None, qr_state="rejected")

    def save_qr_reference(self, order, context, attempt_id, reference):
        self._resolve_attempt(order, context, attempt_id, reference, qr_state="manual")

    def resolve_attempt(self, order: "DraftOrder", context: SaleContext, attempt_id: str, reference: str | None):
        self._resolve_attempt(order, context, attempt_id, reference)

    def _resolve_attempt(self, order, context, attempt_id, reference, *, qr_state=None):
        if context.offline and qr_state != "manual":
            raise CartError("Verificá la conexión con ARCA para resolver pagos electrónicos.")
        if reference is not None:
            reference = reference.strip()
            if not 1 <= len(reference) <= 160 or not reference.isprintable():
                raise CartError("Ingresá una referencia de confirmación de hasta 160 caracteres.")
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._check_not_submitted(db, order.id)
            self.drafts.for_checkout(db, order)
            attempts = self._attempts(db, order.id)
            self.check_turn(attempts, context)
            pending = next((item for item in attempts if item.id == attempt_id and item.reference is None), None)
            if pending is None:
                raise CartError("El intento cambió. Volvé a abrir Cobrar.")
            if pending.qr_started_at is not None:
                if qr_state == "manual" and reference:
                    # El número anotado no acredita el pago ni libera el pedido.
                    db.execute("UPDATE qr_attempt SET manual_reference = ? WHERE request_id = ?",
                               (reference, attempt_id))
                    return
                if qr_state in QR_PENDING:
                    db.execute("UPDATE qr_attempt SET state = ? WHERE request_id = ?", (qr_state, attempt_id))
                    return
                creation_rejected = qr_state == "rejected" and pending.qr_state is None and not pending.manual_reference
                if qr_state == "approved" and reference:
                    db.execute("UPDATE qr_attempt SET state = 'approved' WHERE request_id = ?", (attempt_id,))
                elif not creation_rejected and qr_state not in QR_UNPAID:
                    raise CartError("Esperá a que ArcaDyS confirme cómo terminó el QR.")
            elif qr_state is not None:
                raise CartError("Este intento no corresponde a un QR.")
            if reference is None:
                db.execute("DELETE FROM electronic_attempt WHERE id = ?", (attempt_id,))
            else:
                if db.execute("""
                    SELECT 1 FROM electronic_attempt WHERE method = ? AND confirmation_reference = ?
                """, (pending.method, reference)).fetchone():
                    raise CartError("Esa referencia ya está asociada a un pago de este medio.")
                db.execute("UPDATE electronic_attempt SET confirmation_reference = ? WHERE id = ?",
                           (reference, attempt_id))

    def confirm(self, order: "DraftOrder", context: SaleContext, cash_received: Decimal,
                catalog_revision: str | None, *, displayed_attempts: list[ElectronicAttempt],
                credit=None, stage=None) -> SaleReceipt:
        operation_id = str(UUID(order.id))
        origin = (str(context.station_id), str(context.operator_id), str(context.shift_id),
                  str(context.cash_register_id), context.business_date.isoformat())
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("""
                SELECT draft_revision, station_id, operator_id, shift_id, cash_register_id, business_date,
                       cash_received, total, change
                FROM local_sale WHERE operation_id = ?
            """, (operation_id,)).fetchone()
            if saved is not None:
                revision, *saved_origin, received, total, change = saved
                if credit is not None or (revision, tuple(saved_origin), Decimal(received)) != (
                    order.revision, origin, cash_received
                ):
                    raise CartError("El pedido ya tiene una venta registrada con otros datos.")
                return SaleReceipt(operation_id, Decimal(total), Decimal(change))

            require_unpaused(db, context.station_id, context.shift_id)
            self._check_not_submitted(db, order.id)
            current = self.drafts.for_checkout(db, order)
            self._check_order(current)
            attempts = self._attempts(db, order.id)
            if attempts != displayed_attempts:
                raise CartError("Cambió el reparto de pagos. Volvé a abrir Cobrar para revisar los importes.")
            self.check_turn(attempts, context)
            if any(attempt.reference is None for attempt in attempts):
                raise CartError("Hay un intento electrónico pendiente. Resolvelo antes de guardar la venta.")
            occurred_at = datetime.now(timezone.utc)
            grant = context.offline_cash
            valid_grant = grant is not None and grant.valid_at(occurred_at)
            if context.offline and (attempts or not catalog_revision or not valid_grant):
                raise CartError("Sin conexión podés guardar efectivo o fiado con autorización y catálogo de venta vigentes.")
            total = current.total
            balance = total - confirmed_electronic(attempts)
            if credit is not None:
                customer_id, credit_amount = credit
                balance -= whole_pesos(credit_amount, balance)
            due, change = cash_summary(balance, cash_received)
            if due:
                raise CartError("El importe recibido no cubre el saldo del pedido.")

            last, = db.execute("""
                SELECT COALESCE(MAX(station_sale_seq), 0) FROM local_sale WHERE station_id = ? AND shift_id = ?
            """, (origin[0], origin[2])).fetchone()
            # Desde la versión 11 puede haber varias ventas fiadas aún sin recibo.
            if db.execute("PRAGMA user_version").fetchone()[0] >= 11:
                reserved, = db.execute("""
                    SELECT COALESCE(MAX(json_extract(command, '$.station_sale_seq')), 0) FROM credit_operation
                    WHERE kind = 'sale' AND json_extract(command, '$.station_id') = ?
                          AND json_extract(command, '$.shift_id') = ?
                """, (origin[0], origin[2])).fetchone()
                last = max(last, reserved)
            if db.execute("PRAGMA user_version").fetchone()[0] >= 12:
                last = max(last, sequence_floor(db, origin[0], origin[2], require_checked=True))
            sequence = last + 1
            payments = [dict(method=item.method, amount=f"{item.amount:.2f}", status="declared" if item.declared else "confirmed",
                             confirmation_reference=item.reference) for item in attempts]
            if balance:
                payments.append(dict(method="cash", amount=f"{balance:.2f}", tendered=f"{cash_received:.2f}",
                                     change=f"{change:.2f}"))
            if credit is not None:
                payments.append(dict(method="on_account", amount=f"{credit_amount:.2f}"))
            if len(payments) > MAX_PAYMENTS:
                raise CartError(f"El cobro admite hasta {MAX_PAYMENTS} pagos por venta.")
            lines = [dict(asdict(line), reference_price=f"{line.reference_price:.2f}", amount=f"{line.amount:.2f}")
                     for line in current.lines]
            snapshot_data = dict(currency="ARS", catalog_revision=catalog_revision, lines=lines, payments=payments)
            if credit is not None:
                snapshot_data["customer_id"] = customer_id
                if context.offline:
                    snapshot_data["offline"] = True
            if valid_grant and (credit is None or not context.offline):
                snapshot_data["offline_authorization_id"] = str(grant.authorization_id)
                snapshot_data["supports_sale_origin"] = grant.supports_sale_origin
            snapshot = json.dumps(snapshot_data, ensure_ascii=False)
            row = (operation_id, current.revision, *origin, occurred_at.isoformat(), sequence,
                   f"{total:.2f}", f"{cash_received:.2f}", f"{change:.2f}", snapshot)
            if credit is None:
                save_sale(db, row)
                db.execute("INSERT INTO sale_outbox (operation_id) VALUES (?)", (operation_id,))
                db.execute("DELETE FROM draft_order WHERE id = ?", (order.id,))
            else:
                stage(db, row, order.id)
        return SaleReceipt(operation_id, total, change)
