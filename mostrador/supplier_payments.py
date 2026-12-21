"""Copia de proveedores y cola de pagos por servidor, puesto y operador."""
import json
from contextlib import closing
from datetime import datetime, timezone
from decimal import Decimal
from time import time
from uuid import UUID, uuid4

from mostrador.arca import POS_PREFIX, ArcaError, ArcaProblem, _timestamp
from mostrador.cart import CartError
from mostrador.cash import require_unpaused
from mostrador.checkout import read_amount
from mostrador.sale_sync import _receipt_time, retry_delay

METHODS = {"Efectivo": "cash", "Transferencia": "transfer", "Mercado Pago": "mercado_pago", "Débito": "debit"}
TYPES = {"Factura (En Blanco)": "white", "Remito (En Negro)": "black"}
ROUTES = {"create_supplier": "suppliers", "supplier_payment": "supplier-payments",
          "correct_payment": "supplier-payments/correct", "void_payment": "supplier-payments/void"}


def create_schema(db):
    db.execute("""CREATE TABLE IF NOT EXISTS supplier_cache (
        origin TEXT, station_id TEXT, operator_id TEXT, catalog TEXT, snapshot TEXT,
        PRIMARY KEY(origin, station_id, operator_id))""")
    db.execute("""CREATE TABLE IF NOT EXISTS supplier_outbox (
        id TEXT PRIMARY KEY, origin TEXT, station_id TEXT, operator_id TEXT, shift_id TEXT,
        kind TEXT, command TEXT, state TEXT DEFAULT 'pending', attempts INTEGER DEFAULT 0,
        retry_at REAL DEFAULT 0, problem TEXT, receipt TEXT)""")


def fields(supplier_id, amount, document, method, number="", detail=""):
    value = read_amount(amount)
    if value <= 0 or value != int(value):
        raise CartError("Ingresá un importe positivo en pesos enteros.")
    if document not in TYPES or method not in METHODS:
        raise CartError("Elegí el comprobante y el medio de pago.")
    if len(number.strip()) > 80 or len(detail.strip()) > 200 or not (number + detail).isprintable():
        raise CartError("Revisá el número (hasta 80 caracteres) y el detalle (hasta 200).")
    return dict(supplier_id=supplier_id, amount=f"{value:.2f}", expense_type=TYPES[document],
                payment_method=METHODS[method], receipt_number=number.strip(), description=detail.strip())


def _check_items(items):
    if not isinstance(items, list):
        raise ValueError
    for item in items:
        UUID(item["payment_id"])
        UUID(item["shift_id"])
        _timestamp(item["occurred_at"])
        if (type(item["active"]) is not bool or not isinstance(item["name"], str)
                or type(item["supplier_id"]) not in (int, type(None))
                or not isinstance(item["description"], str) or not isinstance(item["receipt_number"] or "", str)
                or item["payment_method"] not in METHODS.values()
                or item["expense_type"] not in TYPES.values()
                or not Decimal(item["amount"]).is_finite()):
            raise ValueError


def key(name):
    return " ".join(name.casefold().split())


SCOPE = "origin=? AND station_id=? AND operator_id=?"


