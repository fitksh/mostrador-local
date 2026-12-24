"""Durable cash coordination for the ARCA POS v1 contract."""

import json
from contextlib import closing
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from mostrador.arca import POS_PREFIX, ArcaError, ArcaProblem, _timestamp
from mostrador.cart import CartError, money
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


def sequence_floor(db, station_id, shift_id, *, require_checked=False):
    scope = (str(station_id), str(shift_id))
    floor = db.execute("SELECT seq, checked FROM sequence_floor WHERE station_id=? AND shift_id=?", scope).fetchone()
    if require_checked and (not floor or not floor[1]) and db.execute("SELECT 1 FROM recovery").fetchone():
        raise CartError("Conectate a ArcaDyS actualizado para verificar la numeración del turno antes de cobrar.")
    return floor[0] if floor else 0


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
    new_pause: bool = field(default=False, compare=False)

    @property
    def id(self):
        return self.command["operation_id"]


class CashStore:
    def __init__(self, drafts):
        self.drafts = drafts

    def check_unpaused(self, station_id, shift_id):
        with closing(self.drafts.connect()) as db:
            require_unpaused(db, station_id, shift_id)
            sequence_floor(db, station_id, shift_id, require_checked=True)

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
        payments, = db.execute("""
            SELECT COUNT(*) FROM supplier_outbox WHERE station_id=? AND shift_id=?
            AND state IN ('pending', 'review')
        """, scope).fetchone()
        pause = db.execute("SELECT close_id FROM cash_pause WHERE station_id = ? AND shift_id = ?", scope).fetchone()
        return CashProgress(max(last_seq, credit_seq, sequence_floor(db, *scope)), sales + credits + corrections + payments, pause is not None,
                            pause[0] if pause else None)

    def freeze(self, station_id, shift_id):
        scope = (str(station_id), str(shift_id))
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            self._freeze(db, scope)

    @staticmethod
    def _freeze(db, scope):
        if db.execute("""
            SELECT 1 FROM electronic_attempt e JOIN draft_order d ON d.id = e.order_id
            WHERE e.station_id = ? AND e.shift_id = ? LIMIT 1
        """, scope).fetchone():
            raise CartError("Resolvé los cobros electrónicos de los pedidos de este turno antes de pausarlo.")
        return db.execute("INSERT OR IGNORE INTO cash_pause (station_id, shift_id) VALUES (?, ?)", scope).rowcount == 1

    def stage(self, origin, info, action, *, shift_id=None, **fields):
        station_id = str(info.station_id)
        new_pause = False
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
                    # La pausa y el comando nacen juntos. Si falla la preparación local, se revierten ambos.
                    if action == "cash_checkpoint":
                        sequence_floor(db, station_id, shift_id, require_checked=True)
                        new_pause = self._freeze(db, (station_id, str(shift_id)))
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
        return CashOperation(origin, action, command, new_pause)

    def finish(self, operation, *, confirmed, unsent=False, received_at=None):
        command = operation.command
        station_id = command["station_id"]
        with closing(self.drafts.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if self._pending(db, station_id) != operation:
                raise CartError("Cambió la operación de caja guardada. Volvé a consultarla.")
            if confirmed:
                from mostrador.recovery_log import archive
                kind = "cash_checkpoint" if operation.kind == "cancel" else operation.kind
                archive(db, kind, command, received_at)
            db.execute("DELETE FROM cash_operation WHERE station_id = ?", (station_id,))
            if (confirmed and operation.kind == "cancel") or (unsent and operation.new_pause):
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
            report = self.transport.request("GET", path + "/report?detail=true", 200,
                                            max_response=4 * 1024 * 1024, **self.options)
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
                if kind == "cash_checkpoint" and not recover and error.unsent:
                    store.finish(operation, confirmed=False, unsent=True)
                    raise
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
        store.finish(operation, confirmed=True, received_at=receipt["received_at"])
        return resource_id


def ready_stations(report):
    rows = report.get("stations")
    if not rows or report["shift"]["status"] != "open":
        return None
    if any(row["pending_operations"] != 0 or row["sequence_has_gaps"]
           or row["confirmed_sale_seq"] != row["last_sale_seq"] for row in rows):
        return None
    return [{"station_id": row["station_id"], "last_sale_seq": row["confirmed_sale_seq"]} for row in rows]


def _line(label, amount, *parts):
    detail = " · ".join(f"{name} {money(value)}" for name, value in parts if value)
    return f"{label} {money(amount)}" + (f" ({detail})" if detail else "")


def shift_summary(report, *, cash=True):
    """Resumen del turno para revisar antes y después del arqueo (MOST-35).

    Usa los totales consolidados que ARCA calcula con las operaciones confirmadas del turno. Devuelve
    líneas de texto; las que no tuvieron movimiento se omiten salvo ventas y efectivo esperado. Con
    `cash=False` deja afuera fondo, esperado y contado, que la ventana de caja ya muestra aparte.
    """
    totals, shift = report.get("totals") if report else None, report.get("shift") if report else None
    if not totals or not shift:
        return []
    t = {key: Decimal(value) for key, value in totals.items()}
    lines = [_line("Ventas netas", t["sales_net"], ("efectivo", t["cash_sales"]),
                   ("electrónico", t["electronic_sales"]), ("fiado", t["new_debt"]))]
    if t["voids"] or t["returns"]:
        lines.append(_line("Anulaciones y devoluciones", t["voids"] + t["returns"],
                           ("reintegro en efectivo", t["cash_refunds"]), ("reintegro Mercado Pago", t["mp_refunds"]),
                           ("descuento de fiado", t["debt_reductions"])))
    if t["debt_collections"]:
        lines.append(_line("Cobros de fiado", t["debt_collections"], ("efectivo", t["cash_collections"]),
                           ("electrónico", t["electronic_collections"])))
    if t["deposits"]:
        lines.append(_line("Ingresos de caja", t["deposits"]))
    if t["withdrawals"]:
        lines.append(_line("Retiros de caja", t["withdrawals"], ("pagos a proveedores", t["supplier_withdrawals"])))
    if t["late_sales"]:
        lines.append(_line("Ventas cargadas fuera de hora", t["late_sales"], ("efectivo", t["late_cash"])))
    pending = report.get("pending_late_sales")
    if pending:
        lines.append(f"Ventas fuera de hora sin resolver: {pending}")
    if not cash:
        return lines + _operator_lines(report)
    lines.append(f"Fondo inicial {money(Decimal(shift['opening_cash']))} · Efectivo esperado "
                 f"{money(Decimal(shift['expected_cash']))}")
    if shift.get("counted_cash") is not None:
        lines.append(f"Contado {money(Decimal(shift['counted_cash']))} · Diferencia "
                     f"{money(Decimal(shift['difference']))}")
    return lines + _operator_lines(report)


def _operator_lines(report):
    # Los totales de ARCA suman todos los puestos del turno; el desglose aparece cuando hay más de uno.
    lines = []
    for key, label, name in (("stations", "Puesto", "name"), ("operators", "Operador", "username")):
        rows = [row for row in report.get(key) or [] if "totals" in row]
        if len(rows) > 1:
            lines.extend(_line(f"{label} {row[name]}: ventas", Decimal(row["totals"]["sales_net"]),
                               ("efectivo", Decimal(row["totals"]["cash_sales"]))) for row in rows)
    return lines


METHOD_LABELS = {"cash": "Efectivo", "transfer": "Transferencia", "debit": "Débito",
                 "credit_card": "Crédito", "mercado_pago": "Mercado Pago", "on_account": "A cuenta / fiado"}
EVENT_LABELS = {"deposit": "Ingreso", "withdrawal": "Retiro", "supplier_payment": "Pago sin retiro",
                "return": "Devolución", "void": "Anulación"}


def cash_terms(report):
    t = report["totals"]
    return [
        ("Fondo inicial", Decimal(report["shift"]["opening_cash"])),
        ("Ventas en efectivo", Decimal(t["cash_sales"]) - Decimal(t["late_cash"])),
        ("Cobros de fiado en efectivo", Decimal(t["cash_collections"])),
        ("Ingresos", Decimal(t["deposits"])),
        ("Retiros", -Decimal(t["withdrawals"])),
        ("Devoluciones en efectivo", -Decimal(t["cash_refunds"])),
    ]


def cash_equation(report):
    terms = cash_terms(report)
    total = sum(value for _, value in terms)
    if total != Decimal(report["shift"]["expected_cash"]):
        raise CartError("El desglose no coincide con el efectivo esperado. Volvé a consultar la caja.")
    parts = [("" if i == 0 else "+ " if i < 4 else "− ") + label + " " + money(abs(value))
             for i, (label, value) in enumerate(terms)]
    return " ".join(parts) + " = Efectivo esperado " + money(total)


def difference_label(shift):
    if shift["counted_cash"] is None:
        return "Pendiente de recuento", "#425466"
    delta = Decimal(shift["difference"])
    label, color = ("Falta", "#b42318") if delta < 0 else ("Sobra", "#975700") if delta else ("Caja exacta", "#137043")
    return f"Contado {money(Decimal(shift['counted_cash']))} · Diferencia {money(delta)} · {label}", color


def _methods(values, *, include_zero=False):
    return " · ".join(f"{label} {money(Decimal(values.get(key, 0)))}" for key, label in METHOD_LABELS.items()
                      if include_zero or key in values) or "Sin movimientos"


def closing_lines(report, *, include_count=True):
    if not report or not report.get("closing"):
        return shift_summary(report)
    closing, totals = report["closing"], report["totals"]
    summary = closing["total"]
    lines = [cash_equation(report)]
    if include_count:
        lines.append(difference_label(report["shift"])[0])
    lines += [
        f"Ventas brutas {money(Decimal(summary['gross']))} · {summary['tickets']} tickets",
        _methods(summary["sales"], include_zero=True),
        f"Ventas netas {money(Decimal(totals['sales_net']))}",
    ]
    for station in report["stations"]:
        row = closing["stations"][station["station_id"]]
        lines.append(f"Puesto {station['name']} · {row['tickets']} tickets · Bruto {money(Decimal(row['gross']))}"
                     f" · Neto {money(Decimal(station['totals']['sales_net']))}")
        lines.append(_methods(row["sales"]))
    lines.extend([line for line in _operator_lines(report) if line.startswith("Operador ")])
    lines += [f"Fiado nuevo {money(Decimal(totals['new_debt']))} · Cobrado {money(Decimal(totals['debt_collections']))}",
              "Cobros de fiado · " + _methods(summary["collections"])]
    if Decimal(totals["late_sales"]):
        lines.append(f"Ventas tardías {money(Decimal(totals['late_sales']))} · Fuera del arqueo")
    if report.get("pending_late_sales"):
        lines.append(f"Ventas tardías sin resolver · {report['pending_late_sales']}")
    for title, key in (("Movimientos de caja y pagos", "movements"), ("Correcciones y devoluciones", "corrections")):
        lines.append(title)
        if not closing[key]:
            lines.append("Sin movimientos")
        for row in closing[key]:
            parts = [row["time"], row["station"], EVENT_LABELS[row["kind"]], row["supplier"],
                     row["reason"], METHOD_LABELS.get(row["method"]), money(Decimal(row["amount"]))]
            if row.get("sale_id"):
                parts.append("Venta " + row["sale_id"][:8])
            lines.append(" · ".join(filter(None, parts)))
    if Decimal(totals["returns"]) or Decimal(totals["voids"]):
        lines.append(_line("Total corregido", Decimal(totals["returns"]) + Decimal(totals["voids"]),
                           ("efectivo", Decimal(totals["cash_refunds"])), ("Mercado Pago", Decimal(totals["mp_refunds"])),
                           ("reducción de fiado", Decimal(totals["debt_reductions"]))))
    return lines
