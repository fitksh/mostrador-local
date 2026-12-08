"""Altas internas en DYS y avisos de reposición en ARCA."""

import http.client
import json
import re
import ssl
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from threading import Event, Timer
from uuid import uuid4

from mostrador import sync
from mostrador.arca import POS_PREFIX, ArcaError, ArcaProblem, _timestamp
from mostrador.branding import APP_NAME
from mostrador.cart import CartError
from mostrador.catalog import SALE_UNITS
from mostrador.credentials import CredentialError, read_generic, write_generic

CREATE_PATH = "/api/internal/mostrador/v2/products/"
RESTOCK_PATH = POS_PREFIX + "restock/needs"
REPORT_SHORTAGE = "report_shortage"
RESTOCK_STATES = {"pending": "Pendiente", "ordered": "Pedido", "received": "Recibido", "cancelled": "Cancelado"}
REPLY_LIMIT = 64 * 1024
INTAKE_TIMEOUT = 7


def _text(value, maximum, field):
    value = value.strip()
    if len(value) > maximum or (value and not value.isprintable()):
        raise CartError(f"Revisá {field} (hasta {maximum} caracteres).")
    return value


def product_fields(category, name, presentation, barcode, mode, unit, price):
    category = category.partition(" · ")[0].strip()
    if not re.fullmatch(r"[1-9][0-9]{0,18}", category) or int(category) > 2**63 - 1:
        raise CartError("Elegí un rubro activo o ingresá su ID.")
    name = _text(name, 180, "el nombre")
    if not name:
        raise CartError("Ingresá un nombre para la ficha.")
    if mode not in ("unit", "weight") or unit not in SALE_UNITS or (mode == "weight" and unit not in ("kg", "100 gr")):
        raise CartError("Para una ficha por peso elegí kg o 100 gr.")
    price = price.strip()
    if not re.fullmatch(r"[0-9]{1,12}", price):
        raise CartError("Ingresá el precio en pesos enteros. Usá 0 si está pendiente.")
    return dict(category_id=int(category), name=name, presentation=_text(presentation, 500, "la presentación"),
                barcode=_text(barcode, 100, "el código de barras"), sale_mode=mode, sale_unit=unit, price_ars=int(price))


def restock_fields(quantity, notes):
    quantity = quantity.strip().replace(",", ".")
    if quantity and (not re.fullmatch(r"[0-9]{1,9}(?:\.[0-9]{1,3})?", quantity) or Decimal(quantity) <= 0):
        raise CartError("Ingresá una cantidad positiva con hasta tres decimales, o dejala vacía.")
    return dict(quantity=quantity or None, notes=_text(notes, 1000, "la nota"))


def create_token_target(info):
    return f"Dulce y Salado/{APP_NAME}/alta/{info.station_id}/{info.operator_id}"


def create_token(info):
    token = read_generic(create_token_target(info))
    if token is not None and not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise CredentialError("La credencial de alta guardada no tiene un formato válido.")
    return token


def save_create_token(info, user, token):
    token = token.strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise CredentialError("Ingresá la credencial de alta emitida para este puesto y operador.")
    write_generic(create_token_target(info), user, token)


def create_intake_schema(db):
    db.execute("""
        CREATE TABLE catalog_operation (
            id TEXT PRIMARY KEY NOT NULL, kind TEXT NOT NULL, origin TEXT NOT NULL,
            station_id TEXT NOT NULL, operator_id TEXT NOT NULL, subject TEXT NOT NULL,
            command TEXT NOT NULL, result TEXT
        )
    """)
    db.execute("""
        CREATE UNIQUE INDEX catalog_operation_pending ON catalog_operation
            (kind, origin, station_id, operator_id, subject) WHERE result IS NULL
    """)


@dataclass(frozen=True)
class CatalogOperation:
    id: str
    command: dict
    result: dict | None


class IntakeStore:
    def __init__(self, drafts, scope):
        self.drafts = drafts
        self.scope = scope

    def latest(self):
        with closing(self.drafts.connect()) as db:
            row = db.execute("""
                SELECT id, command, result FROM catalog_operation
                WHERE kind = ? AND origin = ? AND station_id = ? AND operator_id = ? AND subject = ?
                ORDER BY rowid DESC LIMIT 1
            """, self.scope).fetchone()
        return CatalogOperation(row[0], json.loads(row[1]), json.loads(row[2]) if row[2] else None) if row else None

    def stage(self, fields):
        kind, _, station, operator, subject = self.scope
        identifier = str(uuid4())
        if kind == "create":
            command = dict(request_id=identifier, **fields)
        else:
            command = dict(operation_id=identifier, station_id=station, operator_id=operator,
                           occurred_at=datetime.now(timezone.utc).isoformat(), presentation_id=subject, **fields)
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("""
                SELECT 1 FROM catalog_operation
                WHERE kind = ? AND origin = ? AND station_id = ? AND operator_id = ? AND subject = ?
                  AND result IS NULL
            """, self.scope).fetchone():
                raise CartError("Recuperá la solicitud pendiente antes de iniciar otra.")
            db.execute("INSERT INTO catalog_operation VALUES (?, ?, ?, ?, ?, ?, ?, NULL)",
                       (identifier, *self.scope, json.dumps(command)))
        return CatalogOperation(identifier, command, None)

    def finish(self, operation, result):
        with closing(self.drafts.connect()) as db, db:
            db.execute("""
                UPDATE catalog_operation SET result = ?
                WHERE id = ? AND kind = ? AND origin = ? AND station_id = ? AND operator_id = ? AND subject = ?
            """, (json.dumps(result), operation.id, *self.scope))