class PaymentQueue:
    def __init__(self, drafts, origin, info):
        self.drafts = drafts
        self.scope = origin, str(info.station_id), str(info.operator_id)
        self.current = str(info.active_cash_shift.shift_id) if info.active_cash_shift else None

    def cached(self):
        with closing(self.drafts.connect()) as db:
            row = db.execute("SELECT catalog,snapshot FROM supplier_cache WHERE " + SCOPE, self.scope).fetchone()
            catalog, state = (json.loads(x) if x else {} for x in (row or (None, None)))
            local = db.execute("SELECT id,command FROM supplier_outbox WHERE " + SCOPE +
                               " AND kind='create_supplier' AND state='pending'", self.scope).fetchall()
        items = catalog.get("items", [])
        names = {key(i["name"]) for i in items}
        for uid, payload in local:
            name = json.loads(payload)["name"]
            if key(name) not in names:
                items.append(dict(id=uid, name=name, alias=None))
        return items, state

    def refresh(self, client, session, *, catalog=True):
        options = dict(operator_token=session.token, max_response=4 * 1024 * 1024)
        state = client.request("GET", POS_PREFIX + "supplier-payments", 200, **options)
        data = client.request("GET", POS_PREFIX + "suppliers", 200, **options) if catalog else None
        try:
            _check_items(state["items"])
            if state["shift_id"]:
                UUID(state["shift_id"])
            if state["expected_cash"] is not None and not Decimal(state["expected_cash"]).is_finite():
                raise ValueError
            if catalog:
                _timestamp(data["generated_at"])
                if len(data["version"]) != 64 or not isinstance(data["items"], list) or any(
                    type(i["id"]) is not int or not isinstance(i["name"], str)
                    or not isinstance(i["alias"] or "", str) for i in data["items"]
                ):
                    raise ValueError
        except (KeyError, TypeError, ArithmeticError, AttributeError, ValueError):
            raise ArcaError(ArcaProblem.RESPONSE) from None
        with closing(self.drafts.connect()) as db, db:
            db.execute("""INSERT INTO supplier_cache VALUES (?,?,?,?,?)
                ON CONFLICT(origin,station_id,operator_id) DO UPDATE SET
                catalog=COALESCE(excluded.catalog, supplier_cache.catalog), snapshot=excluded.snapshot""",
                       (*self.scope, json.dumps(data) if catalog else None, json.dumps(state)))
        return state

    @staticmethod
    def history(client, session, before=None):
        """Pagos de todos los puestos y turnos, del más nuevo al más viejo. Requiere conexión."""
        path = POS_PREFIX + "supplier-payments/history" + (f"?before={before}" if before else "")
        page = client.request("GET", path, 200, operator_token=session.token, max_response=4 * 1024 * 1024)
        try:
            _check_items(page["items"])
            if type(page["next_cursor"]) not in (int, type(None)):
                raise ValueError
        except (KeyError, TypeError, ArithmeticError, AttributeError, ValueError):
            raise ArcaError(ArcaProblem.RESPONSE) from None
        return page

    def new_supplier(self, name):
        name = " ".join(name.split())
        if not name or len(key(name)) > 150 or not name.isprintable():
            raise CartError("Ingresá un nombre de hasta 150 caracteres.")
        for item in self.cached()[0]:
            if key(name) == key(item["name"]):
                return item["id"]
        return self.stage("create_supplier", name=name)

    def stage(self, kind, *, shift_id=None, **values):
        origin, station, operator = self.scope
        uid = str(uuid4())
        cmd = dict(operation_id=uid, station_id=station, operator_id=operator,
                   occurred_at=datetime.now(timezone.utc).isoformat(), **values)
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if kind != "create_supplier":
                current = self.current or self.snapshot().get("shift_id")
                if not shift_id or (kind == "supplier_payment" and shift_id != current):
                    raise CartError("Verificá el turno abierto antes de pagar.")
                # Corregir o anular un pago de un turno anterior no toca la caja abierta.
                if shift_id == current:
                    require_unpaused(db, station, shift_id)
                cmd["shift_id"] = shift_id
            db.execute("""INSERT INTO supplier_outbox(id,origin,station_id,operator_id,shift_id,kind,command)
                          VALUES (?,?,?,?,?,?,?)""", (uid, *self.scope, shift_id, kind, json.dumps(cmd)))
        return uid

    def snapshot(self):
        with closing(self.drafts.connect()) as db:
            row = db.execute("SELECT snapshot FROM supplier_cache WHERE " + SCOPE, self.scope).fetchone()
            return json.loads(row[0]) if row else {}

    def expected(self, shift_id, state=None):
        if state is None:
            state = self.snapshot()
        if state.get("shift_id") != shift_id or state.get("expected_cash") is None:
            return None
        seen = {i["payment_id"] for i in state["items"]}
        value = Decimal(state["expected_cash"])
        with closing(self.drafts.connect()) as db:
            for uid, raw in db.execute("""
                    SELECT id,command FROM supplier_outbox WHERE origin=? AND station_id=? AND shift_id=?
                    AND kind='supplier_payment' AND state IN ('pending','confirmed')""", (*self.scope[:2], shift_id)):
                cmd = json.loads(raw)
                if uid not in seen and cmd["payment_method"] == "cash":
                    value -= Decimal(cmd["amount"])
        return value

    def pending(self):
        with closing(self.drafts.connect()) as db:
            return db.execute("SELECT id,kind,command,problem,state,attempts FROM supplier_outbox WHERE " +
                              SCOPE + " AND state IN ('pending','review') ORDER BY rowid", self.scope).fetchall()

    def cancel_unsent(self, uid, shift_id):
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            require_unpaused(db, self.scope[1], shift_id)
            updated = db.execute("UPDATE supplier_outbox SET state='discarded' WHERE " + SCOPE +
                                 " AND id=? AND shift_id=? AND kind='supplier_payment' "
                                 "AND state='pending' AND attempts=0", (*self.scope, uid, shift_id))
            if not updated.rowcount:
                raise CartError("El envío ya se inició. Consultá el resultado antes de anular.")

    def discard(self, uid):
        with closing(self.drafts.connect()) as db, db:
            db.execute("UPDATE supplier_outbox SET state='discarded' WHERE " + SCOPE +
                       " AND id=? AND state='review'", (*self.scope, uid))

    def due(self):
        with closing(self.drafts.connect()) as db:
            return db.execute("SELECT 1 FROM supplier_outbox WHERE " + SCOPE +
                              " AND state='pending' AND retry_at<=? LIMIT 1", (*self.scope, time())).fetchone()

    def deliver(self, client, session):
        # La reserva vence incluso si el proceso se interrumpe después del POST.
        if self.scope != (client.station.origin, str(session.info.station_id), str(session.info.operator_id)):
            raise CartError("Sincronizá desde el puesto y operador originales.")
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT id,kind,command,attempts FROM supplier_outbox WHERE " + SCOPE +
                             " AND state='pending' AND retry_at<=? ORDER BY rowid LIMIT 1",
                             (*self.scope, time())).fetchone()
            if not row:
                return
            uid, kind, raw, attempts = row
            cmd = json.loads(raw)
            db.execute("UPDATE supplier_outbox SET retry_at=?, attempts=attempts+1 WHERE id=?",
                       (time() + retry_delay(attempts + 1), uid))
            if isinstance(cmd.get("supplier_id"), str):
                parent = db.execute("SELECT state FROM supplier_outbox WHERE id=?", (cmd["supplier_id"],)).fetchone()
                if not parent or parent[0] != "confirmed":
                    if parent and parent[0] in ("review", "discarded"):
                        db.execute("UPDATE supplier_outbox SET state='review',problem=? WHERE id=?",
                                   ("Revisá el alta del proveedor.", uid))
                    return
        try:
            receipt = client.request("POST", POS_PREFIX + ROUTES[kind], (200, 201), body=cmd,
                                     operator_token=session.token, error_details=True)
            target = None if kind == "create_supplier" else cmd.get("payment_id", uid)
            _receipt_time(receipt, uid, kind, expected_resource=target)
        except ArcaError as error:
            if error.code in {"invalid_request", "reconciliation_required", "shift_conflict", "not_found",
                              "operation_id_conflict"}:
                with closing(self.drafts.connect()) as db, db:
                    db.execute("UPDATE supplier_outbox SET state='review',problem=? WHERE id=? AND state='pending'",
                               (error.detail or error.problem.value, uid))
                return
            raise
        with closing(self.drafts.connect()) as db, db:
            db.execute("UPDATE supplier_outbox SET state='confirmed',receipt=? WHERE id=?", (json.dumps(receipt), uid))
        self.refresh(client, session, catalog=kind == "create_supplier")
