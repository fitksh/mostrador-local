"""Consulta y solicitud fiscal para una venta confirmada por ARCA."""

import re
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from uuid import UUID

from mostrador.arca import ArcaError, ArcaProblem
from mostrador.cart import CartError
from mostrador.sale_sync import SALES_PATH

BILL_SALE = "bill_sale"
INVOICE_STATES = {
    "to_check": "Por consultar",
    "unconfirmed": "Resultado de la solicitud sin confirmar",
    "not_requested": "Sin solicitud de factura",
    "queued": "Solicitud de factura en cola",
    "sending": "Facturación en proceso",
    "uncertain": "Resultado fiscal incierto",
    "check_queued": "Consulta fiscal en cola",
    "retry_queued": "Reintento de facturación en cola",
    "prepared": "Solicitud preparada · Requiere revisión",
    "rejected": "Solicitud rechazada",
    "authorized": "Factura autorizada",
}
PAYMENT_STATES = {
    "unknown": "Sin evidencia", "mismatch": "Importe o moneda distintos", "linked": "Vinculado",
    "approved": "Aprobado", "pending": "Pendiente", "authorized": "Autorizado",
    "in_process": "En proceso", "in_mediation": "En mediación", "rejected": "Rechazado",
    "cancelled": "Cancelado", "refunded": "Devuelto", "charged_back": "Con contracargo",
    "partially_refunded": "Devuelto parcialmente",
}
ACTIONS = {
    "request": {"not_requested"},
    "recover": {"uncertain"},
    "retry": {"prepared", "rejected"},
}


def sale_id(text):
    try:
        value = UUID(text.strip())
        if value.version == 4 and str(value) == text.strip().lower():
            return str(value)
    except ValueError:
        pass
    raise CartError("Ingresá el identificador UUID de una venta.") from None


def _amount(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,16}\.[0-9]{2}", value):
        raise ValueError
    return Decimal(value)


def create_billing_schema(db):
    db.execute("""
        CREATE TABLE sale_billing (
            origin TEXT NOT NULL, station_id TEXT NOT NULL, operator_id TEXT NOT NULL, sale_id TEXT NOT NULL,
            state TEXT NOT NULL, request_id TEXT, updated_at TEXT NOT NULL,
            PRIMARY KEY (origin, station_id, operator_id, sale_id)
        )
    """)


@dataclass(frozen=True)
class BillingEntry:
    sale_id: str
    state: str | None
    request_id: str | None
    total: str | None


class BillingStore:
    def __init__(self, drafts, origin, info):
        self.drafts = drafts
        self.scope = (origin, str(info.station_id), str(info.operator_id))

    def entries(self):
        with closing(self.drafts.connect()) as db:
            tracked = db.execute("""
                SELECT b.sale_id, b.state, b.request_id, s.total
                FROM sale_billing b
                LEFT JOIN local_sale s ON s.operation_id = b.sale_id
                   AND s.station_id = b.station_id AND s.operator_id = b.operator_id
                WHERE b.origin = ? AND b.station_id = ? AND b.operator_id = ?
                ORDER BY b.state IN ('authorized', 'not_requested') ASC, b.updated_at DESC
            """, self.scope).fetchall()
            recent = db.execute("""
                SELECT s.operation_id, NULL, NULL, s.total
                FROM local_sale s JOIN sale_outbox q USING (operation_id)
                WHERE s.station_id = ? AND s.operator_id = ? AND q.state = 'confirmed'
                ORDER BY s.occurred_at DESC LIMIT 20
            """, self.scope[1:]).fetchall()
        entries = {row[0]: BillingEntry(*row) for row in tracked}
        for row in recent:
            entries.setdefault(row[0], BillingEntry(*row))
        return entries

    def remember(self, identifier):
        with closing(self.drafts.connect()) as db, db:
            db.execute("""
                INSERT INTO sale_billing VALUES (?, ?, ?, ?, 'to_check', NULL, ?)
                ON CONFLICT DO NOTHING
            """, (*self.scope, identifier, datetime.now(timezone.utc).isoformat()))

    def record(self, identifier, state, request_id):
        with closing(self.drafts.connect()) as db, db:
            db.execute("""
                UPDATE sale_billing SET state = ?, request_id = ?, updated_at = ?
                WHERE origin = ? AND station_id = ? AND operator_id = ? AND sale_id = ?
            """, (state, request_id, datetime.now(timezone.utc).isoformat(), *self.scope, identifier))


@dataclass(frozen=True)
class Invoice:
    state: str
    request_id: str | None
    total: Decimal
    document_available: bool
    message: str | None


@dataclass(frozen=True)
class Payment:
    reference: str
    amount: Decimal
    state: str


class BillingClient:
    def __init__(self, transport, session, identifier):
        self.transport = transport
        self.session = session
        self.identifier = sale_id(identifier)
        self.path = f"{SALES_PATH}/{self.identifier}"
        self.options = dict(operator_token=session.token, error_details=True)

    def payments(self):
        response = self.transport.request("GET", self.path + "/payments", 200, **self.options)
        try:
            rows = response["items"]
            if not isinstance(rows, list):
                raise ValueError
            payments = []
            for row in rows:
                reference, state = row["reference"], row["state"]
                if not isinstance(reference, str) or not reference.isprintable() or state not in PAYMENT_STATES:
                    raise ValueError
                payments.append(Payment(reference, _amount(row["amount"]), state))
            return payments
        except (KeyError, TypeError, ValueError):
            raise ArcaError(ArcaProblem.RESPONSE) from None

    def invoice(self, action=None):
        if action is not None and action not in ACTIONS:
            raise CartError("La acción de facturación no está disponible.")
        path = self.path + "/invoice"
        if action in ("recover", "retry"):
            path += "/" + action
        response = self.transport.request("POST" if action else "GET", path, 200, **self.options)
        try:
            state, request_id = response["state"], response["request_id"]
            pdf, message = response["pdf_path"], response["message"]
            if (response["sale_id"] != self.identifier or state not in INVOICE_STATES
                    or state in ("to_check", "unconfirmed")
                    or ((state == "not_requested") != (request_id is None))
                    or (action is not None and request_id is None)
                    or (request_id is not None and sale_id(request_id) != request_id)
                    or (pdf is not None and (state != "authorized" or pdf != self.path + "/invoice/pdf"))
                    or (message is not None and not isinstance(message, str))):
                raise ValueError
            return Invoice(state, request_id, _amount(response["total"]), pdf is not None,
                           message[:500] if message else None)
        except (KeyError, TypeError, AttributeError, ValueError):
            raise ArcaError(ArcaProblem.RESPONSE) from None

    def pdf(self):
        return self.transport.download_pdf(self.path + "/invoice/pdf", self.session)