def _product(record):
    if (type(record["id"]) is not int or record["id"] <= 0 or type(record["active"]) is not bool
            or not all(isinstance(record[key], str) for key in ("internal_code", "name", "presentation", "barcode"))):
        raise ValueError
    return record


class DysIntake:
    def __init__(self, ca_path, token):
        self.ca_path, self.token = ca_path, token

    def send(self, operation):
        payload = json.dumps(operation.command, ensure_ascii=False).encode("utf-8")
        if len(payload) > 4096:
            return {"status": "invalid", "reason": "La solicitud supera el límite de DYS. Acortá los campos."}
        context = sync._tls_context(self.ca_path)
        headers = {"Authorization": f"Bearer {self.token}", "Content-Type": "application/json",
                   "Accept": "application/json"}
        expired = Event()
        try:
            with closing(http.client.HTTPSConnection(sync.HOST, sync.PORT, timeout=INTAKE_TIMEOUT,
                                                       context=context)) as connection:
                connection.connect()
                deadline = Timer(INTAKE_TIMEOUT, sync._interrupt_transfer, args=(connection.sock, expired))
                deadline.daemon = True
                deadline.start()
                try:
                    connection.request("POST", CREATE_PATH, body=payload, headers=headers)
                    with connection.getresponse() as response:
                        if response.status in (401, 403):
                            raise CartError("DYS rechazó el permiso de alta. Revisá la credencial del puesto y operador.")
                        if response.status == 404:
                            raise CartError("La entrada privada de DYS todavía no ofrece altas.")
                        data = response.read(REPLY_LIMIT + 1)
                        if expired.is_set() or len(data) > REPLY_LIMIT:
                            raise ValueError
                        if response.getheader("Content-Type", "").partition(";")[0] != "application/json":
                            raise ValueError
                        return self.result(response.status, json.loads(data), operation.id)
                finally:
                    deadline.cancel()
        except CartError:
            raise
        except ssl.SSLError:
            raise CartError("Falló la verificación TLS de DYS.") from None
        except (OSError, http.client.HTTPException, ValueError, AttributeError, TypeError, KeyError):
            raise CartError("DYS todavía no confirmó el alta. Recuperá la misma solicitud.") from None

    @staticmethod
    def result(status, record, identifier):
        if status in (200, 201) and record["request_id"] == identifier:
            return dict(status="created", product=_product(record["product"]))
        if status == 409 and record.get("request_id") == identifier and record["error"]["code"] == "duplicate_product":
            matches = record["error"]["matches"]
            if isinstance(matches, list) and 1 <= len(matches) <= 20:
                return dict(status="duplicate", matches=[_product(item) for item in matches])
        if status == 409 and record["error"]["code"] == "request_id_reused":
            raise CartError("DYS informó un conflicto con el ID del alta. Revisá la solicitud en DYS.")
        if status == 400:
            return dict(status="invalid", reason="DYS rechazó los datos del alta. Revisá el rubro y la ficha.")
        raise ValueError


class RestockClient:
    def __init__(self, transport, session):
        self.transport = transport
        self.options = dict(operator_token=session.token, error_details=True)

    def send(self, operation, *, recover=False):
        response = None
        if recover:
            try:
                response = self.transport.request("GET", f"{RESTOCK_PATH}/{operation.id}", 200, **self.options)
            except ArcaError as error:
                if operation.result is not None or (error.status, error.code) != (404, "not_found"):
                    raise
        if response is None:
            try:
                response = self.transport.request("POST", RESTOCK_PATH, (200, 201),
                                                  body=operation.command, **self.options)
            except ArcaError as error:
                if (error.status, error.code) in ((409, "product_unavailable"), (404, "not_found")) or error.status == 422:
                    return dict(status="invalid", reason=error.detail or error.problem.value)
                raise
        try:
            receipt = response["receipt"]
            _timestamp(receipt["received_at"])
            if ((receipt["operation_id"], receipt["operation_type"]) != (operation.id, "restock_notice")
                    or type(receipt["resource_id"]) is not int or receipt["resource_id"] <= 0
                    or response["presentation_id"] != operation.command["presentation_id"]
                    or response["status"] not in RESTOCK_STATES
                    or type(response["has_supplier"]) is not bool or type(response["product_available"]) is not bool
                    or (response["order_id"] is not None and type(response["order_id"]) is not int)):
                raise ValueError
            if response["quantity"] is not None:
                restock_fields(response["quantity"], "")
            return response
        except (KeyError, AttributeError, TypeError, ValueError):
            raise ArcaError(ArcaProblem.RESPONSE) from None
